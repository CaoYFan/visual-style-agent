import json
from pathlib import Path

import pytest

from visual_style_agent.domain import AgentConfig, InjectedCrash
from visual_style_agent.engine import Agent
from visual_style_agent.links import Ingress, LinkWorker
from visual_style_agent.progress import nodes
from visual_style_agent.scheduler import Scheduler
from visual_style_agent.service import Service
from visual_style_agent.storage import canonical
from visual_style_agent.worker import Worker


@pytest.fixture
def service(tmp_path):
    service=Service(tmp_path/"data")
    yield service
    service.close()


def submit(service,items=None,**options):
    ident=service.ingress.submit({"items":items or ["mock://catalog/A/shoes/one"],**options})
    link=LinkWorker(service.store.root)
    try:link.drain(mock_only=True)
    finally:link.close()
    return service.batch(ident)


def drain(service):
    worker=Worker(service.store.root)
    try:return worker.drain()
    finally:worker.close()


def test_planned_nodes_before_execution_and_real_timings_after(service):
    batch=submit(service);ident=batch["runs"][0]["id"]
    assert all(n["status"]=="pending" and not n["attempts"] for n in service.run(ident)["nodes"])
    drain(service)
    run=service.run(ident)
    seed=next(n for n in run["nodes"] if n["node_key"]=="seed")
    assert seed["status"]=="succeeded" and seed["ended_at"]>=seed["started_at"] and seed["elapsed_ms"]>=0
    model=next(n for n in run["nodes"] if n["node_key"]=="seed-observe")
    assert model["parent"]=="seed" and model["outputs"]["stage_run_id"]=="seed-observe"
    assert model["usage"]["model_requests"]==2
    assert any(n["kind"]=="tool" and n["parent"]=="seed" for n in run["nodes"])
    waiting=next(n for n in run["nodes"] if n["node_key"]=="generation-1/task_input")
    assert waiting["status"]=="waiting_input" and waiting["reason"]=="target_input"
    assert waiting["actions"]==["provide_target"]


def test_failed_node_error_survives_restart_and_other_brand_runs(service,monkeypatch):
    from visual_style_agent.adapters import MockPlatform
    original=MockPlatform.collect
    def fail(self,ident):
        if self.options.get("brand")=="A":raise RuntimeError("fixture collection failure")
        return original(self,ident)
    monkeypatch.setattr(MockPlatform,"collect",fail)
    batch=submit(service,["mock://catalog/A/shoes/one","mock://catalog/B/shoes/two"])
    results=drain(service)
    assert results[0]["status"]=="failed" and results[1]["reason"]=="target_input"
    again=Service(service.store.root)
    try:
        seed=next(n for n in again.run(results[0]["id"])["nodes"] if n["node_key"]=="seed")
        assert seed["status"]=="failed" and "fixture collection failure" in seed["error"]
        assert any(n["status"]=="skipped" for n in again.run(results[0]["id"])["nodes"])
    finally:again.close()


def test_attempt_history_records_replay_without_rebilling(service):
    agent=Agent(service.store.root)
    try:
        ident=agent.create(AgentConfig(),demo_target=True)
        with pytest.raises(InjectedCrash):agent.run(ident,crash_after_round=3)
        result=agent.run(ident)
        round_three=next(n for n in nodes(agent.store,ident) if n["node_key"]=="round-3/reference")
        assert len(round_three["attempts"])==2 and round_three["status"]=="succeeded"
        assert round_three["attempts"][-1]["usage"]["model_requests"]==0
        assert result["usage"]["model_requests"]==56
    finally:agent.close()


def test_old_ledger_projection_preserves_success_without_inventing_timings(service):
    batch=submit(service);run=drain(service)[0]
    with service.store.transaction():service.store.db.execute("DELETE FROM node_runs WHERE job=?",(run["id"],))
    recovered=service.run(run["id"])["nodes"]
    seed=next(n for n in recovered if n["node_key"]=="seed")
    assert seed["status"]=="succeeded" and seed["elapsed_ms"] is None
    assert seed["metadata"]["source"]=="legacy_business_ledger"
    assert next(n for n in recovered if n["node_key"]=="generation-1/task_input")["status"]=="waiting_input"


def test_compile_nodes_are_preserved_in_workflow_projection(service):
    ident=submit(service)["runs"][0]["id"]
    with service.store.node(ident,"generation-1-slot-001-plan","compile",{}):
        row=next(n for n in service.run(ident)["nodes"] if n["node_key"]=="generation-1-slot-001-plan")
        assert row["kind"]==row["attempts"][0]["kind"]=="compile"
        assert row["status"]=="running" and row["outputs"]=={}


def test_snapshot_cursor_and_events_are_consistent_and_durable(service):
    initial=service.snapshot()
    batch=submit(service)
    page=service.events(initial["cursor"],1000)
    assert page["events"] and all(e["id"]>initial["cursor"] for e in page["events"])
    drain(service)
    snapshot=service.snapshot()
    assert snapshot["runs"][0]["status"]=="waiting_input"
    assert not service.events(snapshot["cursor"])["events"]
    assert any(e["kind"]=="runtime" for e in service.events(0,1000)["events"])
    assert service.events(0,1000,run_id="no-such-run")["events"]==[]
    assert service.events(0,1000,run_id="no-such-run")["next_cursor"]>0


def test_heartbeat_does_not_invalidate_frontend_version(service):
    batch=submit(service);run=service.scheduler.claim("owner")
    version=service.store.version("run",run["id"])
    service.scheduler.heartbeat(run["id"],"owner",run["token"])
    assert service.store.version("run",run["id"])==version


def test_pending_contains_validation_identity_budget_and_review(service):
    waiting=service.ingress.submit({"items":["https://public.example/item"]})
    assert any(p["status"]=="validating" and not p["actions"] for p in service.pending())
    worker=LinkWorker(service.store.root,lambda u:{"status":"valid","reason":"reachable","identity":{}})
    try:worker.drain()
    finally:worker.close()
    assert any(p["actions"]==["identify"] for p in service.pending())
    submit(service,["mock://catalog/A/shoes/one"],config={"limits":{"model_requests":1}})
    drain(service)
    assert any(p["reason"]=="budget_exceeded" and "increase_budget" in p["actions"] for p in service.pending())
    submit(service,["mock://catalog/B/shoes/two"],mode="concept_design",brief="Fixture")
    drain(service)
    assert any(p["actions"]==["approve","changes","reject"] for p in service.pending())
