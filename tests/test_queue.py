import copy
import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

from visual_style_agent.adapters import MockPlatform
from visual_style_agent.domain import AgentError, LeaseLost, NeedsInput, QueuePolicy
from visual_style_agent.engine import Agent
from visual_style_agent.pi_runtime import PiRuntime
from visual_style_agent.scheduler import Scheduler
from visual_style_agent.storage import canonical, run_lock
from visual_style_agent.worker import Worker

PROJECT=Path(__file__).resolve().parents[1]


@pytest.fixture
def queue(tmp_path):
    scheduler=Scheduler(tmp_path/"data")
    yield scheduler
    scheduler.close()


def submit(queue, items, **options):
    ident=queue.intake.submit({"items":items,**options})
    return queue.batch(ident)


def drain(queue,policy=None):
    worker=Worker(queue.store.root,PROJECT,policy)
    try:return worker.drain()
    finally:worker.close()


def test_twenty_inputs_group_by_brand_scope_and_isolate_unknown(queue):
    items=[f"mock://catalog/A/footwear/a{i}" for i in range(8)]
    items += [f"mock://catalog/B/footwear/b{i}" for i in range(6)]
    items += [f"mock://catalog/C/apparel/c{i}" for i in range(4)]
    items += ["https://example.com/unknown",{"kind":"url","value":"file:///bad"}]
    batch=submit(queue,items)
    assert len(batch["items"])==20 and len(batch["runs"])==3 and len(queue.tasks())==3
    assert [i["status"] for i in batch["items"]][-2:]==["needs_identity","invalid"]
    results=drain(queue)
    assert len(results)==3 and all(r["reason"]=="target_input" for r in results)
    assert all(len(queue.store.rounds(r["id"]))==5 for r in results)
    assert queue.store.db.execute("SELECT COUNT(*) FROM leases").fetchone()[0]==0
    state=queue.batch(batch["id"])
    assert state["processing_settled"] and not state["all_accepted"]


def test_waiting_confirmation_does_not_block_other_brand(queue):
    batch=submit(queue,["mock://catalog/A/shoes/a","mock://catalog/B/shoes/b"],mode="concept_design",brief="Fixture concept")
    results=drain(queue)
    assert len(results)==2 and all(r["status"]=="waiting_confirmation" for r in results)
    assert all(r["usage"]["image_calls"]==1 for r in results)
    assert not queue.batch(batch["id"])["all_accepted"]


def test_failed_brand_does_not_stop_queue(queue,monkeypatch):
    original=MockPlatform.collect
    def fail(self,product_id):
        if self.options.get("brand")=="A":raise RuntimeError("fixture platform failure")
        return original(self,product_id)
    monkeypatch.setattr(MockPlatform,"collect",fail)
    submit(queue,["mock://catalog/A/shoes/a","mock://catalog/B/shoes/b"])
    results=drain(queue)
    assert [r["status"] for r in results]==["failed","waiting_input"]
    assert results[1]["reason"]=="target_input"
    assert queue.store.db.execute("SELECT COUNT(*) FROM leases").fetchone()[0]==0


def test_aliases_variants_and_same_brand_multiple_scopes(queue):
    base={"value":"https://shop.invalid/product/one?color=red","brand":{"namespace":"shop","id":"42","name":"Alpha"},"category":"shoes","product_id":"one"}
    batch=submit(queue,[base,base | {"value":"https://shop.invalid/product/one?color=blue"},
                        base | {"value":"https://shop.invalid/product/two","product_id":"two","category":"bags"}])
    assert len(queue.tasks())==1 and len(batch["runs"])==2
    assert batch["items"][1]["status"]=="duplicate"
    task=queue.tasks()[0]
    queue.intake.alias(task["id"],"阿尔法",namespace="shop")
    later=submit(queue,[base | {"value":"https://shop.invalid/product/three","product_id":"three","brand":{"namespace":"shop","name":"阿尔法"}}])
    assert len(queue.tasks())==1 and later["runs"][0]["task_id"]==task["id"]
    assert batch["items"][0]["evidence"]


def test_domain_is_not_brand_and_unresolved_item_can_be_identified(queue):
    batch=submit(queue,["https://one.invalid/a","https://one.invalid/b"])
    assert queue.tasks()==[]
    queue.intake.identify(batch["items"][0]["id"],{"brand":{"namespace":"shop","id":"A","name":"Alpha"},"category":"shoes"})
    queue.intake.identify(batch["items"][1]["id"],{"brand":{"namespace":"shop","id":"B","name":"Beta"},"category":"shoes"})
    assert len(queue.tasks())==2


