import copy
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
from PIL import Image

from visual_style_agent.adapters import MockImageBackend, MockPlatform, Tools
from visual_style_agent.domain import AgentConfig, AgentError, NeedsInput
from visual_style_agent.engine import Agent
from visual_style_agent.pi_runtime import PiRuntime
from visual_style_agent.skills import load_skill, validate_style
from visual_style_agent.storage import Store, canonical, file_hash, single_task_lock
from visual_style_agent.validation import validate_comparison, validate_observation


PROJECT=Path(__file__).resolve().parents[1]


@pytest.fixture
def agent(tmp_path):
    a=Agent(tmp_path/"data",PROJECT)
    yield a
    a.close()


def run_demo(agent, **config):
    job=agent.create(AgentConfig(**config),demo_target=True)
    return job,agent.run(job)


def provider_file(tmp_path, body):
    compat=(PROJECT/"services/pi-runner/node_modules/@earendil-works/pi-ai/dist/compat.js").as_uri()
    path=tmp_path/"provider.mjs"
    path.write_text("import { EventStream } from "+json.dumps(compat)+";\n"+'''
export async function createStream({task,payload}) {
 return async function(model,context) {
  '''+body+'''
  const m={role:'assistant',content:[{type:'text',text:JSON.stringify(result)}],
   api:'openai-responses',provider:'fixture',model:'fixture',
   usage:{input:0,output:0,cacheRead:0,cacheWrite:0,totalTokens:0,cost:{input:0,output:0,cacheRead:0,cacheWrite:0,total:0}},
   stopReason:'stop',timestamp:Date.now()};
  const s=new EventStream(e=>e.type==='done'||e.type==='error',e=>e.message);
  queueMicrotask(()=>{s.push({type:'start',partial:m});s.push({type:'done',reason:'stop',message:m});s.end();});
  return s;
 };
}
''')
    return path


def test_real_pi_rejects_model_claim_without_image_tool(agent,tmp_path):
    provider=provider_file(tmp_path,"const result={outputs:[{path:'/nonexistent/output.png',sha256:'invented',is_mock:false}],is_mock:false};")
    config=AgentConfig(execution="custom",provider_module=str(provider),image_adapter="builtins:dict")
    job=agent.create(config)
    tools=Tools(agent.store,job,config)
    pi=PiRuntime(agent.store,job,config,PROJECT,tools)
    try:
        with pytest.raises(AgentError,match="successful image tool receipt"):
            pi.run("forged-image","generate",{"loaded_hash":"invented"})
        assert agent.store.records(job,"image_operations")==[]
        assert agent.store.db.execute("SELECT status FROM stages WHERE job=?",(job,)).fetchone()[0]!="succeeded"
    finally:pi.close()


def test_real_pi_receives_actual_target_pixels(agent,tmp_path):
    provider=provider_file(tmp_path,'''
const images=context.messages.filter(m=>m.role==='user').flatMap(m=>m.content).filter(c=>c.type==='image');
if(images.length!==1||!images[0].data||images[0].mimeType!=='image/jpeg')throw new Error('Missing image pixels');
const result={facts:['Received target pixels'],preserve:['logo'],is_mock:false};
''')
    config=AgentConfig(execution="custom",provider_module=str(provider),image_adapter="builtins:dict")
    target=MockPlatform(tmp_path/"target").collect("target")
    job=agent.create(config)
    pi=PiRuntime(agent.store,job,config,PROJECT,Tools(agent.store,job,config))
    try:
        result=pi.run("target","analyze_target",{"target_asset":{"path":target["asset"],"sha256":target["sha256"]},
                                                   "mode":"product_art","brief":"keep logo"})
        assert result["facts"]==["Received target pixels"]
    finally:pi.close()


