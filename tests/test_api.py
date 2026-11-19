import base64
import http.client
import json
import threading
import time
from pathlib import Path

import pytest

from visual_style_agent.api import APIServer, api_token
from visual_style_agent.adapters import MockPlatform
from visual_style_agent.links import probe_url
from visual_style_agent.scheduler import Scheduler
from visual_style_agent.service import Service, ServiceError
from visual_style_agent.worker import Worker


TOKEN="offline-test-token-that-is-long-enough"


@pytest.fixture
def server(tmp_path):
    state={}
    def validator(url):
        if state.get("error"):return {"status":"error","reason":"fixture_timeout","identity":{}}
        return probe_url(url) if url.startswith("mock:") else {"status":"valid","reason":"offline_fixture","identity":{}}
    server=APIServer(tmp_path/"data",port=0,token=TOKEN,validator=validator)
    server.validation_state=state
    thread=threading.Thread(target=server.serve_forever,kwargs={"poll_interval":.05},daemon=True);thread.start()
    yield server
    server.shutdown();server.server_close();thread.join(timeout=2)


def call(server,method,path,body=None,key=None,version=None,auth=True,headers=None):
    connection=http.client.HTTPConnection("127.0.0.1",server.server_port,timeout=5)
    fields={"Authorization":"Bearer "+TOKEN} if auth else {}
    if body is not None:fields["Content-Type"]="application/json"
    if key:fields["Idempotency-Key"]=key
    if version is not None:fields["If-Match"]=str(version)
    fields.update(headers or {})
    connection.request(method,path,json.dumps(body) if body is not None else None,fields)
    response=connection.getresponse();data=response.read();status=response.status;response_headers=dict(response.getheaders());connection.close()
    return status,json.loads(data) if "application/json" in response_headers.get("Content-Type","") else data,response_headers


def wait_for(callback):
    deadline=time.monotonic()+5
    while True:
        result=callback()
        if result:return result
        assert time.monotonic()<deadline
        time.sleep(.02)


def submit(server,items=None,**options):
    status,batch,_=call(server,"POST","/v1/batches",{"items":items or ["mock://catalog/A/shoes/one"],**options},key="batch-"+str(time.time_ns()))
    assert status==202,batch
    return batch


def ready_batch(server,batch):
    return wait_for(lambda:(value if (value:=call(server,"GET","/v1/batches/"+batch["id"])[1])["runs"] else None))


def drain(server):
    worker=Worker(server.root)
    try:return worker.drain()
    finally:worker.close()


def test_auth_origin_host_and_write_protection(server):
    assert call(server,"GET","/v1/tasks",auth=False)[0]==401
    assert call(server,"GET","/v1/tasks",headers={"Origin":"https://evil.invalid"})[0]==403
    assert call(server,"GET","/v1/tasks",headers={"Host":"evil.invalid"})[0]==403
    assert call(server,"POST","/v1/batches",{"items":["mock://catalog/A/shoes/one"]})[0]==400
    assert call(server,"GET","/v1/tasks?token="+TOKEN,auth=False)[0]==401


def test_token_file_is_private_and_bind_is_local(tmp_path):
    root=tmp_path/"data"
    token=api_token(root)
    assert len(token)>=32 and (root/"api-token").stat().st_mode & 0o077==0
    assert api_token(root)==token
    (root/"api-token").chmod(0o644)
    with pytest.raises(Exception,match="private"):api_token(root)
    with pytest.raises(Exception,match="127.0.0.1"):APIServer(root,host="0.0.0.0",token=TOKEN)


def test_idempotent_submission_and_changed_body_conflict(server):
    body={"items":["mock://catalog/A/shoes/one"]}
    first=call(server,"POST","/v1/batches",body,key="stable")
    second=call(server,"POST","/v1/batches",body,key="stable")
    assert first[:2]==second[:2]
    assert call(server,"POST","/v1/batches",{"items":["mock://catalog/B/shoes/two"]},key="stable")[0]==409
    assert len(call(server,"GET","/v1/batches")[1]["batches"])==1


