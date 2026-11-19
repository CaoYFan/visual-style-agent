import json,subprocess
from pathlib import Path
import pytest
from pydantic import ValidationError
from visual_style_agent.domain import AgentConfig,AgentError,Limits,ModelProfile
from visual_style_agent.engine import Agent
from visual_style_agent.adapters import Tools,MockImageBackend,MockPlatform
from visual_style_agent.pi_runtime import PiRuntime
from visual_style_agent.progress import workflow_definition
PROJECT=Path(__file__).resolve().parents[1]


def test_yingchu_node_offline_protocol():
 r=subprocess.run(['node','--test','services/pi-runner/yingchu-chat.test.mjs'],cwd=PROJECT,capture_output=True,text=True,timeout=30)
 assert r.returncode==0,r.stdout+r.stderr


@pytest.mark.parametrize('change',[{'learning_only':True},{'limits':{'image_calls':0}},{'text_model':{'model_id':'glm-5.3','provider_module':'unused'}}])
def test_inconsistent_learning_or_role_config_is_rejected(change):
 with pytest.raises(ValidationError):AgentConfig.model_validate(change)


def test_learning_only_never_constructs_or_invokes_image_backend_and_cannot_resume_into_generation(tmp_path,monkeypatch):
 def forbidden(*a,**k):pytest.fail('Learning-only constructed or invoked image backend')
 monkeypatch.setattr(MockImageBackend,'__init__',forbidden)
 a=Agent(tmp_path/'data',PROJECT)
 try:
  job=a.create(AgentConfig(learning_only=True,limits=Limits(image_calls=0)),demo_target=True)
  result=a.run(job);assert result['reason']=='learning_review' and result['status']=='waiting_input'
  assert result['rounds']==5 and not result['external_operations'] and result['usage'].get('image_calls',0)==0
  usage=result['usage'];assert a.run(job)['usage']==usage
  assert a.run(job,resume={'target':'ignored'})['reason']=='learning_review'
  tools=Tools(a.store,job,AgentConfig(learning_only=True,limits=Limits(image_calls=0)))
  with pytest.raises(AgentError,match='disabled'):tools._generate('forbidden',{})
 finally:a.close()


def test_role_routing_profiles_and_learning_api_workflow_are_separate(tmp_path):
 p=ModelProfile(model_id='glm-5.3',provider_module='text-module');v=ModelProfile(model_id='qwen3.5-omni-plus',provider_module='vision-module')
 config=AgentConfig(execution='custom',image_adapter='disabled',learning_only=True,limits=Limits(image_calls=0),text_model=p,vision_model=v)
 runtime=PiRuntime(None,'unused',config,PROJECT,None)
 for task in ['initialize','choose','compare','revise','synthesize','author']:assert runtime.profile(task)==p
 for task in ['observe','analyze_target','plan','evaluate']:assert runtime.profile(task)==v
 nodes=workflow_definition(config.model_dump())['nodes'];assert nodes[-1]['id']=='learning_review' and not any('generate' in n['id'] for n in nodes)