@pytest.mark.parametrize("fault",["count","dimensions","format","provenance","hash","duplicate","escape"])
def test_invalid_backend_output_never_reaches_review(agent,monkeypatch,fault):
    original=MockImageBackend.generate
    def invalid(self,payload,directory):
        result=original(self,payload,directory)
        output=result["outputs"][0]
        if fault=="count":result["outputs"].pop()
        elif fault=="dimensions":
            Image.new("RGB",(128,128)).save(output["path"])
            output["sha256"]=file_hash(Path(output["path"]))
        elif fault=="format":
            Image.new("RGB",(640,640)).save(output["path"],format="JPEG")
            output["sha256"]=file_hash(Path(output["path"]))
        elif fault=="provenance":output["is_mock"]=False
        elif fault=="hash":output["sha256"]="invented"
        elif fault=="duplicate":result["outputs"][1]=dict(output)
        else:
            outside=directory.parent/"escaped.png"
            outside.write_bytes(Path(output["path"]).read_bytes())
            output["path"]=str(outside)
        return result
    monkeypatch.setattr(MockImageBackend,"generate",invalid)
    job=agent.create(AgentConfig(output_count=2),demo_target=True)
    with pytest.raises(AgentError):agent.run(job)
    assert agent.summary(job)["status"]=="failed"
    assert agent.store.records(job,"reviews")==[]


def test_cached_generation_cannot_replace_tool_outputs(agent):
    job,result=run_demo(agent)
    run=result["review"]["bundle"]["run"]
    stage=run["id"]+"-image"
    receipt=agent.store.get(job,"image_operations",stage)
    config=AgentConfig.model_validate(agent.store.job(job)["config"])
    tools=Tools(agent.store,job,config)
    pi=PiRuntime(agent.store,job,config,PROJECT,tools)
    forged=copy.deepcopy(receipt["result"])
    forged["outputs"][0]["path"]=agent.store.job(job)["request"]["target"]
    with agent.store.db:
        agent.store.db.execute("UPDATE stages SET result=? WHERE job=? AND key=?",(canonical(forged),job,stage))
    with pytest.raises(AgentError,match="differs from the image tool receipt"):
        pi.run(stage,"generate",receipt["payload"])


def test_successful_tool_receipt_rechecks_files(agent):
    job,result=run_demo(agent)
    stage=result["review"]["bundle"]["run"]["id"]+"-image"
    receipt=agent.store.get(job,"image_operations",stage)
    Path(receipt["result"]["outputs"][0]["path"]).unlink()
    tools=Tools(agent.store,job,AgentConfig())
    with pytest.raises(AgentError,match="Invalid image output"):
        tools.generate(stage,receipt["payload"])


def test_target_rules_and_failure_reach_repair_plan(agent,monkeypatch):
    original=PiRuntime.run
    plans=[];evaluations=[]
    def intercept(self,key,task,payload):
        if task=="plan":plans.append(copy.deepcopy(payload))
        if task=="evaluate":
            evaluations.append(copy.deepcopy(payload))
            if len(evaluations)==1:
                return {"is_mock":True,"passed":True,"issues":["Logo missing"],"findings":[
                    {"category":"image_slot","severity":"hard_failure","message":"Logo missing",
                     "repair":"Restore original logo","rule_id":"r1","output_index":0}]}
        return original(self,key,task,payload)
    monkeypatch.setattr(PiRuntime,"run",intercept)
    job,result=run_demo(agent)
    assert result["status"]=="waiting_confirmation" and len(plans)==2
    assert plans[0]["target_asset"] and plans[0]["target_analysis"]["preserve"]
    assert plans[1]["repair_context"]["findings"][0]["repair"]=="Restore original logo"
    assert plans[1]["repair_context"]["outputs"]
    assert evaluations[0]["loaded"]["style"]["rules"] and evaluations[0]["brief"]
    assert evaluations[0]["mode"]=="product_art"
    assert agent.store.records(job,"generation_runs")[0]["evaluation"]["passed"] is False


def test_repair_limit_waits_and_explicit_feedback_resumes(agent,monkeypatch):
    original=PiRuntime.run
    def failing(self,key,task,payload):
        if task=="evaluate":return {"is_mock":True,"passed":False,"issues":["Logo missing"]}
        return original(self,key,task,payload)
    monkeypatch.setattr(PiRuntime,"run",failing)
    job,result=run_demo(agent,max_auto_repairs=1)
    assert result["reason"]=="needs_revision" and result["usage"]["image_calls"]==2
    assert result["review"] is None
    assert agent.run(job)["usage"]==result["usage"]
    monkeypatch.setattr(PiRuntime,"run",original)
    fixed=agent.provide_input(job,feedback="Restore logo")
    assert fixed["status"]=="waiting_confirmation"
    assert fixed["review"]["bundle"]["run"]["id"].startswith("generation-2-")