def test_version_required_stale_rejected_and_replayed_command_is_cached(server):
    batch=ready_batch(server,submit(server));run=batch["runs"][0]
    current=call(server,"GET","/v1/runs/"+run["id"])[1]
    path=f"/v1/runs/{run['id']}/priority"
    assert call(server,"POST",path,{"priority":10},key="no-version")[0]==428
    assert call(server,"POST",path,{"priority":10},key="bad-version",version=999)[0]==409
    result=call(server,"POST",path,{"priority":10},key="priority",version=current["version"])
    assert result[0]==202
    assert call(server,"POST",path,{"priority":10},key="priority",version=current["version"])[:2]==result[:2]
    assert call(server,"POST",path,{"priority":20},key="stale",version=current["version"])[0]==409


def test_api_snapshot_nodes_pending_and_no_secrets(server):
    batch=ready_batch(server,submit(server,config={"platform_options":{"password":"not-for-api","account_id":"fixture"}}))
    drain(server)
    status,snapshot,_=call(server,"GET","/v1/snapshot")
    assert status==200 and len(snapshot["tasks"])==1 and snapshot["cursor"]>0
    assert "not-for-api" not in json.dumps(snapshot)
    run=snapshot["runs"][0]
    assert run["status"]=="waiting_input" and run["progress"]["reference_rounds"]==5
    assert any(n["status"]=="succeeded" and n["elapsed_ms"] is not None for n in run["nodes"])
    waiting=next(n for n in run["nodes"] if n["node_key"]=="generation-1/task_input")
    assert waiting["status"]=="waiting_input" and waiting["actions"]==["provide_target"]
    assert any(p["actions"]==["provide_target"] for p in snapshot["pending"])
    assert call(server,"GET",f"/v1/runs/{run['id']}/nodes")[0]==200
    assert call(server,"GET","/v1/schema")[1]["schema_version"]==1
    assert len(call(server,"GET","/v1/workflow?reference_count=5")[1]["nodes"])>5


def test_upload_target_queued_input_review_and_artifact_delivery(server):
    batch=ready_batch(server,submit(server));run=drain(server)[0]
    image=Path(MockPlatform(server.root/"fixture-target").collect("unseen")["asset"])
    status,asset,_=call(server,"POST","/v1/assets",{"data":base64.b64encode(image.read_bytes()).decode()},key="upload")
    assert status==201
    current=call(server,"GET",f"/v1/runs/{run['id']}")[1]
    assert call(server,"POST",f"/v1/runs/{run['id']}/inputs",{"target_asset":asset["id"]},key="input",version=current["version"])[0]==202
    assert drain(server)[0]["status"]=="waiting_confirmation"
    current=call(server,"GET",f"/v1/runs/{run['id']}")[1]
    review=current["reviews"][-1]
    image_asset=next(a for a in current["artifacts"] if a["kind"]=="image")
    status,data,_=call(server,"GET",image_asset["url"])
    assert status==200 and data.startswith(b"\x89PNG")
    assert call(server,"GET",f"/v1/runs/{run['id']}/artifacts/not-registered")[0]==404
    assert call(server,"POST",f"/v1/runs/{run['id']}/reviews/{review['id']}/decision",{"action":"approve","hash":review["hash"]},key="approve",version=current["version"])[0]==202
    assert drain(server)[0]["status"]=="completed"


def test_bad_asset_and_invalid_action_leave_state_unchanged(server):
    batch=ready_batch(server,submit(server));run=batch["runs"][0]
    before=call(server,"GET",f"/v1/runs/{run['id']}")[1]
    assert call(server,"POST","/v1/assets",{"data":"not base64"},key="bad-upload")[0]==400
    assert call(server,"POST",f"/v1/runs/{run['id']}/inputs",{"target":"/etc/passwd"},key="bad-input",version=before["version"])[0]==400
    after=call(server,"GET",f"/v1/runs/{run['id']}")[1]
    assert after["version"]==before["version"] and after["status"]=="queued"