def test_real_pi_routes_text_and_vision_to_distinct_offline_transports_and_cache_ids(tmp_path,monkeypatch):
 from test_relay import wrapper
 from visual_style_agent.storage import file_hash
 monkeypatch.setenv('VSA_RELAY_LIVE_ENABLED','1');monkeypatch.setenv('VSA_RELAY_API_KEY','offline-dummy')
 vision=wrapper(tmp_path)
 vision.write_text(vision.read_text().replace("{facts:['Offline image protocol checked'],preserve:['logo'],is_mock:false}","{product_id:args.payload.product.id,asset_ids:[args.payload.product.id],facts:['Offline image protocol checked'],is_mock:false}"))
 text=tmp_path/'text.mjs';provider=PROJECT/'services/pi-runner/providers/yingchu-chat.mjs'
 text.write_text('import {createStream as adapter} from '+json.dumps(provider.as_uri())+';\n'+'''
 export async function createStream(args) {
  return adapter(args,async(url,opts)=>{
   const body=JSON.parse(opts.body);
   if(body.model!=='glm-5.3'||body.messages.some(m=>Array.isArray(m.content)))throw Error('Text route received images');
   const content=JSON.stringify({product_id:'reference',reason:'Fixture text choice',is_mock:false});
   return new Response('data: '+JSON.stringify({model:body.model,choices:[{index:0,delta:{role:'assistant',content},finish_reason:'stop'}]})+'\\n\\ndata: [DONE]\\n\\n',{headers:{'content-type':'text/event-stream'}});
  });
 }
 ''')
 profile=lambda path,model,opts:ModelProfile(provider_module=str(path),model_id=model,provider_options=opts,model_location='local')
 config=AgentConfig(execution='custom',learning_only=True,image_adapter='disabled',limits=Limits(image_calls=0),allow_remote_assets=True,
  text_model=profile(text,'glm-5.3',{'tenant_id':42,'reasoning_effort':'high'}),vision_model=profile(vision,'qwen3.5-omni-plus',{'max_tokens':321}))
 a=Agent(tmp_path/'data',PROJECT)
 try:
  job=a.create(config);tools=Tools(a.store,job,config);runtime=PiRuntime(a.store,job,config,PROJECT,tools)
  try:
   payload={'candidates':[{'id':'reference'}]};assert runtime.run('choice','choose',payload)['product_id']=='reference'
   usage=a.store.counters(job).copy();runtime.run('choice','choose',payload);assert a.store.counters(job)==usage
   config.text_model.provider_options['reasoning_effort']='low'
   with pytest.raises(AgentError,match='different inputs'):runtime.run('choice','choose',payload)
   assert a.store.counters(job)==usage
   runtime.run('choice-low','choose',payload)
   assert a.store.counters(job)['model_requests']==usage['model_requests']+1
   product=MockPlatform(tmp_path/'images').collect('target');asset={'path':product['asset'],'sha256':file_hash(Path(product['asset']))}
   assert runtime.run('observation','observe',{'product':product})['facts']==['Offline image protocol checked']
   # Learning-only rejects target/production nodes before starting a model request.
   with pytest.raises(AgentError,match='Learning-only'):runtime.run('target','analyze_target',{'target_asset':asset})
   saved=a.store.job(job)['config'];assert saved['text_model']['model_id']=='glm-5.3'
  finally:runtime.close()
 finally:a.close()


def test_learning_wait_does_not_block_other_brands_or_keep_resource_leases(tmp_path):
 from visual_style_agent.scheduler import Scheduler
 from visual_style_agent.worker import Worker
 from test_queue import submit
 q=Scheduler(tmp_path/'data');worker=Worker(q.store.root)
 try:
  batch=submit(q,['mock://catalog/A/shoes/one','mock://catalog/B/shoes/two'],config={'learning_only':True,'limits':{'image_calls':0}})
  a=worker.once();b=worker.once()
  assert a['id']!=b['id'] and a['reason']==b['reason']=='learning_review'
  assert q.store.db.execute('SELECT COUNT(*) FROM leases').fetchone()[0]==0
 finally:worker.close();q.close()


def test_frozen_real_collection_adapter_never_revisits_platform_and_detects_changed_inputs(tmp_path,monkeypatch):
 from test_tmall_discovery import install_discovery
 from visual_style_agent.frozen_platform import FrozenPlatform
 platform,_,_,_=install_discovery(tmp_path/'collection',monkeypatch);result=platform.collect_reference_set()
 config={'reference_manifest':str(Path(platform.options['asset_directory'])/'reference-set.json')};frozen=FrozenPlatform(config)
 seed=frozen.collect('seed');refs=frozen.discover(seed);assert len(refs)==5
 assert frozen.collect(refs[0]['id'])['sha256']==result['products'][1]['sha256']
 Path(result['products'][1]['asset']).write_bytes(b'changed')
 with pytest.raises(AgentError,match='changed'):frozen.collect(refs[0]['id'])
 Path(config['reference_manifest']).write_text('{}')
 with pytest.raises(AgentError,match='manifest changed'):frozen.collect('seed')


def test_offline_example_keeps_live_and_image_execution_disabled():
 config=AgentConfig.model_validate_json((PROJECT/'config/glm-learning-offline.example.json').read_text())
 assert config.learning_only and config.limits.image_calls==0 and not config.allow_remote_assets