def test_evidence_refresh_keeps_committed_rounds_and_uses_new_plan(agent,monkeypatch):
    original=MockPlatform.discover
    monkeypatch.setattr(MockPlatform,"discover",lambda self,seed:original(self,seed)[:4])
    job,result=run_demo(agent)
    assert result["rounds"]==2 and result["reason"]=="needs_evidence"
    before=agent.store.rounds(job)
    usage=result["usage"]
    assert agent.run(job)["usage"]==usage
    monkeypatch.setattr(MockPlatform,"discover",original)
    resumed=agent.refresh_references(job)
    assert resumed["status"]=="waiting_confirmation" and resumed["rounds"]==5
    assert agent.store.rounds(job)[:2]==before
    assert resumed["usage"]["model_requests"]==56
    assert agent.store.records(job,"round_plan_history")


def test_supplied_reference_replaces_exhausted_candidate_without_rebilling(agent):
    job,result=run_demo(agent,platform_options={"unavailable":[f"ref{i:02}" for i in range(5,9)]})
    assert result["reason"]=="needs_evidence" and result["rounds"]==4
    resumed=agent.refresh_references(job,[{"id":"extra","brand":"MOCK","category":"footwear","series":"mock-series"}])
    assert resumed["status"]=="waiting_confirmation"
    assert agent.store.rounds(job)[-1]["product_id"]=="extra"
    assert len(agent.store.rounds(job))==5


def test_bad_observation_and_comparison_are_rejected():
    product={"id":"ref01"}
    with pytest.raises(AgentError,match="unknown product or asset"):
        validate_observation({"product_id":"ref01","facts":["fact"],"asset_ids":["invented"],"is_mock":True},product)
    for supported,conflicts in [(["invented"],[]),(["r1"],["r1"]),([],[])]:
        with pytest.raises(AgentError,match="exactly once"):
            validate_comparison({"product_id":"ref01","supported":supported,"conflicts":conflicts,"is_mock":True},
                                product,{"rules":[{"id":"r1"}]})


def test_style_cannot_ignore_studied_products_or_coverage(agent):
    job,result=run_demo(agent)
    loaded=load_skill(result["review"]["bundle"]["artifact"])
    style=copy.deepcopy(loaded["style"])
    style["support_products"]=["seed"]
    with pytest.raises(AgentError,match="all studied products"):
        validate_style(style,loaded["reference_index"])
    style=copy.deepcopy(loaded["style"])
    style["rules"]=style["rules"][:1]
    with pytest.raises(AgentError,match="coverage"):
        validate_style(style,loaded["reference_index"])
    assert loaded["learning_evidence"]["seed"]["observation"]["asset_ids"]==["seed"]


def test_reuse_fixed_skill_skips_learning_and_supports_skill_revision(agent):
    job,result=run_demo(agent)
    artifact=result["review"]["bundle"]["artifact"]
    agent.cancel(job)
    reused=agent.create(AgentConfig(),skill_archive=artifact["archive"],skill_hash=artifact["sha256"],demo_target=True)
    generated=agent.run(reused)
    assert generated["status"]=="waiting_confirmation" and generated["rounds"]==0
    assert generated["usage"]=={"model_requests":8,"tool_calls":4,"image_calls":1}
    assert generated["review"]["bundle"]["effective_reference_count"]==5
    assert generated["review"]["bundle"]["learning_source"]=="archive"
    tasks={r[0] for r in agent.store.db.execute("SELECT task FROM stages WHERE job=?",(reused,))}
    assert tasks=={"analyze_target","plan","generate","evaluate"}
    review=generated["review"]
    changed=agent.decide(reused,review["id"],{"action":"changes","hash":review["hash"],"feedback":"Update layout recipe","change_scope":"skill"})
    assert changed["status"]=="waiting_confirmation"
    assert changed["review"]["bundle"]["artifact"]["sha256"]!=artifact["sha256"]
    assert agent.store.rounds(reused)==[]