def test_fixed_skill_generation_is_queued_and_skips_learning(server):
    ready_batch(server,submit(server,mode="concept_design",brief="Fixture"));original=drain(server)[0]
    source=call(server,"GET",f"/v1/runs/{original['id']}")[1]
    skill=next(a for a in source["artifacts"] if a["kind"]=="skill")
    status,response,_=call(server,"POST","/v1/generations",{"source_run_id":original["id"],"skill_hash":skill["id"],"mode":"concept_design","brief":"New fixture"},key="reuse")
    assert status==202,response
    result=drain(server)[0]
    assert result["status"]=="waiting_confirmation" and result["usage"]["model_requests"]==8
    assert call(server,"GET",f"/v1/runs/{result['id']}")[1]["progress"]["learning_source"]=="archive"


def test_notification_retry_does_not_generate_again(server):
    ready_batch(server,submit(server,mode="concept_design",brief="Fixture",config={"notification":"mock-fail"}))
    result=drain(server)[0]
    run=call(server,"GET",f"/v1/runs/{result['id']}")[1]
    review=run["reviews"][-1]
    assert review["notification"]["status"]=="failed"
    events=call(server,"GET",f"/v1/runs/{result['id']}/events?limit=1000")[1]["events"]
    assert any(e["event"]=="reviews.changed" and e["entity_id"]==review["id"] for e in events)
    assert any(p["kind"]=="notification" for p in call(server,"GET","/v1/pending")[1]["pending"])
    path=f"/v1/runs/{result['id']}/notifications/{review['id']}/retry"
    assert call(server,"POST",path,{},key="notify",version=run["version"])[0]==202
    retried=drain(server)[0]
    assert retried["usage"]==result["usage"]
    assert call(server,"GET",f"/v1/runs/{result['id']}")[1]["reviews"][-1]["notification"]["status"]=="sent"


def read_sse(server,after=0):
    connection=http.client.HTTPConnection("127.0.0.1",server.server_port,timeout=3)
    connection.request("GET","/v1/events",headers={"Authorization":"Bearer "+TOKEN,"Accept":"text/event-stream","Last-Event-ID":str(after)})
    response=connection.getresponse()
    assert response.status==200
    while True:
        line=response.readline()
        if line.startswith(b"data: "):
            event=json.loads(line[6:]);connection.close();return event


def test_sse_resume_history_and_snapshot_cursor_without_gaps(server):
    snap=call(server,"GET","/v1/snapshot")[1]
    batch=submit(server)
    first=read_sse(server,snap["cursor"])
    second=read_sse(server,first["id"])
    assert second["id"]>first["id"]>snap["cursor"]
    page=call(server,"GET",f"/v1/events?after={snap['cursor']}&limit=1000")[1]
    ids=[e["id"] for e in page["events"]]
    assert first["id"] in ids and second["id"] in ids and len(ids)==len(set(ids))
    assert call(server,"GET","/v1/events?after=-1")[0]==400


def test_client_disconnect_does_not_cancel_production_worker(server):
    ready_batch(server,submit(server,mode="concept_design",brief="Fixture"))
    read_sse(server)
    result=drain(server)[0]
    assert result["status"]=="waiting_confirmation"


def test_fast_validation_feedback_is_independent_of_production_slot(tmp_path):
    gate=threading.Event();started=threading.Event()
    def slow(url):
        if url.startswith("https:"):started.set();gate.wait(3)
        return {"status":"valid","reason":"offline_fixture","identity":{}}
    server=APIServer(tmp_path/"data",port=0,token=TOKEN,validator=slow)
    thread=threading.Thread(target=server.serve_forever,kwargs={"poll_interval":.05},daemon=True);thread.start()
    try:
        start=time.monotonic()
        batch=submit(server,[{"value":"https://public.example/p","brand":{"name":"Alpha"},"category":"shoes"}])
        assert time.monotonic()-start<1 and batch["runs"]==[] and batch["items"][0]["status"]=="validating"
        assert started.wait(1)
        fast=ready_batch(server,submit(server,["mock://catalog/B/shoes/two"]))
        assert fast["runs"]
        assert drain(server)[0]["reason"]=="target_input"
        gate.set()
        ready_batch(server,batch)
    finally:gate.set();server.shutdown();server.server_close();thread.join(timeout=2)