def test_alias_collision_and_identity_conflict_are_not_silently_merged(queue):
    batch=submit(queue,["mock://catalog/A/shoes/a","mock://catalog/B/shoes/b"])
    tasks=queue.tasks()
    with pytest.raises(AgentError,match="another brand"):
        queue.intake.alias(tasks[1]["id"],"A",namespace="mock")
    conflicted=submit(queue,[{"value":"https://shop.invalid/c","brand":{"namespace":"mock","id":"a","name":"B"},"category":"shoes"}])
    assert conflicted["items"][0]["status"]=="needs_identity" and len(queue.tasks())==2


def test_idempotent_submission_and_duplicate_across_batches(queue):
    request={"items":["mock://catalog/A/shoes/a"]}
    first=queue.intake.submit(request,"night-one")
    assert queue.intake.submit(request,"night-one")==first
    with pytest.raises(AgentError,match="different input"):
        queue.intake.submit({"items":["mock://catalog/B/shoes/b"]},"night-one")
    second=submit(queue,request["items"])
    assert second["items"][0]["status"]=="duplicate"
    assert second["runs"][0]["id"]==queue.batch(first)["runs"][0]["id"]
    assert all(b["used"]==0 for b in second["budget"].values())


def test_running_and_review_inputs_are_frozen_on_later_submission(queue):
    batch=submit(queue,["mock://catalog/A/shoes/a"],mode="concept_design",brief="Fixture")
    first=queue.claim("owner")
    original=copy.deepcopy(first["snapshot"])
    later=submit(queue,["mock://catalog/A/shoes/new"],mode="concept_design",brief="Fixture")
    assert later["runs"][0]["task_id"]==first["task_id"]
    assert later["runs"][0]["id"]!=first["id"]
    assert queue.run(first["id"])["snapshot"]==original
    # Simulate a crash before materialization; reclaim must retain the frozen snapshot.
    with queue.store.db:queue.store.db.execute("UPDATE runs SET lease_until=0 WHERE id=?",(first["id"],))
    queue.recover()
    results=drain(queue)
    assert all(r["status"]=="waiting_confirmation" for r in results)
    agent=Agent(queue.store.root,PROJECT)
    try:
        old_hash=agent.summary(first["id"])["review"]["hash"]
        submit(queue,["mock://catalog/A/shoes/third"],mode="concept_design",brief="Fixture")
        assert agent.summary(first["id"])["review"]["hash"]==old_hash
    finally:agent.close()


def test_atomic_claim_priority_and_single_default_worker_slot(queue):
    batch=submit(queue,["mock://catalog/A/shoes/a","mock://catalog/B/shoes/b"])
    second=batch["runs"][1]["id"]
    queue.priority(second,10)
    other=Scheduler(queue.store.root)
    try:
        claim=queue.claim("first")
        assert claim["id"]==second and other.claim("second") is None
        with pytest.raises(LeaseLost):other.finish(second,"second",claim["token"],{"status":"completed"})
        queue.finish(second,"first",claim["token"],{"status":"waiting_input","reason":"target_input"})
        assert other.claim("second")["id"]==batch["runs"][0]["id"]
    finally:other.close()


def test_heartbeat_fencing_and_live_kernel_lock_prevent_expiry_replay(queue):
    submit(queue,["mock://catalog/A/shoes/a"])
    run=queue.claim("old")
    with queue.store.db:queue.store.db.execute("UPDATE runs SET lease_until=0 WHERE id=?",(run["id"],))
    with run_lock(queue.store.root,run["id"]):
        queue.recover()
        assert queue.run(run["id"])["status"]=="running" and queue.claim("new") is None
    with pytest.raises(LeaseLost):queue.heartbeat(run["id"],"old",run["token"])
    queue.recover()
    new=queue.claim("new")
    assert new["token"]>run["token"]
    with pytest.raises(LeaseLost):queue.assert_lease(run["id"],"old",run["token"])


def test_heartbeat_renews_during_long_node(queue,monkeypatch):
    original=Agent.run
    def slow(self,*args,**kwargs):
        time.sleep(.65)
        return original(self,*args,**kwargs)
    monkeypatch.setattr(Agent,"run",slow)
    submit(queue,["mock://catalog/A/shoes/a"])
    results=drain(queue,QueuePolicy(lease_seconds=.4,heartbeat_seconds=.05))
    assert results[0]["reason"]=="target_input"


def test_model_retry_is_bounded_backoff_and_usage_is_retained(queue,monkeypatch):
    original=PiRuntime.run
    def fail(self,*args):raise NeedsInput("model_error","fixture transient error")
    monkeypatch.setattr(PiRuntime,"run",fail)
    submit(queue,["mock://catalog/A/shoes/a","mock://catalog/B/shoes/b"])
    results=drain(queue,QueuePolicy(max_retries=1,retry_delay=30))
    assert len(results)==2 and all(r["status"]=="queued" and r["retries"]==1 and r["next_run_at"]>time.time() for r in results)
    with queue.store.db:queue.store.db.execute("UPDATE runs SET next_run_at=0")
    exhausted=drain(queue,QueuePolicy(max_retries=1,retry_delay=30))
    assert all(r["reason"]=="model_error" and r["status"]=="waiting_input" for r in exhausted)
    monkeypatch.setattr(PiRuntime,"run",original)
    for run in exhausted:queue.enqueue(run["id"])
    assert all(r["reason"]=="target_input" for r in drain(queue))


