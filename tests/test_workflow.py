import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from visual_style_agent.domain import AgentConfig, AgentError, InjectedCrash
from visual_style_agent.engine import Agent
from visual_style_agent.review import deliver
from visual_style_agent.skills import load_skill
from visual_style_agent.storage import Store, file_hash, single_task_lock

PROJECT=Path(__file__).resolve().parents[1]


@pytest.fixture
def agent(tmp_path):
    instance=Agent(tmp_path/"data",PROJECT)
    yield instance
    instance.close()


def demo(agent, config=None, **kwargs):
    job=agent.create(config or AgentConfig(),demo_target=True,**kwargs)
    return job,agent.run(job)


def approve(agent,job,result,scope="generation"):
    review=result["review"]
    decision={"action":"approve","hash":review["hash"],"scope":scope}
    return agent.decide(job,review["id"],decision)


def test_complete_pipeline_requires_human_and_uses_real_pi_loop(agent):
    job,result=demo(agent)
    assert (result["rounds"],result["products"],result["status"])==(5,6,"waiting_confirmation")
    assert agent.run(job)["status"]=="waiting_confirmation"
    assert result["is_mock"] is True
    review=result["review"]
    assert review["bundle"]["run"]["execution_validated"] is False
    loaded=load_skill(review["bundle"]["artifact"])
    assert loaded["sha256"]==review["bundle"]["run"]["skill_hash"]
    assert len(loaded["reference_index"])==6
    events=agent.store.events(job)
    assert any(e["type"]=="pi_ready" and 'pi-agent-core' in e["data"] for e in events)
    assert any('tool_execution_start' in e["data"] for e in events)
    stages=agent.store.db.execute("SELECT task,COUNT(*) FROM stages WHERE job=? GROUP BY task",(job,)).fetchall()
    assert dict(stages)=={"observe":6,"initialize":1,"choose":5,"compare":5,"revise":5,
                          "synthesize":1,"author":1,"analyze_target":1,"plan":1,"generate":1,"evaluate":1}
    assert result["usage"]=={"model_requests":56,"tool_calls":28,"image_calls":1}
    completed=approve(agent,job,result)
    assert completed["status"]=="completed"
    assert agent.store.records(job,"accepted_skills")==[]
    assert completed["is_mock"] is True


def test_post_commit_crash_replays_no_completed_model_calls(tmp_path):
    root=tmp_path/"recovery"
    a=Agent(root,PROJECT)
    job=a.create(AgentConfig(),demo_target=True)
    with pytest.raises(InjectedCrash):a.run(job,crash_after_round=3)
    assert len(a.store.rounds(job))==3
    first=a.store.counters(job)
    assert first["model_requests"]==28
    a.close()
    b=Agent(root,PROJECT)
    try:
        result=b.run(job)
        assert result["rounds"]==5 and result["status"]=="waiting_confirmation"
        assert result["usage"]["model_requests"]==56
        assert len({r["product_id"] for r in b.store.rounds(job)})==5
        assert b.run(job)["usage"]==result["usage"]
    finally:b.close()


def test_actual_cli_process_crash_and_resume(tmp_path):
    root=tmp_path/"cli"
    cmd=[sys.executable,"-m","visual_style_agent","--project",str(PROJECT),"--data-dir",str(root)]
    import os
    env=os.environ | {"PYTHONPATH":str(PROJECT/"src")}
    crashed=subprocess.run(cmd+["demo","--job-id","restart-demo","--crash-after-round","3"],env=env,capture_output=True,text=True)
    assert crashed.returncode==75,crashed.stderr
    resumed=subprocess.run(cmd+["resume","restart-demo"],env=env,capture_output=True,text=True)
    assert resumed.returncode==0,resumed.stderr
    result=json.loads(resumed.stdout)
    assert result["rounds"]==5 and result["usage"]["model_requests"]==56
    assert result["status"]=="waiting_confirmation"


def test_notification_retry_does_not_regenerate(agent):
    config=AgentConfig(notification="mock-fail")
    job,result=demo(agent,config)
    assert result["notification"]["status"]=="failed"
    assert result["status"]=="waiting_confirmation"
    before=result["usage"]
    notice=deliver(agent.store,job,result["review"]["id"])
    assert notice["status"]=="sent" and notice["attempts"]==2
    assert deliver(agent.store,job,result["review"]["id"])["attempts"]==2
    assert agent.summary(job)["usage"]==before