def test_compare_and_write_is_atomic_for_two_clients(server):
    from concurrent.futures import ThreadPoolExecutor
    batch=ready_batch(server,submit(server));run=call(server,"GET",f"/v1/runs/{batch['runs'][0]['id']}")[1]
    def change(priority):return call(server,"POST",f"/v1/runs/{run['id']}/priority",{"priority":priority},key=f"p-{priority}",version=run["version"])[0]
    with ThreadPoolExecutor(max_workers=2) as pool:statuses=list(pool.map(change,[10,20]))
    assert sorted(statuses)==[202,409]


def test_failed_write_rolls_back_idempotency_and_versions(server):
    batch=ready_batch(server,submit(server));run=call(server,"GET",f"/v1/runs/{batch['runs'][0]['id']}")[1]
    path=f"/v1/runs/{run['id']}/priority"
    assert call(server,"POST",path,{"priority":10_000_000},key="recover-key",version=run["version"])[0]==400
    assert call(server,"POST",path,{"priority":10},key="recover-key",version=run["version"])[0]==202


def test_api_link_failure_retry_and_identity_cannot_swap_url(server):
    server.validation_state["error"]=True
    batch=submit(server,["https://public.example/p"])
    item=wait_for(lambda:(i if (i:=call(server,"GET",f"/v1/items/{batch['items'][0]['id']}")[1])["validation"]["status"]=="error" else None))
    assert not call(server,"GET",f"/v1/batches/{batch['id']}")[1]["runs"]
    server.validation_state.clear()
    assert call(server,"POST",f"/v1/items/{item['id']}/retry-validation",{},key="retry",version=item["version"])[0]==202
    item=wait_for(lambda:(i if (i:=call(server,"GET",f"/v1/items/{item['id']}")[1])["validation"]["status"]=="valid" else None))
    malicious={"value":"http://127.0.0.1/private","brand":{"name":"A"},"category":"shoes"}
    assert call(server,"POST",f"/v1/items/{item['id']}/identify",malicious,key="swap",version=item["version"])[0]==400
    valid={"brand":{"name":"A"},"category":"shoes"}
    assert call(server,"POST",f"/v1/items/{item['id']}/identify",valid,key="identify",version=item["version"])[0]==202
    assert ready_batch(server,batch)["runs"]


def test_api_budget_version_and_queued_budget_command(server):
    batch=ready_batch(server,submit(server,config={"limits":{"model_requests":1}}))
    waiting=drain(server)[0]
    assert waiting["reason"]=="budget_exceeded"
    budget=call(server,"GET",f"/v1/budgets/batch/{batch['id']}")[1]
    assert call(server,"POST",f"/v1/budgets/batch/{batch['id']}",{"limits":{"model_requests":11000}},key="aggregate",version=budget["version"])[0]==200
    run=call(server,"GET",f"/v1/runs/{waiting['id']}")[1]
    assert call(server,"POST",f"/v1/runs/{waiting['id']}/budget",{"model_requests":180},key="run-budget",version=run["version"])[0]==202
    resumed=drain(server)[0]
    assert resumed["reason"]=="target_input" and resumed["usage"]["model_requests"]>waiting["usage"]["model_requests"]


def test_api_old_review_hash_cannot_accept_new_result(server):
    ready_batch(server,submit(server,mode="concept_design",brief="Fixture"));result=drain(server)[0]
    first=call(server,"GET",f"/v1/runs/{result['id']}")[1];review=first["reviews"][-1]
    changes={"action":"changes","hash":review["hash"],"feedback":"More space","change_scope":"task"}
    assert call(server,"POST",f"/v1/runs/{result['id']}/reviews/{review['id']}/decision",changes,key="changes",version=first["version"])[0]==202
    drain(server)
    current=call(server,"GET",f"/v1/runs/{result['id']}")[1]
    assert current["reviews"][-1]["id"]!=review["id"]
    assert call(server,"POST",f"/v1/runs/{result['id']}/reviews/{review['id']}/decision",{"action":"approve","hash":review["hash"]},key="old",version=current["version"])[0]==409