def test_batch_budget_blocks_only_its_runs_and_can_be_increased(queue):
    batch=submit(queue,["mock://catalog/A/shoes/a","mock://catalog/B/shoes/b"],budget={"model_requests":60})
    other=submit(queue,["mock://catalog/C/shoes/c"])
    results=drain(queue)
    assert [r["reason"] for r in results]==["target_input","budget_exceeded","target_input"]
    assert queue.batch(batch["id"])["budget"]["model_requests"]["used"]==60
    blocked=results[1]
    before=blocked["usage"]["model_requests"]
    with pytest.raises(AgentError,match="aggregate budget"):queue.enqueue(blocked["id"])
    queue.increase_budget("batch",batch["id"],{"model_requests":120})
    queue.enqueue(blocked["id"])
    resumed=drain(queue)[0]
    assert resumed["usage"]["model_requests"]>=before and resumed["reason"]=="target_input"
    assert queue.batch(other["id"])["budget"]["model_requests"]["used"]==48


def test_task_budget_accumulates_across_batches_without_blocking_other_brand(queue):
    first=submit(queue,["mock://catalog/A/shoes/one"],task_budget={"model_requests":60})
    later=submit(queue,["mock://catalog/A/shoes/two","mock://catalog/B/shoes/three"])
    results=drain(queue)
    assert [r["reason"] for r in results]==["target_input","budget_exceeded","target_input"]
    task=results[0]["task_id"]
    assert results[1]["task_id"]==task and queue.budget("task",task)["model_requests"]["used"]==60
    queue.increase_budget("task",task,{"model_requests":120})
    queue.enqueue(results[1]["id"])
    assert drain(queue)[0]["reason"]=="target_input"


def test_login_pauses_only_shared_account_until_explicit_unblock(queue,monkeypatch):
    original=MockPlatform.collect
    def login(self,product_id):
        if self.options.get("account_id")=="shared":raise NeedsInput("login","fixture login")
        return original(self,product_id)
    monkeypatch.setattr(MockPlatform,"collect",login)
    batch=submit(queue,["mock://catalog/A/shoes/a","mock://catalog/B/shoes/b"],config={"platform_options":{"account_id":"shared"}})
    submit(queue,["mock://catalog/C/shoes/c"],config={"platform_options":{"account_id":"other"}})
    results=drain(queue)
    assert [r["reason"] for r in results]==["login","target_input"]
    with pytest.raises(AgentError,match="paused"):queue.enqueue(results[0]["id"])
    assert queue.run(batch["runs"][1]["id"])["status"]=="queued"
    monkeypatch.setattr(MockPlatform,"collect",original)
    queue.unblock("account:shared");queue.enqueue(results[0]["id"])
    assert all(r["reason"]=="target_input" for r in drain(queue))


def test_queued_input_and_decision_execute_in_worker_not_cli(queue):
    batch=submit(queue,["mock://catalog/A/shoes/a","mock://catalog/B/shoes/b"])
    first=drain(queue)[0]
    target=MockPlatform(queue.store.root/"targets").collect("unseen")["asset"]
    agent=Agent(queue.store.root,PROJECT)
    try:
        prior=queue.store.counters(first["id"])
        queued=agent.provide_input(first["id"],target=target)
        assert queued["status"]=="queued" and queue.store.counters(first["id"])==prior
        assert drain(queue)[0]["status"]=="waiting_confirmation"
        review=agent.summary(first["id"])["review"]
        queued=agent.decide(first["id"],review["id"],{"action":"approve","hash":review["hash"]})
        assert queued["status"]=="queued"
        assert drain(queue)[0]["status"]=="completed"
        assert queue.run(batch["runs"][1]["id"])["status"]=="waiting_input"
    finally:agent.close()


def test_cancel_unstarted_run_and_cancel_running_request(queue):
    batch=submit(queue,["mock://catalog/A/shoes/a","mock://catalog/B/shoes/b"])
    assert queue.cancel(batch["runs"][0]["id"])["status"]=="cancelled"
    claim=queue.claim("owner")
    assert queue.cancel(claim["id"])["status"]=="cancelling"
    with queue.store.db:queue.store.db.execute("UPDATE runs SET lease_until=0 WHERE id=?",(claim["id"],))
    queue.recover()
    assert queue.run(claim["id"])["status"]=="cancelled" and queue.claim() is None