def test_target_missing_waits_without_generating(agent):
    job=agent.create(AgentConfig())
    result=agent.run(job)
    assert result["status"]=="waiting_input" and result["reason"]=="target_input"
    assert result["rounds"]==5 and result["usage"].get("image_calls",0)==0
    from visual_style_agent.adapters import MockPlatform
    fixture=Path(MockPlatform(agent.root/"new-target").collect("unseen")["asset"])
    result=agent.provide_input(job,target=str(fixture))
    assert result["status"]=="waiting_confirmation"


def test_concept_requires_brief_but_no_target(agent):
    job=agent.create(AgentConfig(),mode="concept_design",brief="A synthetic concept fixture")
    result=agent.run(job)
    assert result["status"]=="waiting_confirmation"
    assert result["review"]["bundle"]["target"] is None


def test_budget_is_durable_and_increase_does_not_reset(agent):
    config=AgentConfig(limits={"model_requests":3})
    job,result=demo(agent,config)
    assert result["reason"]=="budget_exceeded"
    assert result["usage"]["model_requests"]==3
    result=agent.increase_budget(job,180)
    assert result["status"]=="waiting_confirmation"
    # One accepted model request in the interrupted stage is conservatively retained.
    assert result["usage"]["model_requests"]==57


def test_duplicate_and_wrong_brand_candidates_excluded_and_missing_replaced(agent):
    config=AgentConfig(platform_options={"unavailable":["ref03"]})
    job,result=demo(agent,config)
    ids={r["product_id"] for r in agent.store.rounds(job)}
    assert result["rounds"]==5
    assert "ref03" not in ids and "wrong-brand" not in ids and "seed" not in ids
    assert "ref06" in ids


def test_skill_is_portable_without_original_assets(agent,tmp_path):
    job,result=demo(agent)
    artifact=dict(result["review"]["bundle"]["artifact"])
    relocated=tmp_path/"portable.skill"
    shutil.copyfile(artifact["archive"],relocated)
    artifact["archive"]=str(relocated)
    shutil.rmtree(agent.root/"jobs"/job/"assets")
    loaded=load_skill(artifact,tmp_path/"reloaded")
    assert len(loaded["reference_index"])==6
    assert len(loaded["reference_images"])==6
    assert all(file_hash(Path(item["path"]))==item["sha256"] for item in loaded["reference_images"])
    assert "MOCK ONLY" in loaded["instructions"]
    with relocated.open("ab") as f:f.write(b"tamper")
    with pytest.raises(AgentError,match="hash mismatch"):load_skill(artifact)


def test_task_changes_reuse_package_and_reject_old_review(agent):
    job,result=demo(agent)
    old=result["review"]
    changed=agent.decide(job,old["id"],{"action":"changes","hash":old["hash"],"feedback":"More spacing", "change_scope":"task"})
    assert changed["review"]["id"]!=old["id"]
    assert changed["review"]["bundle"]["artifact"]["sha256"]==old["bundle"]["artifact"]["sha256"]
    assert changed["usage"]["image_calls"]==2
    with pytest.raises(AgentError):approve(agent,job,result)


def test_skill_changes_repackage_reload_and_require_new_confirmation(agent):
    job,result=demo(agent)
    old=result["review"]
    changed=agent.decide(job,old["id"],{"action":"changes","hash":old["hash"],"feedback":"Update the style recipe", "change_scope":"skill"})
    assert changed["status"]=="waiting_confirmation"
    assert changed["review"]["bundle"]["artifact"]["sha256"]!=old["bundle"]["artifact"]["sha256"]
    assert len(agent.store.records(job,"load_receipts"))==2
    approve(agent,job,changed,scope="skill")
    assert len(agent.store.records(job,"accepted_skills"))==1


def test_output_tamper_cannot_be_approved(agent):
    job,result=demo(agent)
    output=Path(result["review"]["bundle"]["outputs"][0]["path"])
    output.write_bytes(b"changed")
    with pytest.raises(AgentError,match="changed"):approve(agent,job,result)
    assert agent.summary(job)["status"]=="waiting_confirmation"


def test_single_task_lock_and_pending_job_guard(agent):
    from concurrent.futures import ThreadPoolExecutor

    agent.create(AgentConfig())
    with pytest.raises(AgentError):agent.create(AgentConfig())
    with single_task_lock(agent.root):
        with single_task_lock(agent.root/'..'/agent.root.name):
            pass
        def acquire_elsewhere():
            with single_task_lock(agent.root):
                return True
        with ThreadPoolExecutor(max_workers=1) as pool:
            with pytest.raises(AgentError,match='Another task'):
                pool.submit(acquire_elsewhere).result(timeout=5)
        command=[sys.executable,'-B','-c','from pathlib import Path; from visual_style_agent.storage import single_task_lock; '
            'import sys; single_task_lock(Path(sys.argv[1])).__enter__()',str(agent.root)]
        import os
        env=os.environ|{'PYTHONPATH':str(PROJECT/'src')}
        refused=subprocess.run(command,env=env,capture_output=True,text=True,timeout=5)
        assert refused.returncode!=0 and 'Another task is running' in refused.stderr
    assert acquire_elsewhere()