def test_reuse_rejects_wrong_hash_and_learning_target(agent):
    job,result=run_demo(agent)
    artifact=result["review"]["bundle"]["artifact"]
    agent.cancel(job)
    with pytest.raises(AgentError,match="hash mismatch"):
        agent.create(AgentConfig(),skill_archive=artifact["archive"],skill_hash="wrong")
    target=agent.root/"jobs"/job/"assets/seed.png"
    reused=agent.create(AgentConfig(),skill_archive=artifact["archive"],skill_hash=artifact["sha256"],target=str(target))
    result=agent.run(reused)
    assert result["reason"]=="target_is_learning_sample" and result["usage"].get("image_calls",0)==0


def test_cancel_request_does_not_need_execution_lock(agent):
    job=agent.create(AgentConfig())
    agent.store.status(job,"running")
    with single_task_lock(agent.root):
        assert agent.cancel(job)["status"]=="cancelling"
    assert agent.run(job)["status"]=="cancelled"
    assert agent.summary(job)["usage"]=={}


def test_running_pi_stops_after_cross_process_cancel(agent,tmp_path):
    provider=tmp_path/"hanging.mjs"
    provider.write_text("export async function createStream(){return async()=>new Promise(()=>{});}")
    config=AgentConfig(execution="custom",provider_module=str(provider),image_adapter="builtins:dict")
    job=agent.create(config)
    agent.store.status(job,"running")
    script='''
from pathlib import Path
from visual_style_agent.domain import AgentConfig, Cancelled
from visual_style_agent.storage import Store
from visual_style_agent.adapters import Tools
from visual_style_agent.pi_runtime import PiRuntime
import sys
s=Store(Path(sys.argv[1])); c=AgentConfig.model_validate(s.job(sys.argv[2])["config"])
p=PiRuntime(s,sys.argv[2],c,Path(sys.argv[3]),Tools(s,sys.argv[2],c))
try:p.run("waiting-model","choose",{"candidates":[]})
except Cancelled:sys.exit(42)
finally:p.close();s.close()
'''
    process=subprocess.Popen([sys.executable,"-c",script,str(agent.root),job,str(PROJECT)],
        env=os.environ | {"PYTHONPATH":str(PROJECT/"src")},stdout=subprocess.PIPE,stderr=subprocess.PIPE)
    try:
        deadline=time.monotonic()+5
        while agent.store.counters(job).get("model_requests",0)==0:
            assert process.poll() is None
            assert time.monotonic()<deadline
            time.sleep(.02)
        agent.cancel(job)
        out,err=process.communicate(timeout=5)
        assert process.returncode==42,(out,err)
        assert agent.store.counters(job)["model_requests"]==1
    finally:
        if process.poll() is None:process.kill();process.communicate()


def image_operation(agent):
    config=AgentConfig()
    job=agent.create(config)
    tools=Tools(agent.store,job,config)
    agent.store.put(job,"load_receipts","test",{"sha256":"fixed"})
    payload={"plan":{"count":1,"width":640,"height":640},"loaded_hash":"fixed","reference_images":[],"target":None}
    return job,tools,payload


def test_uncertain_request_can_be_queried_without_second_submission(agent):
    job,tools,payload=image_operation(agent)
    class Backend:
        submissions=0
        def generate(self,payload,directory,*,context):
            self.submissions+=1
            context.record_external_id("vendor-operation-1")
            raise TimeoutError("response lost")
        def query(self,operation,directory):
            assert operation["external_id"]=="vendor-operation-1"
            return {"status":"succeeded","result":MockImageBackend().generate(payload,directory)}
    backend=Backend();tools.images=backend
    with pytest.raises(NeedsInput,match="no durable result"):
        tools.generate("image",payload)
    tools.config=AgentConfig(execution="custom",provider_module="/fixture",image_adapter="fixture:factory")
    with pytest.raises(NeedsInput,match="reconcile"):
        tools.generate("image",payload)
    tools.config=AgentConfig()
    operation=tools.reconcile("image")
    assert operation["status"]=="succeeded"
    tools.generate("image",payload)
    assert backend.submissions==1 and agent.store.counters(job)["image_calls"]==1


def test_manual_reconciliation_binds_operation_and_validates_output(agent):
    job,tools,payload=image_operation(agent)
    class Backend:
        def generate(self,payload,directory):raise TimeoutError("lost")
    tools.images=Backend()
    with pytest.raises(NeedsInput):tools.generate("image",payload)
    operation=agent.store.get(job,"image_operations","image")
    outputs=MockImageBackend().generate(payload,Path(operation["directory"]))
    with pytest.raises(AgentError,match="current operation ID"):
        tools.reconcile("image",{"operation_id":"stale","result":outputs},"Checked provider")
    assert tools.reconcile("image",{"operation_id":operation["operation_id"],"result":outputs},"Checked provider")["status"]=="succeeded"