def test_image_and_brief_inputs_are_snapshotted_and_grouped(queue):
    image=MockPlatform(queue.store.root/"sources").collect("original")["asset"]
    hint={"namespace":"user","name":"Image Brand"}
    batch=submit(queue,[{"kind":"image","value":image,"brand":hint,"category":"shoes","product_id":"one"},
        {"kind":"text","role":"brief","value":"Use neutral lighting","brand":hint,"category":"shoes"}])
    frozen=batch["items"][0]["data"]["value"]
    Path(image).write_bytes(b"source changed")
    assert Path(frozen).is_file() and frozen!=image
    result=drain(queue)[0]
    assert result["reason"]=="target_input"
    assert len(queue.store.rounds(result["id"]))==5


def test_text_without_seed_waits_without_blocking_next_brand_and_can_get_reference(queue):
    batch=submit(queue,[{"kind":"text","role":"brief","value":"Brand brief","brand":{"name":"Notes"},"category":"shoes"},
                        "mock://catalog/B/shoes/b"])
    results=drain(queue)
    assert [r["reason"] for r in results]==["needs_evidence","target_input"]
    queue.enqueue(results[0]["id"],"references",{"candidates":[{"id":"one","brand":"Notes","category":"shoes","series":"unspecified"}]})
    assert drain(queue)[0]["reason"]=="target_input"


def test_expired_external_submission_requires_reconciliation_not_replay(queue):
    batch=submit(queue,["mock://catalog/A/shoes/a","mock://catalog/B/shoes/b"])
    run=queue.claim("dead")
    config=run["config"] | {"execution":"custom","provider_module":"/offline-fixture.mjs","image_adapter":"builtins:dict"}
    with queue.store.db:
        queue.store.db.execute("UPDATE runs SET config=?,lease_until=0 WHERE id=?",(canonical(config),run["id"]))
    queue.store.put(run["id"],"image_operations","image",{"status":"running","operation_id":"submitted"})
    queue.recover()
    assert queue.run(run["id"])["reason"]=="uncertain_external"
    with pytest.raises(AgentError,match="reconciliation"):queue.enqueue(run["id"])
    assert queue.claim("alive")["id"]==batch["runs"][1]["id"]


def test_hard_worker_exit_recovers_rounds_without_duplicate_model_grants(queue):
    batch=submit(queue,["mock://catalog/A/shoes/a","mock://catalog/B/shoes/b"])
    script='''
from pathlib import Path
from visual_style_agent.worker import Worker
from visual_style_agent.engine import Agent
import sys
original=Agent.run
def crash(self,*args,**kwargs):return original(self,*args,crash_after_round=3,hard_crash=True,**kwargs)
Agent.run=crash
w=Worker(Path(sys.argv[1]),Path(sys.argv[2]));w.once()
'''
    crashed=subprocess.run([sys.executable,"-c",script,str(queue.store.root),str(PROJECT)],
        env=os.environ | {"PYTHONPATH":str(PROJECT/"src")},capture_output=True,text=True,timeout=10)
    assert crashed.returncode==86,crashed.stderr
    first=batch["runs"][0]["id"]
    assert len(queue.store.rounds(first))==3 and queue.store.counters(first)["model_requests"]==28
    with queue.store.db:queue.store.db.execute("UPDATE runs SET lease_until=0 WHERE id=?",(first,))
    resumed=drain(queue)
    assert len(resumed)==2 and all(r["reason"]=="target_input" for r in resumed)
    assert queue.store.counters(first)["model_requests"]==48 and len(queue.store.rounds(first))==5


def test_migration_preserves_existing_standalone_database(tmp_path):
    root=tmp_path/"old";root.mkdir()
    db=sqlite3.connect(root/"business.sqlite")
    db.execute("CREATE TABLE jobs(id TEXT PRIMARY KEY, config TEXT, request TEXT, status TEXT, reason TEXT)")
    db.execute("INSERT INTO jobs VALUES('old','{}','{}','waiting_confirmation','confirmation')")
    db.commit();db.close()
    scheduler=Scheduler(root)
    try:
        assert scheduler.store.job("old")["status"]=="waiting_confirmation"
        assert scheduler.store.db.execute("SELECT version FROM migrations").fetchone()[0]==2
        assert scheduler.tasks()==[]
    finally:scheduler.close()


def test_cli_batch_worker_and_status_persist_across_processes(tmp_path):
    request=tmp_path/"batch.json"
    request.write_text(json.dumps(["mock://catalog/A/shoes/a","mock://catalog/B/shoes/b","https://example.invalid/unknown"]))
    command=[sys.executable,"-m","visual_style_agent","--data-dir",str(tmp_path/"data")]
    def call(*args):
        result=subprocess.run(command+list(args),env=os.environ | {"PYTHONPATH":str(PROJECT/"src")},capture_output=True,text=True,timeout=15)
        assert result.returncode==0,result.stderr
        return result.stdout
    batch=json.loads(call("batch","--file",str(request),"--key","night"))
    assert len(batch["runs"])==2
    results=[json.loads(line) for line in call("worker").splitlines()]
    assert len(results)==2 and all(r["reason"]=="target_input" for r in results)
    state=json.loads(call("batch-status","night"))
    assert state["processing_settled"] and len(state["items"])==3
    assert len(json.loads(call("tasks"))["tasks"])==2