def test_hard_exit_after_commit_recovers_without_rebilling(tmp_path):
    import os
    root=tmp_path/"hard-crash"
    cmd=[sys.executable,"-m","visual_style_agent","--project",str(PROJECT),"--data-dir",str(root)]
    env=os.environ | {"PYTHONPATH":str(PROJECT/"src")}
    crashed=subprocess.run(cmd+["demo","--job-id","hard-demo","--crash-after-round","3","--hard-crash"],env=env,capture_output=True,text=True)
    assert crashed.returncode==86,crashed.stderr
    store=Store(root)
    assert len(store.rounds("hard-demo"))==3
    assert store.counters("hard-demo")["model_requests"]==28
    store.close()
    recovered=subprocess.run(cmd+["resume","hard-demo"],env=env,capture_output=True,text=True)
    assert recovered.returncode==0,recovered.stderr
    result=json.loads(recovered.stdout)
    assert result["status"]=="waiting_confirmation"
    assert result["rounds"]==5 and result["usage"]["model_requests"]==56


def test_stage_budget_caps_real_pi_followup(agent):
    job,result=demo(agent,AgentConfig(limits={"stage_requests":1}))
    assert result["reason"]=="budget_exceeded"
    assert result["usage"]["model_requests"]==1
    assert result["usage"].get("image_calls",0)==0


def test_model_cannot_cite_uncollected_evidence():
    from visual_style_agent.skills import validate_style
    style={"rules":[{"id":"r1","layer":"brand_visual","dimension":"lighting","instruction":"test",
                      "evidence":["invented"],"exceptions":[]}],
           "support_products":["seed"],"validation_status":"mock_only","is_mock":True}
    with pytest.raises(AgentError,match="outside"):validate_style(style,[{"id":"seed"}])
    style["rules"][0]["evidence"]=["invented:1"]
    with pytest.raises(AgentError,match="outside"):validate_style(style,[{"id":"seed"}])


def test_image_level_evidence_is_credited_to_its_studied_product():
    from visual_style_agent.skills import validate_style
    rule={"id":"r1","layer":"brand_visual","dimension":"lighting","instruction":"test","evidence":["seed:1","seed:3"],"exceptions":[]}
    style={"rules":[rule],"support_products":["seed"],"validation_status":"mock_only","is_mock":True,
           "missing_dimensions":["product","layout","detail","outfit"],"missing_layers":["category","task_recipe"]}
    assert validate_style(style,[{"id":"seed"}],{"seed:1","seed:3"})["rules"][0]["evidence"]==["seed"]
    # Without a registered image number the id stays foreign; the error lists the allowed product ids.
    with pytest.raises(AgentError,match="seed:3.*allowed product ids: seed"):
        validate_style(style,[{"id":"seed"}],{"seed:1"})
    with pytest.raises(AgentError,match="outside"):validate_style(style,[{"id":"seed"}])


def test_stage_budget_persists_and_can_be_explicitly_increased(agent):
    job,result=demo(agent,AgentConfig(limits={"stage_requests":1}))
    before=result["usage"]["model_requests"]
    assert agent.run(job)["usage"]["model_requests"]==before
    result=agent.increase_budget(job,stage_requests=8)
    assert result["status"]=="waiting_confirmation"
    assert result["usage"]["model_requests"]==57


def test_skill_loader_rejects_path_traversal_even_with_matching_archive_hash(tmp_path):
    import zipfile
    path=tmp_path/"bad.skill"
    with zipfile.ZipFile(path,"w") as archive:archive.writestr("../escape","bad")
    with pytest.raises(AgentError,match="Unsafe"):load_skill({"archive":str(path),"sha256":file_hash(path)})


def test_learning_target_is_rejected_and_can_be_replaced(agent):
    job=agent.create(AgentConfig())
    agent.run(job)
    seed=agent.root/"jobs"/job/"assets"/"seed.png"
    paused=agent.provide_input(job,target=str(seed))
    assert paused["reason"]=="target_is_learning_sample"
    from visual_style_agent.adapters import MockPlatform
    target=MockPlatform(agent.root/"external-fixture").collect("new-product")["asset"]
    recovered=agent.provide_input(job,target=target)
    assert recovered["status"]=="waiting_confirmation"
