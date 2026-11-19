import json
import socket
from io import BytesIO
from pathlib import Path

import pytest
from PIL import Image

from visual_style_agent import relay_images
from visual_style_agent.adapters import ImageOperationContext, MockPlatform
from visual_style_agent.domain import NeedsInput
from visual_style_agent.links import Ingress, LinkWorker
from visual_style_agent.relay_images import RelayClient, RelayImages, RelayHTTPError, operation_view
from visual_style_agent.scheduler import Scheduler
from visual_style_agent.service import Service
from visual_style_agent.storage import file_hash
from visual_style_agent.worker import Worker
from test_closure import provider_file
from test_tmall_collection import make_capture


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    monkeypatch.setattr(socket,"getaddrinfo",lambda *a,**k:pytest.fail("Async tests must never access real DNS"))


def png(size=(128,128),format="PNG"):
    buffer=BytesIO();Image.new("RGB",size,"#936a49").save(buffer,format=format);return buffer.getvalue()


class FakeRelay:
    def __init__(self):self.calls=[];self.status="in_progress";self.fault=None;self.output=png()
    def ensure_live(self):pass
    def send(self,method,path,data=None,content_type=None):
        self.calls.append((method,path,data))
        if path=="/media/uploads":
            count=data.count(b'Content-Disposition: form-data; name="files";')
            return {"data":[{"url":f"https://media.example/input-{i}.png"} for i in range(count)]}
        if method=="POST":
            if self.fault=="submit_lost":raise TimeoutError("fixture response lost after remote submission")
            return {"id":"img_fixture","model":"doubao-seedream-5-0-pro","status":"queued"}
        if isinstance(self.fault,int):raise RelayHTTPError(self.fault)
        result={"id":"img_fixture","model":"doubao-seedream-5-0-pro","status":self.status,"progress":100 if self.status in {"completed","failed"} else 30,
            "data":[{"url":"https://media.example/result.png"}] if self.status=="completed" else None,
            "usage":{"cost":"0.040000","billing_unit":"credit"} if self.status=="completed" else None}
        if self.fault=="wrong_id":result["id"]="img_other"
        if self.fault=="wrong_model":result["model"]="other"
        if self.fault=="missing_result":result["data"]=None
        return result
    def download(self,url):self.calls.append(("DOWNLOAD",url,None));return self.output
    def submissions(self):return sum(method=="POST" and path=="/images/generations" for method,path,_ in self.calls)


class Context:
    def __init__(self,payload,directory):self.operation={"stage":"image-stage","status":"running","payload":payload,"directory":str(directory)}
    def check_cancel(self):pass
    def record_state(self,state):self.operation["external_state"]=json.loads(json.dumps(state))
    def record_external_id(self,ident):self.operation["external_id"]=ident


def submitted(tmp_path,client=None):
    path=tmp_path/"input.png";path.write_bytes(png())
    payload={"plan":{"prompt":"Offline fixture","width":128,"height":128,"count":1},
        "target_asset":{"path":str(path),"sha256":file_hash(path)},"reference_images":[]}
    client=client or FakeRelay();adapter=RelayImages({"allow_remote_assets":True},client)
    context=Context(payload,tmp_path/"outputs")
    with pytest.raises(NeedsInput,match="accepted"):adapter.generate(payload,tmp_path/"outputs",context=context)
    return adapter,context.operation,client


def test_submit_yields_without_polling_and_saves_task_and_upload_mapping(tmp_path):
    adapter,operation,client=submitted(tmp_path)
    assert operation["external_id"]=="img_fixture" and operation["external_state"]["pollable"]
    assert [call[0] for call in client.calls]==["POST","POST"]
    assert client.calls[1][2]["size"]=="128x128" and client.calls[1][2]["n"]==1
    assert "uploads" not in operation_view(operation)["external_state"]