def test_malformed_rows_do_not_reject_valid_batch_items(queue):
    batch=submit(queue,[None,17,{"kind":"url","value":"https://example.invalid/target","role":"target"},
                        "mock://catalog/A/shoes/a"])
    assert [i["status"] for i in batch["items"]]==["invalid","invalid","invalid","grouped"]
    assert drain(queue)[0]["reason"]=="target_input"


def test_same_host_with_distinct_brand_ids_and_namespaced_product_ids(queue):
    base={"value":"https://shop.invalid/item/1","category":"shoes","product_id":"1"}
    batch=submit(queue,[base | {"brand":{"namespace":"shop","id":"A"}},base | {"brand":{"namespace":"shop","id":"B"}}])
    assert len(batch["runs"])==2 and len(queue.tasks())==2


def test_pending_identity_can_merge_only_into_unfrozen_run(queue):
    batch=submit(queue,["mock://catalog/A/shoes/a","https://shop.invalid/item/b"])
    queue.intake.identify(batch["items"][1]["id"],{"brand":{"namespace":"mock","id":"a","name":"A"},"category":"shoes","product_id":"b"})
    state=queue.batch(batch["id"])
    assert len(state["runs"])==1
    assert len(queue.claim("owner")["snapshot"]["items"])==2


def test_worker_policy_remains_frozen_after_restart(queue,monkeypatch):
    monkeypatch.setattr(PiRuntime,"run",lambda *args:(_ for _ in ()).throw(NeedsInput("model_error","offline")))
    submit(queue,["mock://catalog/A/shoes/a"])
    first=drain(queue,QueuePolicy(max_retries=0))[0]
    assert first["status"]=="waiting_input"
    queue.enqueue(first["id"])
    second=drain(queue,QueuePolicy(max_retries=5))[0]
    assert second["status"]=="waiting_input" and second["retries"]==0


def test_worker_defers_while_legacy_cli_is_running_without_spending_retry_budget(queue):
    from visual_style_agent.storage import single_task_lock
    submit(queue,["mock://catalog/A/shoes/a"])
    with single_task_lock(queue.store.root):
        result=drain(queue)[0]
        assert result["status"]=="queued" and result["reason"]=="resource_busy" and result["retries"]==0
    with queue.store.db:queue.store.db.execute("UPDATE runs SET next_run_at=0")
    assert drain(queue)[0]["reason"]=="target_input"


def test_cancel_between_claim_and_job_creation_remains_terminal(queue,monkeypatch):
    submit(queue,["mock://catalog/A/shoes/a","mock://catalog/B/shoes/b"])
    original=Worker.materialize
    first=True
    def cancelled(self,agent,run):
        nonlocal first
        if first:
            first=False
            queue.cancel(run["id"])
        return original(self,agent,run)
    monkeypatch.setattr(Worker,"materialize",cancelled)
    results=drain(queue)
    assert [r["status"] for r in results]==["cancelled","waiting_input"]
    assert results[0]["usage"]=={}


def test_two_claimants_cannot_both_acquire_the_default_slot(queue):
    from concurrent.futures import ThreadPoolExecutor
    submit(queue,["mock://catalog/A/shoes/a","mock://catalog/B/shoes/b"])
    def claim(owner):
        scheduler=Scheduler(queue.store.root)
        try:return scheduler.claim(owner)
        finally:scheduler.close()
    with ThreadPoolExecutor(max_workers=2) as pool:
        results=list(pool.map(claim,["one","two"]))
    assert sum(r is not None for r in results)==1


def test_aggregate_budget_grant_is_atomic_across_connections(queue):
    from concurrent.futures import ThreadPoolExecutor
    batch=submit(queue,["mock://catalog/A/shoes/a","mock://catalog/B/shoes/b"],budget={"model_requests":1})
    def grant(run):
        scheduler=Scheduler(queue.store.root)
        try:
            try:scheduler.store.consume(run["id"],"model_requests",180);return True
            except NeedsInput:return False
        finally:scheduler.close()
    with ThreadPoolExecutor(max_workers=2) as pool:results=list(pool.map(grant,batch["runs"]))
    assert sorted(results)==[False,True]
    assert queue.batch(batch["id"])["budget"]["model_requests"]["used"]==1
    assert sum(queue.store.counters(r["id"]).get("model_requests",0) for r in batch["runs"])==1