def test_only_confirmed_failure_allows_new_paid_attempt(agent):
    job,tools,payload=image_operation(agent)
    class Backend:
        calls=0
        def generate(self,payload,directory):
            self.calls+=1
            if self.calls==1:raise TimeoutError("lost")
            return MockImageBackend().generate(payload,directory)
        def query(self,operation,directory):return {"status":"failed"}
    backend=Backend();tools.images=backend
    with pytest.raises(NeedsInput):tools.generate("image",payload)
    first=agent.store.get(job,"image_operations","image")
    # A real request's guard must remain closed until an explicit confirmed-failure retry.
    tools.config=AgentConfig(execution="custom",provider_module="/fixture",image_adapter="fixture:factory")
    with pytest.raises(NeedsInput):tools.generate("image",payload)
    tools.reconcile("image",retry_failed=True)
    tools.config=AgentConfig()
    tools.generate("image",payload)
    second=agent.store.get(job,"image_operations","image")
    assert first["operation_id"]!=second["operation_id"] and backend.calls==2
    assert agent.store.counters(job)["image_calls"]==2
    assert agent.store.records(job,"image_operation_history")


def test_custom_workflow_reconciles_and_resumes_without_resubmission(agent,tmp_path,monkeypatch):
    """Offline custom adapters exercise real pi protocol, not real model quality."""
    provider=provider_file(tmp_path,'''
const p=payload, last=context.messages.at(-1), tool=task==='generate'&&last?.role!=='toolResult';
let result;
switch(task){
case 'observe':result={product_id:p.product.id,facts:['Fixture observation'],asset_ids:[p.product.id],is_mock:false};break;
case 'initialize':result={rules:['product','lighting','layout','detail','outfit'].map((dimension,i)=>({id:'r'+i,
 layer:i===0?'category':i>2?'task_recipe':'brand_visual',dimension,instruction:'Fixture instruction',evidence:[p.observation.product_id],exceptions:[]})),
 support_products:[p.observation.product_id],validation_status:'unvalidated',is_mock:false};break;
case 'choose':result={product_id:p.candidates[0].id,reason:'Fixture choice',is_mock:false};break;
case 'compare':result={product_id:p.observation.product_id,supported:p.style.rules.map(r=>r.id),conflicts:[],is_mock:false};break;
case 'revise':if(p.observation?.facts[0]!=='Fixture observation')throw Error('Missing new product observation');
 result=structuredClone(p.style);result.support_products.push(p.comparison.product_id);
 result.rules.forEach(r=>r.evidence.push(p.comparison.product_id));break;
case 'synthesize':result=p.style;break;
case 'author':result={name:'fixture',instructions:'Offline contract fixture',recipes:[{id:'hero',rule_ids:p.style.rules.map(r=>r.id)}],is_mock:false};break;
case 'analyze_target':result={facts:['Fixture target'],preserve:['logo'],is_mock:false};break;
case 'plan':result={prompt:'Fixture plan',rule_ids:p.loaded.style.rules.map(r=>r.id),width:p.width,height:p.height,count:p.count,is_mock:false};break;
case 'generate':result=last?.details||{};break;
case 'evaluate':result={passed:true,issues:[],is_mock:false,checks:p.quality_contract?p.outputs.flatMap((o,index)=>p.quality_contract.aspects.map(aspect=>({aspect,status:'match',output_index:index,target_observation:'Offline target evidence',output_observation:'Offline output evidence',target_asset_ids:p.quality_contract.views.filter(v=>v.role==='target'&&v.view==='full').map(v=>v.asset_id),output_asset_ids:p.quality_contract.views.filter(v=>v.role==='output'&&v.output_index===index&&v.view==='full').map(v=>v.asset_id),repair:''}))):[]};break;
}
''')
    source=provider.read_text().replace("content:[{type:'text',text:JSON.stringify(result)}]",
        "content:tool?[{type:'toolCall',id:'image',name:'image_generate',arguments:{}}]:[{type:'text',text:JSON.stringify(result)}]")
    source=source.replace("stopReason:'stop'","stopReason:tool?'toolUse':'stop'").replace("reason:'stop',message:m","reason:m.stopReason,message:m")
    provider.write_text(source)
    module=tmp_path/"offline_adapters.py"
    module.write_text('''
from pathlib import Path
from visual_style_agent.adapters import MockPlatform, MockImageBackend
class Platform:
 def __init__(self,options):self.mock=MockPlatform(Path(options['asset_directory']))
 def discover(self,seed):return [p | {'brand':'FIXTURE'} for p in self.mock.discover(seed)]
 def collect(self,identity):return self.mock.collect(identity) | {'brand':'FIXTURE','is_mock':False}
class Images:
 calls=0
 def generate(self,payload,directory,*,context):
  self.calls+=1;context.record_external_id('vendor-id')
  self.result=MockImageBackend().generate(payload,directory)
  self.result['is_mock']=False
  for output in self.result['outputs']:output['is_mock']=False
  raise TimeoutError('Remote response lost')
 def query(self,operation,directory):
  assert operation['external_id']=='vendor-id'
  return {'status':'succeeded','result':self.result}
images=Images()
def ImageFactory(options):return images
''')
    monkeypatch.syspath_prepend(str(tmp_path))
    config=AgentConfig(execution="custom",provider_module=str(provider),platform_adapter="offline_adapters:Platform",
                       image_adapter="offline_adapters:ImageFactory",collection_design_version=None)
    target=MockPlatform(tmp_path/"unseen").collect("target")["asset"]
    job=agent.create(config,target=target)
    waiting=agent.run(job)
    assert waiting["reason"]=="uncertain_external"
    assert agent.run(job)["reason"]=="uncertain_external"
    stage="generation-1-attempt-0-image"
    resumed=agent.reconcile_image(job,stage)
    assert resumed["status"]=="waiting_confirmation"
    assert resumed["usage"]["image_calls"]==1
    import offline_adapters
    assert offline_adapters.images.calls==1
    assert resumed["review"]["bundle"]["run"]["execution_validated"] is True