def test_changed_artifact_is_not_served_or_approved(server):
    ready_batch(server,submit(server,mode="concept_design",brief="Fixture"));result=drain(server)[0]
    current=call(server,"GET",f"/v1/runs/{result['id']}")[1]
    review=current["reviews"][-1]
    Path(review["bundle"]["outputs"][0]["path"]).write_bytes(b"tampered")
    artifact=next(a for a in current["artifacts"] if a["kind"]=="image")
    assert call(server,"GET",artifact["url"])[0]==409
    assert call(server,"POST",f"/v1/runs/{result['id']}/reviews/{review['id']}/decision",{"action":"approve","hash":review["hash"]},key="tampered",version=current["version"])[0]==400
    assert call(server,"GET",f"/v1/runs/{result['id']}")[1]["status"]=="waiting_confirmation"


def test_cors_preflight_does_not_remove_authentication(server):
    origin="http://localhost:5173";server.origins.add(origin)
    status,_,headers=call(server,"OPTIONS","/v1/tasks",auth=False,headers={"Origin":origin})
    assert status==204 and headers["Access-Control-Allow-Origin"]==origin
    assert call(server,"GET","/v1/tasks",auth=False,headers={"Origin":origin})[0]==401
    assert call(server,"GET","/v1/tasks",headers={"Origin":origin})[0]==200


def test_sse_cursor_and_results_survive_server_restart(server):
    before=call(server,"GET","/v1/snapshot")[1]["cursor"]
    ready_batch(server,submit(server));drain(server)
    first=read_sse(server,before)
    server.shutdown();server.server_close()
    restarted=APIServer(server.root,port=0,token=TOKEN,validator=lambda u:probe_url(u))
    thread=threading.Thread(target=restarted.serve_forever,kwargs={"poll_interval":.05},daemon=True);thread.start()
    try:
        event=read_sse(restarted,first["id"])
        assert event["id"]>first["id"]
        assert call(restarted,"GET","/v1/runs")[1]["runs"][0]["status"]=="waiting_input"
    finally:restarted.shutdown();restarted.server_close();thread.join(timeout=2)


def test_learning_review_routes_are_independent_versioned_and_idempotent(server):
    batch=ready_batch(server,submit(server,config={'learning_only':True,'limits':{'image_calls':0}}))
    drain(server);ident=batch['runs'][0]['id']
    run=call(server,'GET','/v1/runs/'+ident)[1];review=run['learning_reviews'][0]
    route=f"/v1/runs/{ident}/learning-reviews/{review['id']}"
    assert call(server,'GET',route)[1]['hash']==review['hash']
    assert call(server,'POST',route+'/decision',{'action':'approve','hash':'wrong'},key='wrong-learning-hash',version=run['version'])[0]==409
    assert call(server,'POST',route+'/decision',{'action':'approve','hash':review['hash']},key='missing-learning-version')[0]==428
    body={'action':'approve','hash':review['hash']}
    first=call(server,'POST',route+'/decision',body,key='learning-approval',version=run['version'])
    assert first[0]==202
    assert call(server,'POST',route+'/decision',body,key='learning-approval',version=run['version'])[:2]==first[:2]
    drain(server);done=call(server,'GET','/v1/runs/'+ident)[1]
    assert done['status']=='completed' and done['accepted_learning'][0]['sha256']==review['snapshot']['artifact']['sha256']
    assert done['reviews']==[] and done['usage'].get('image_calls',0)==0