def test_unexpected_creation_receipt_is_saved_before_id_validation(tmp_path):
    class Unexpected(FakeRelay):
        def send(self,method,path,data=None,content_type=None):
            if path=='/images/generations':return {'data':{'task_id':'other-fixture','url':'https://media.example/result.png'}}
            return super().send(method,path,data,content_type)
    path=tmp_path/'input.png';path.write_bytes(png());payload={'plan':{'prompt':'Offline','width':1024,'height':1024,'count':1},
        'target_asset':{'path':str(path),'sha256':file_hash(path)},'reference_images':[]}
    context=Context(payload,tmp_path/'outputs')
    from visual_style_agent.domain import AgentError
    with pytest.raises(AgentError,match='task ID'):RelayImages({'allow_remote_assets':True},Unexpected()).generate(payload,tmp_path/'outputs',context=context)
    assert context.operation['external_state']['submission_response']['data']['task_id']=='other-fixture'
    assert 'submission_response' not in operation_view(context.operation)['external_state']


@pytest.mark.parametrize("state",["queued","in_progress","storing"])
def test_pending_query_only_queries_and_keeps_progress(tmp_path,state):
    adapter,operation,client=submitted(tmp_path);client.status=state
    outcome=adapter.query(operation,tmp_path/"outputs")
    assert outcome["status"]=="running" and outcome["external_state"]["state"]==state
    assert client.submissions()==1 and client.calls[-1][0]=="GET"


def test_completed_query_downloads_and_checks_exact_png(tmp_path):
    adapter,operation,client=submitted(tmp_path);client.status="completed"
    result=adapter.query(operation,tmp_path/"outputs")
    assert result["status"]=="succeeded" and client.submissions()==1
    output=result["result"]["outputs"][0]
    assert file_hash(Path(output["path"]))==output["sha256"] and not output["is_mock"]
    assert result["external_state"]["usage"]=={"cost":"0.040000","billing_unit":"credit"}


@pytest.mark.parametrize("fault",["wrong_id","wrong_model","missing_result","dimensions","format","corrupt"])
def test_invalid_query_or_output_requires_reconciliation_without_resubmission(tmp_path,fault):
    adapter,operation,client=submitted(tmp_path);client.status="completed";client.fault=fault
    if fault=="dimensions":client.output=png((129,128))
    elif fault=="format":client.output=png(format="JPEG")
    elif fault=="corrupt":client.output=b"not-image"
    result=adapter.query(operation,tmp_path/"outputs")
    assert result["status"]=="running" and not result["external_state"]["pollable"] and client.submissions()==1


@pytest.mark.parametrize("status,automatic",[(401,False),(403,False),(404,False),(429,True),(503,True)])
def test_query_auth_and_transient_errors_do_not_create_new_tasks(tmp_path,status,automatic):
    adapter,operation,client=submitted(tmp_path);client.fault=status
    outcome=adapter.query(operation,tmp_path/"outputs")
    assert outcome["external_state"]["pollable"] is automatic and client.submissions()==1
    if automatic:assert outcome["external_state"]["poll_after_seconds"]>2


def test_query_timeout_stops_automatic_work_but_keeps_task_id(tmp_path):
    adapter,operation,client=submitted(tmp_path)
    operation["external_state"]["started_at"]-=301
    outcome=adapter.query(operation,tmp_path/"outputs")
    assert outcome["external_state"]["wait_reason"]=="image_timeout" and not outcome["external_state"]["pollable"]
    assert all(call[0]!="GET" for call in client.calls)
    operation["external_state"]=outcome["external_state"];client.status="completed"
    assert adapter.query(operation,tmp_path/"outputs")["status"]=="succeeded"
    assert client.submissions()==1


def test_failed_upstream_does_not_authorize_a_paid_retry(tmp_path):
    adapter,operation,client=submitted(tmp_path);client.status="failed"
    outcome=adapter.query(operation,tmp_path/"outputs")
    assert outcome["status"]=="failed" and not outcome["external_state"]["pollable"] and client.submissions()==1


def test_default_client_never_connects_without_live_gate(monkeypatch):
    monkeypatch.delenv("VSA_RELAY_LIVE_ENABLED",raising=False)
    with pytest.raises(NeedsInput,match="disabled"):RelayClient().send("POST","/images/generations",{})