def test_mutating_frozen_intake_asset_fails_only_its_brand(queue):
    path=MockPlatform(queue.store.root/"originals").collect("one")["asset"]
    batch=submit(queue,[{"kind":"image","value":path,"brand":{"name":"Photo"},"category":"shoes","product_id":"one"},
                        "mock://catalog/B/shoes/b"])
    Path(batch["items"][0]["data"]["value"]).write_bytes(b"changed")
    results=drain(queue)
    assert results[0]["status"]=="failed" and results[0]["usage"]=={}
    assert results[1]["reason"]=="target_input"


def test_new_submission_cannot_silently_change_existing_task_budget(queue):
    first=submit(queue,["mock://catalog/A/shoes/a"],task_budget={"model_requests":60})
    later=submit(queue,["mock://catalog/A/shoes/new","mock://catalog/B/shoes/b"],task_budget={"model_requests":100})
    assert later["items"][0]["status"]=="invalid" and later["items"][1]["status"]=="grouped"
    assert queue.budget("task",first["runs"][0]["task_id"])["model_requests"]["limit"]==60


def test_standalone_create_cannot_overwrite_reserved_queue_identity(queue):
    from visual_style_agent.domain import AgentConfig
    batch=submit(queue,["mock://catalog/A/shoes/a"])
    agent=Agent(queue.store.root,PROJECT)
    try:
        with pytest.raises(AgentError,match="reserved"):
            agent.create(AgentConfig(),job_id=batch["runs"][0]["id"])
    finally:agent.close()


def test_new_target_can_use_references_resubmitted_as_duplicates(queue):
    reference="mock://catalog/A/shoes/a"
    submit(queue,[reference])
    drain(queue)
    target=MockPlatform(queue.store.root/"targets").collect("target")["asset"]
    batch=submit(queue,[reference,{"kind":"image","role":"target","value":target,
        "brand":{"namespace":"mock","id":"a","name":"A"},"category":"shoes"}])
    assert batch["items"][0]["status"]=="duplicate"
    result=drain(queue)[0]
    assert result["status"]=="waiting_confirmation"


def test_login_pause_survives_crash_before_worker_finish(queue):
    batch=submit(queue,["mock://catalog/A/shoes/a","mock://catalog/B/shoes/b"],config={"platform_options":{"account_id":"shared"}})
    other=submit(queue,["mock://catalog/C/shoes/c"],config={"platform_options":{"account_id":"other"}})
    run=queue.claim("dead")
    queue.store.create(run["id"],run["config"],{"queue_run":run["id"],"workflow_version":4})
    queue.store.status(run["id"],"waiting_input","login")
    with queue.store.db:queue.store.db.execute("UPDATE runs SET lease_until=0 WHERE id=?",(run["id"],))
    queue.recover()
    assert queue.run(batch["runs"][1]["id"])["status"]=="queued"
    assert queue.claim("alive")["id"]==other["runs"][0]["id"]


def test_run_budget_increase_is_queued_and_retains_already_granted_usage(queue):
    batch=submit(queue,["mock://catalog/A/shoes/a"],config={"limits":{"model_requests":3}})
    waiting=drain(queue)[0]
    assert waiting["reason"]=="budget_exceeded" and waiting["usage"]["model_requests"]==3
    agent=Agent(queue.store.root,PROJECT)
    try:
        assert agent.increase_budget(waiting["id"],model_requests=180)["status"]=="queued"
        resumed=drain(queue)[0]
        assert resumed["reason"]=="target_input" and resumed["usage"]["model_requests"]==49
        assert queue.run(waiting["id"])["config"]["limits"]["model_requests"]==180
    finally:agent.close()


def expire(queue,run):
    with queue.store.db:queue.store.db.execute("UPDATE runs SET lease_until=0 WHERE id=?",(run["id"],))
    queue.recover()


def owned_agent(queue,run):
    agent=Agent(queue.store.root,PROJECT)
    agent.store.guard=lambda:queue.assert_lease(run["id"],run["owner"],run["token"])
    return agent


def test_claimed_input_command_is_recovered_before_application(queue):
    submit(queue,["mock://catalog/A/shoes/a"])
    run=drain(queue)[0]
    target=MockPlatform(queue.store.root/"targets").collect("new")["asset"]
    queue.enqueue(run["id"],"input",{"target":target})
    claimed=queue.claim("dead")
    expire(queue,claimed)
    assert queue.run(run["id"])["status"]=="queued"
    assert drain(queue)[0]["status"]=="waiting_confirmation"


def test_replaying_applied_input_does_not_regenerate_a_new_review(queue):
    submit(queue,["mock://catalog/A/shoes/a"])
    run=drain(queue)[0]
    target=MockPlatform(queue.store.root/"targets").collect("new")["asset"]
    queue.enqueue(run["id"],"input",{"target":target})
    claimed=queue.claim("dead");agent=owned_agent(queue,claimed)
    try:
        first=agent.provide_input(run["id"],**claimed["command"]["payload"],resume_reason="target_input")
        usage=first["usage"]
    finally:agent.close()
    expire(queue,claimed)
    second=drain(queue)[0]
    assert second["status"]=="waiting_confirmation" and second["usage"]==usage
    assert queue.store.records(run["id"],"reviews")[0]["hash"]==first["review"]["hash"]