def test_cli_execute_loads_fixed_package_in_new_context(agent):
    job,result=run_demo(agent)
    artifact=result["review"]["bundle"]["artifact"]
    target=agent.store.job(job)["request"]["target"]
    agent.cancel(job)
    completed=subprocess.run([sys.executable,"-m","visual_style_agent","--data-dir",str(agent.root),
        "execute","--job-id","reused-cli","--skill",artifact["archive"],"--hash",artifact["sha256"],"--target",target],
        env=os.environ | {"PYTHONPATH":str(PROJECT/"src")},capture_output=True,text=True,timeout=10)
    assert completed.returncode==0,completed.stderr
    state=json.loads(completed.stdout)
    assert state["status"]=="waiting_confirmation" and state["rounds"]==0
    assert state["usage"]["model_requests"]==8


def test_refresh_can_retry_recovered_unavailable_references(agent,monkeypatch):
    from visual_style_agent.domain import ProductUnavailable
    original=MockPlatform.collect
    def unavailable(self,product_id):
        if product_id.startswith("ref"):raise ProductUnavailable("temporary offline fixture")
        return original(self,product_id)
    monkeypatch.setattr(MockPlatform,"collect",unavailable)
    job,result=run_demo(agent)
    assert result["reason"]=="needs_evidence" and result["rounds"]==0
    monkeypatch.setattr(MockPlatform,"collect",original)
    assert agent.refresh_references(job,retry_unavailable=True)["status"]=="waiting_confirmation"


def test_legacy_inflight_task_is_not_replayed_with_new_stage_inputs(agent):
    job=agent.create(AgentConfig())
    request=agent.store.job(job)["request"]
    request.pop("workflow_version")
    with agent.store.db:agent.store.db.execute("UPDATE jobs SET request=? WHERE id=?",(canonical(request),job))
    state=agent.run(job)
    assert state["reason"]=="workflow_upgrade_required" and state["usage"]=={}