def fixture_provider(tmp_path):
    path=provider_file(tmp_path,'''
const p=payload,last=context.messages.at(-1),tool=task==='generate'&&last?.role!=='toolResult';let result;
switch(task){
case 'observe':result={product_id:p.product.id,facts:['Offline capture observation'],asset_ids:[p.product.id],is_mock:false};break;
case 'initialize':result={rules:['product','lighting','layout','detail','outfit'].map((dimension,i)=>({id:'r'+i,layer:i===0?'category':i>2?'task_recipe':'brand_visual',dimension,instruction:'Fixture rule',evidence:[p.observation.product_id],exceptions:[]})),support_products:[p.observation.product_id],validation_status:'unvalidated',is_mock:false};break;
case 'choose':result={product_id:p.candidates[0].id,reason:'Fixture choice',is_mock:false};break;
case 'compare':result={product_id:p.observation.product_id,supported:p.style.rules.map(r=>r.id),conflicts:[],is_mock:false};break;
case 'revise':result=structuredClone(p.style);result.support_products.push(p.comparison.product_id);result.rules.forEach(r=>r.evidence.push(p.comparison.product_id));break;
case 'synthesize':result=p.style;break;
case 'author':result={name:'offline-fixture',instructions:'Offline evidence contract',recipes:[{id:'hero',rule_ids:p.style.rules.map(r=>r.id)}],is_mock:false};break;
case 'analyze_target':result={facts:['Offline target'],preserve:['logo'],is_mock:false};break;
case 'plan':result={prompt:'Offline plan',rule_ids:p.loaded.style.rules.map(r=>r.id),width:p.width,height:p.height,count:p.count,is_mock:false};break;
case 'generate':result=last?.details||{};break;
case 'evaluate':result={passed:true,issues:[],is_mock:false,checks:p.quality_contract?p.outputs.flatMap((o,index)=>p.quality_contract.aspects.map(aspect=>({aspect,status:'match',output_index:index,target_observation:'Offline target evidence',output_observation:'Offline output evidence',target_asset_ids:p.quality_contract.views.filter(v=>v.role==='target'&&v.view==='full').map(v=>v.asset_id),output_asset_ids:p.quality_contract.views.filter(v=>v.role==='output'&&v.output_index===index&&v.view==='full').map(v=>v.asset_id),repair:''}))):[]};break;
}
''')
    source=path.read_text().replace("content:[{type:'text',text:JSON.stringify(result)}]","content:tool?[{type:'toolCall',id:'image',name:'image_generate',arguments:{}}]:[{type:'text',text:JSON.stringify(result)}]")
    path.write_text(source.replace("stopReason:'stop'","stopReason:tool?'toolUse':'stop'").replace("reason:'stop',message:m","reason:m.stopReason,message:m"))
    return path


def managed(tmp_path,monkeypatch):
    manifest,pages=make_capture(tmp_path/"capture")
    client=FakeRelay();monkeypatch.setattr(relay_images,"RelayClient",lambda:client)
    config={"execution":"custom","model_id":"qwen3.5-omni-plus","provider_module":str(fixture_provider(tmp_path)),
        "collection_design_version":None,  # Exercise legacy image polling, not album analysis.
        "platform_adapter":"visual_style_agent.tmall:TmallPlatform","platform_options":{"capture_manifest":str(manifest)},
        "image_adapter":"visual_style_agent.relay_images:RelayImages","allow_remote_assets":True,"width":128,"height":128}
    queue=Scheduler(tmp_path/"data");target=MockPlatform(tmp_path/"unseen").collect("target")["asset"]
    items=[p["url"] for p in pages]+[{"kind":"image","role":"target","value":target,"brand":{"namespace":"tmall","name":"Alpha"},"category":"shoes"}]
    batch=Ingress(queue.store).submit({"items":items,"config":config})
    link=LinkWorker(queue.store.root)
    try:link.drain()
    finally:link.close()
    ident=queue.batch(batch)["runs"][0]["id"]
    return queue,client,ident


def due(queue,ident):
    with queue.store.transaction():queue.store.db.execute("UPDATE runs SET next_run_at=0 WHERE id=?",(ident,))