def test_approval_business_commit_before_checkpoint_is_idempotently_replayed(queue):
    submit(queue,["mock://catalog/A/shoes/a"],mode="concept_design",brief="Fixture")
    run=drain(queue)[0]
    review=queue.store.records(run["id"],"reviews")[0]
    decision={"action":"approve","hash":review["hash"]}
    queue.enqueue(run["id"],"decision",{"review_id":review["id"],"decision":decision})
    claimed=queue.claim("dead")
    # Inject the exact window after the wait node's business transaction, before checkpoint.
    with queue.store.db:
        queue.store.db.execute("INSERT INTO records VALUES(?,?,?,?)",(run["id"],"decisions",review["id"],canonical(decision)))
        review["status"]="approved"
        queue.store.db.execute("UPDATE records SET data=? WHERE job=? AND kind='reviews' AND key=?",(canonical(review),run["id"],review["id"]))
        queue.store.db.execute("UPDATE jobs SET status='running',reason=NULL WHERE id=?",(run["id"],))
    expire(queue,claimed)
    recovered=drain(queue)[0]
    assert recovered["status"]=="completed" and recovered["usage"]==run["usage"]


def test_recovered_changes_command_cannot_confirm_the_new_review(queue):
    submit(queue,["mock://catalog/A/shoes/a"],mode="concept_design",brief="Fixture")
    run=drain(queue)[0]
    review=queue.store.records(run["id"],"reviews")[0]
    decision={"action":"changes","hash":review["hash"],"feedback":"More space","change_scope":"task"}
    queue.enqueue(run["id"],"decision",{"review_id":review["id"],"decision":decision})
    claimed=queue.claim("dead");agent=owned_agent(queue,claimed)
    try:changed=agent.decide(run["id"],review["id"],decision)
    finally:agent.close()
    expire(queue,claimed)
    recovered=drain(queue)[0]
    assert recovered["status"]=="waiting_confirmation" and recovered["usage"]==changed["usage"]
    assert len(queue.store.records(run["id"],"reviews"))==2


def test_applied_budget_command_survives_crash_before_resume(queue,monkeypatch):
    submit(queue,["mock://catalog/A/shoes/a"],config={"limits":{"model_requests":3}})
    run=drain(queue)[0]
    queue.enqueue(run["id"],"budget",{"model_requests":180})
    claimed=queue.claim("dead");agent=owned_agent(queue,claimed)
    with monkeypatch.context() as patch:
        patch.setattr(Agent,"run",lambda *args,**kwargs:(_ for _ in ()).throw(RuntimeError("crash before resume")))
        try:
            with pytest.raises(RuntimeError):agent.increase_budget(run["id"],model_requests=180)
        finally:agent.close()
    assert queue.run(run["id"])["command"]["applied"]
    expire(queue,claimed)
    recovered=drain(queue)[0]
    assert recovered["reason"]=="target_input" and recovered["usage"]["model_requests"]==49


def test_applied_reference_refresh_is_not_repeated_after_crash(queue,monkeypatch):
    submit(queue,["mock://catalog/A/shoes/a"],config={"platform_options":{"unavailable":[f"ref{i:02}" for i in range(1,9)]}})
    run=drain(queue)[0]
    assert run["reason"]=="needs_evidence"
    candidates=[{"id":f"extra{i}","brand":"A","category":"shoes","series":"unspecified"} for i in range(5)]
    queue.enqueue(run["id"],"references",{"candidates":candidates})
    claimed=queue.claim("dead");agent=owned_agent(queue,claimed)
    with monkeypatch.context() as patch:
        patch.setattr(Agent,"run",lambda *args,**kwargs:(_ for _ in ()).throw(RuntimeError("crash before resume")))
        try:
            with pytest.raises(RuntimeError):agent.refresh_references(run["id"],candidates)
        finally:agent.close()
    expire(queue,claimed)
    recovered=drain(queue)[0]
    assert recovered["reason"]=="target_input"
    assert len(queue.store.records(run["id"],"round_plan_history"))==1


def test_busy_legacy_lock_does_not_drop_queued_input(queue):
    from visual_style_agent.storage import single_task_lock
    submit(queue,["mock://catalog/A/shoes/a"])
    run=drain(queue)[0]
    target=MockPlatform(queue.store.root/"targets").collect("new")["asset"]
    queue.enqueue(run["id"],"input",{"target":target})
    with single_task_lock(queue.store.root):
        assert drain(queue)[0]["command"]["kind"]=="input"
    with queue.store.db:queue.store.db.execute("UPDATE runs SET next_run_at=0 WHERE id=?",(run["id"],))
    assert drain(queue)[0]["status"]=="waiting_confirmation"