def test_repair_input_can_replace_target_and_brief(agent,monkeypatch):
    original=PiRuntime.run
    def failing(self,key,task,payload):
        if task=="evaluate":return {"is_mock":True,"passed":False,"issues":["Replace input"]}
        return original(self,key,task,payload)
    monkeypatch.setattr(PiRuntime,"run",failing)
    job,result=run_demo(agent,max_auto_repairs=0)
    assert result["reason"]=="needs_revision" and result["waiting"]["outputs"]
    replacement=MockPlatform(agent.root/"replacement").collect("new-input")
    monkeypatch.setattr(PiRuntime,"run",original)
    fixed=agent.provide_input(job,target=replacement["asset"],brief="Use the replacement product",feedback="Replace input")
    run=fixed["review"]["bundle"]["run"]
    assert run["task_inputs"]["target_hash"]==replacement["sha256"]
    assert run["task_inputs"]["brief"]=="Use the replacement product"


def test_cancelled_task_can_reconcile_without_resuming(agent):
    from visual_style_agent.domain import Cancelled
    job,tools,payload=image_operation(agent)
    agent.store.status(job,"running")
    class Backend:
        def generate(self,payload,directory,*,context):
            context.record_external_id("already-submitted")
            agent.store.request_cancel(job)
            context.check_cancel()
    tools.images=Backend()
    with pytest.raises(Cancelled):tools.generate("image",payload)
    agent.store.status(job,"cancelled","user_cancelled")
    operation=agent.store.get(job,"image_operations","image")
    result=MockImageBackend().generate(payload,Path(operation["directory"]))
    state=agent.reconcile_image(job,"image",{"operation_id":operation["operation_id"],"result":result},"Checked submitted operation")
    assert state["status"]=="cancelled" and state["usage"]["image_calls"]==1
    assert state["waiting"] is None
    assert agent.store.get(job,"image_operations","image")["status"]=="succeeded"


def test_repacked_archive_cannot_forge_round_evidence(agent,tmp_path):
    import hashlib
    import zipfile
    job,result=run_demo(agent)
    artifact=result["review"]["bundle"]["artifact"]
    with zipfile.ZipFile(artifact["archive"]) as archive:
        files={name:archive.read(name) for name in archive.namelist()}
    rounds=json.loads(files["evidence/rounds.json"])
    rounds[0]["comparison"]["supported"].append("invented-rule")
    files["evidence/rounds.json"]=canonical(rounds).encode()
    manifest=json.loads(files["manifest.json"])
    manifest["files"]["evidence/rounds.json"]=hashlib.sha256(files["evidence/rounds.json"]).hexdigest()
    files["manifest.json"]=canonical(manifest).encode()
    path=tmp_path/"forged.skill"
    with zipfile.ZipFile(path,"w") as archive:
        for name,data in files.items():archive.writestr(name,data)
    with pytest.raises(AgentError,match="classify each current rule"):
        load_skill({"archive":str(path),"sha256":file_hash(path)})


def test_repeated_reference_asset_is_replaced(agent,monkeypatch):
    original=MockPlatform.collect
    def duplicate(self,product_id):
        value=original(self,product_id)
        if product_id=="ref01":
            seed=original(self,"seed")
            value.update(asset=seed["asset"],sha256=seed["sha256"])
        return value
    monkeypatch.setattr(MockPlatform,"collect",duplicate)
    job,state=run_demo(agent)
    assert state["status"]=="waiting_confirmation"
    assert "ref01" not in {r["product_id"] for r in agent.store.rounds(job)}
    assert len(load_skill(state["review"]["bundle"]["artifact"])["reference_index"])==6


def test_legacy_review_can_still_be_accepted(agent):
    job,state=run_demo(agent)
    request=agent.store.job(job)["request"]
    request.pop("workflow_version")
    with agent.store.db:agent.store.db.execute("UPDATE jobs SET request=? WHERE id=?",(canonical(request),job))
    review=state["review"]
    accepted=agent.decide(job,review["id"],{"action":"approve","hash":review["hash"]})
    assert accepted["status"]=="completed" and accepted["waiting"] is None


def test_real_detail_page_cannot_pass_placeholder_as_completed(agent,tmp_path):
    provider=provider_file(tmp_path,"const result={};")
    config=AgentConfig(execution="custom",provider_module=str(provider),image_adapter="builtins:dict")
    with pytest.raises(AgentError,match="module templates"):
        agent.create(config,mode="detail_page")