@pytest.mark.parametrize('presentation_version',[1,2])
def test_learning_refresh_api_preserves_flag_and_stops_at_new_review(server,monkeypatch,presentation_version):
    from test_v4_learning import collection
    from visual_style_agent.adapters import ScopedPlatform
    original=ScopedPlatform.collect
    def collect(platform,ident):
        product=original(platform,ident);collection(product);return product
    monkeypatch.setattr(ScopedPlatform,'collect',collect)
    batch=ready_batch(server,submit(server,config={'learning_only':True,'learning_images':True,'presentation_learning_version':presentation_version,'limits':{'image_calls':0}}))
    drain(server);ident=batch['runs'][0]['id'];run=call(server,'GET','/v1/runs/'+ident)[1]
    old=run['learning_reviews'][0];before=run['usage']['model_requests']
    route=f"/v1/runs/{ident}/learning-reviews/{old['id']}/decision"
    body={'action':'changes','hash':old['hash'],'feedback':'Correct SKU scope using refreshed image evidence','refresh_observations':True}
    first=call(server,'POST',route,body,key='refresh-observations',version=run['version'])
    assert first[0]==202
    assert call(server,'POST',route,body,key='refresh-observations',version=run['version'])[:2]==first[:2]
    drain(server);after=call(server,'GET','/v1/runs/'+ident)[1]
    assert after['reason']=='learning_review' and after['learning_reviews'][-1]['snapshot']['artifact']['revision']==2
    assert after['usage']['model_requests']==before+6*(2 if presentation_version==1 else 1)+3
    assert after['usage'].get('image_calls',0)==0
    from visual_style_agent.skills import load_skill
    loaded=load_skill(after['learning_reviews'][-1]['snapshot']['artifact'])
    refreshed=loaded['learning_evidence']['revisions'][-1]['observations']
    assert len(refreshed)==6 and len({o['product_id'] for o in refreshed})==6
    assert all(len(o['presentation'])==4 for o in refreshed)
    assert loaded['presentation']['version']==presentation_version
    assert not after['accepted_learning']


def test_one_link_production_api_exports_zip_and_requires_independent_learning_then_image_approval(server,tmp_path):
    body={'url':'mock://catalog/A/shoes/one','config':{'width':128,'height':128,'max_auto_repairs':0}}
    status,batch,_=call(server,'POST','/v1/productions',body,key='single-link-production')
    assert status==202,batch
    ready=ready_batch(server,batch);ident=ready['runs'][0]['id'];drain(server)
    run=call(server,'GET','/v1/runs/'+ident)[1];learning=run['learning_reviews'][0]
    assert run['reason']=='learning_review' and not run['reviews']
    route=f"/v1/runs/{ident}/learning-reviews/{learning['id']}/decision"
    assert call(server,'POST',route,{'action':'approve','hash':learning['hash']},key='approve-production-learning',version=run['version'])[0]==202
    drain(server);run=call(server,'GET','/v1/runs/'+ident)[1]
    assert run['reason']=='target_input'
    asset=call(server,'POST','/v1/assets',{'data':base64.b64encode(Path(MockPlatform(tmp_path/'own').collect('target')['asset']).read_bytes()).decode()},key='production-target')[1]
    assert call(server,'POST',f'/v1/runs/{ident}/inputs',{'target_asset':asset['id']},key='add-production-target',version=run['version'])[0]==202
    drain(server);run=call(server,'GET','/v1/runs/'+ident)[1];image=run['reviews'][-1]
    assert run['status']=='waiting_confirmation'
    assert not call(server,'GET',f'/v1/runs/{ident}/delivery')[1]['flow_complete']
    assert call(server,'POST',f"/v1/runs/{ident}/reviews/{image['id']}/decision",{'action':'approve','hash':image['hash'],'scope':'generation'},key='production-image-approval',version=run['version'])[0]==202
    drain(server);run=call(server,'GET','/v1/runs/'+ident)[1]
    exported=call(server,'POST',f'/v1/runs/{ident}/delivery',{},key='export-production-result',version=run['version'])
    assert exported[0]==201 and exported[1]['flow_complete'] and exported[1]['is_mock']
    assert call(server,'POST',f'/v1/runs/{ident}/delivery',{},key='export-production-result',version=run['version'])[:2]==exported[:2]
    status,data,headers=call(server,'GET',f"/v1/runs/{ident}/artifacts/{exported[1]['sha256']}")
    assert status==200 and headers['Content-Type']=='application/zip' and data.startswith(b'PK')