def test_real_queue_yields_to_other_brand_queries_after_restart_and_never_resubmits(tmp_path,monkeypatch):
    queue,client,ident=managed(tmp_path,monkeypatch);worker=Worker(queue.store.root)
    try:
        first=worker.once();assert first["id"]==ident and first["status"]=="queued" and first["reason"]=="image_pending"
        before=first["usage"].copy();assert before["image_calls"]==1 and queue.store.db.execute("SELECT COUNT(*) FROM leases").fetchone()[0]==0
        other=Ingress(queue.store).submit({"items":["mock://catalog/B/shoes/one"],"mode":"concept_design","brief":"Offline B"})
        link=LinkWorker(queue.store.root)
        try:link.drain(mock_only=True)
        finally:link.close()
        assert worker.once()["status"]=="waiting_confirmation"
        due(queue,ident);waiting=worker.once()
        assert waiting["reason"]=="image_pending" and waiting["usage"]==before and waiting["retries"]==0
        assert client.submissions()==1
        worker.close();worker=Worker(queue.store.root);client.status="completed";due(queue,ident)
        result=worker.once()
        assert result["status"]=="waiting_confirmation" and result["usage"]["image_calls"]==1 and client.submissions()==1
        assert len(queue.store.rounds(ident))==5
        service=Service(queue.store.root)
        try:
            view=service.run(ident)
            assert view["external_operations"][0]["external_state"]["progress"]==100
            assert "uploads" not in json.dumps(view["external_operations"])
        finally:service.close()
    finally:worker.close();queue.close()


def test_response_lost_without_id_stays_manual_and_does_not_block_other_work(tmp_path,monkeypatch):
    queue,client,ident=managed(tmp_path,monkeypatch);client.fault="submit_lost";worker=Worker(queue.store.root)
    try:
        result=worker.once()
        assert result["reason"]=="uncertain_external" and result["status"]=="waiting_input"
        assert worker.once() is None and client.submissions()==1
        operation=queue.store.records(ident,"image_operations")[0]
        assert not operation.get("external_id")
    finally:worker.close();queue.close()


def test_recovery_with_known_task_only_queries_and_cancelled_work_stays_cancelled(tmp_path,monkeypatch):
    queue,client,ident=managed(tmp_path,monkeypatch);worker=Worker(queue.store.root)
    try:
        worker.once()
        with queue.store.transaction():queue.store.db.execute("UPDATE runs SET status='running',owner='dead',lease_until=0 WHERE id=?",(ident,))
        queue.recover();assert queue.run(ident)["command"]["kind"]=="poll_image"
        assert client.submissions()==1
        queue.cancel(ident);client.status="completed"
        assert worker.once() is None and queue.run(ident)["status"]=="cancelled" and client.submissions()==1
        queue.enqueue(ident,"reconcile",{"stage":"generation-1-attempt-0-image"})
        result=worker.once()
        assert result["status"]=="cancelled" and client.submissions()==1
    finally:worker.close();queue.close()


def test_crash_immediately_after_id_commit_recovers_with_query_only(tmp_path,monkeypatch):
    queue,client,ident=managed(tmp_path,monkeypatch);worker=Worker(queue.store.root)
    original=ImageOperationContext.record_external_id
    class Crash(BaseException):pass
    def crash(context,external_id):
        original(context,external_id)
        raise Crash()
    monkeypatch.setattr(ImageOperationContext,"record_external_id",crash)
    try:
        with pytest.raises(Crash):worker.once()
        operation=queue.store.records(ident,"image_operations")[0]
        assert operation["external_id"]=="img_fixture" and operation["external_state"]["state"]=="submitting"
        with queue.store.transaction():queue.store.db.execute("UPDATE runs SET lease_until=0 WHERE id=?",(ident,))
        queue.recover();assert queue.run(ident)["command"]["kind"]=="poll_image"
        monkeypatch.setattr(ImageOperationContext,"record_external_id",original)
        due(queue,ident);client.status="completed"
        assert worker.once()["status"]=="waiting_confirmation" and client.submissions()==1
    finally:worker.close();queue.close()


def test_recovery_preserves_explicit_reconciliation_command_and_note(tmp_path,monkeypatch):
    queue,client,ident=managed(tmp_path,monkeypatch);worker=Worker(queue.store.root)
    try:
        worker.once();client.fault=401;due(queue,ident)
        assert worker.once()["reason"]=="image_auth"
        queued=queue.enqueue(ident,"reconcile",{"stage":"generation-1-attempt-0-image","note":"Explicit account repair query"})
        assert queue.claim("dead")["id"]==ident
        with queue.store.transaction():queue.store.db.execute("UPDATE runs SET lease_until=0 WHERE id=?",(ident,))
        queue.recover()
        assert queue.run(ident)["command"]==queued["command"]
        client.fault=None;client.status="completed"
        assert worker.once()["status"]=="waiting_confirmation" and client.submissions()==1
    finally:worker.close();queue.close()