def test_reconciled_result_is_not_queried_or_submitted_again_after_crash(queue,monkeypatch):
    from visual_style_agent.adapters import MockImageBackend
    from visual_style_agent.storage import file_hash
    original=MockImageBackend.generate
    calls=0
    def lost(self,payload,directory):
        nonlocal calls
        calls+=1;original(self,payload,directory)
        raise TimeoutError("response lost")
    monkeypatch.setattr(MockImageBackend,"generate",lost)
    submit(queue,["mock://catalog/A/shoes/a"],mode="concept_design",brief="Fixture")
    run=drain(queue)[0]
    assert run["reason"]=="uncertain_external"
    stage="generation-1-attempt-0-image"
    operation=queue.store.get(run["id"],"image_operations",stage)
    path=Path(operation["directory"])/"output-1.png"
    manual={"operation_id":operation["operation_id"],"result":{"outputs":[{"path":str(path),"sha256":file_hash(path),"is_mock":True}],"is_mock":True}}
    payload={"stage":stage,"manual":manual,"note":"Checked fixture result"}
    queue.enqueue(run["id"],"reconcile",payload)
    claimed=queue.claim("dead");agent=owned_agent(queue,claimed)
    with monkeypatch.context() as patch:
        patch.setattr(Agent,"run",lambda *args,**kwargs:(_ for _ in ()).throw(RuntimeError("crash before resume")))
        try:
            with pytest.raises(RuntimeError):agent.reconcile_image(run["id"],**payload)
        finally:agent.close()
    expire(queue,claimed)
    recovered=drain(queue)[0]
    assert recovered["status"]=="waiting_confirmation" and recovered["usage"]["image_calls"]==1 and calls==1


@pytest.mark.parametrize('reason',['platform_restricted','platform_detail_missing'])
def test_detail_restriction_blocks_shared_account_and_requires_verified_access_to_unblock(queue,monkeypatch,reason):
    from visual_style_agent.browser_session import account_store
    from visual_style_agent.service import Service
    from visual_style_agent.storage import write_json
    original=MockPlatform.collect
    def restricted(self,product_id):
        if self.options.get('account_id')=='shared':raise NeedsInput(reason,'Fixture detail restriction')
        return original(self,product_id)
    monkeypatch.setattr(MockPlatform,'collect',restricted)
    batch=submit(queue,['mock://catalog/A/shoes/a','mock://catalog/B/shoes/b'],config={'platform_options':{'account_id':'shared'}})
    submit(queue,['mock://catalog/C/shoes/c'],config={'platform_options':{'account_id':'other'}})
    results=drain(queue)
    assert [r['reason'] for r in results]==[reason,'target_input']
    assert queue.run(batch['runs'][1]['id'])['status']=='queued'
    with pytest.raises(AgentError,match='paused'):queue.enqueue(results[0]['id'])
    with pytest.raises(AgentError,match='verify'):queue.unblock('account:shared')
    service=Service(queue.store.root)
    try:
        pending={r['run_id']:r for r in service.pending()}
        assert pending[results[0]['id']]['actions']==['inspect_platform_restriction','cancel']
        assert pending[batch['runs'][1]['id']]['actions']==[]
    finally:service.close()
    path=account_store({'account_id':'shared','session_directory':str(queue.store.root/'platform-sessions')})/'risk.json'
    write_json(path,{'status':'active','access_verified':False})
    with pytest.raises(AgentError,match='verify'):queue.unblock('account:shared')
    write_json(path,{'status':'active','access_verified':True,'verification_url':'https://detail.tmall.com/item.htm?id=100'})
    monkeypatch.setattr(MockPlatform,'collect',original)
    queue.unblock('account:shared');queue.enqueue(results[0]['id'])
    assert all(r['reason']=='target_input' for r in drain(queue))


def test_standalone_detail_pause_blocks_queue_before_claim(queue):
    from visual_style_agent.browser_session import account_store
    from visual_style_agent.storage import write_json
    batch=submit(queue,['mock://catalog/A/shoes/a'],config={'platform_options':{'account_id':'shared'}})
    ident=batch['runs'][0]['id']
    queue.store.db.execute("UPDATE runs SET config=json_set(config,'$.execution','custom','$.provider_module','/unused.mjs','$.image_adapter','builtins:dict','$.platform_adapter',?) WHERE id=?",
        ('visual_style_agent.tmall:TmallPlatform',ident))
    path=account_store({'account_id':'shared','session_directory':str(queue.store.root/'platform-sessions')})/'risk.json'
    write_json(path,{'status':'paused','reason':'platform_detail_missing'})
    assert queue.claim() is None and queue.run(ident)['status']=='queued'
    assert queue.store.db.execute("SELECT reason FROM resource_pauses WHERE resource='account:shared'").fetchone()[0]=='platform_detail_missing'
    with pytest.raises(AgentError,match='verify'):queue.unblock('account:shared')
