import json
from copy import deepcopy
from pathlib import Path

import pytest

from visual_style_agent.adapters import Tools
from visual_style_agent.domain import AgentConfig,AgentError,Limits,ModelProfile,NeedsInput
from visual_style_agent.engine import Agent
from visual_style_agent.learning_compilation import compilation_context
from visual_style_agent.model_budget import ModelLedger
from visual_style_agent.pi_runtime import PiRuntime
from test_v4_learning import policy

PROJECT=Path(__file__).resolve().parents[1]


def style():
    return {'rules':[{'id':'R','layer':'category','dimension':'product','instruction':'Preserve the actual target, not source identity','evidence':['p'],'exceptions':[]}],
        'support_products':['p'],'missing_dimensions':['lighting','layout','detail','outfit'],'missing_layers':['brand_visual','task_recipe'],'validation_status':'unvalidated','is_mock':False}


def test_projection_retains_all_observed_facts_citations_geometry_and_scope():
    frame={'asset_id':'p:1','garments':[{'x':.1,'y':.1,'width':.5,'height':.8}],'models':[],
        'labels':[{'text':'Source claim to replace','shape':'rectangle','box':{'x':0,'y':0,'width':.1,'height':.1}}],
        'uncertain':['font unknown'],'classification':{'scene':'snow','reason':'Repeated prose'}}
    original={'style':style(),'observations':[{'product_id':'p','facts':['Actual visible fact'],'image_evidence':[{'fact_index':0,'asset_ids':['p:1']}],'asset_ids':['p:1'],'presentation':[frame]}],'feedback':'Do not transfer source claims'}
    before=deepcopy(original);projected=compilation_context(None,None,'synthesize',original)
    assert original==before and projected['style']['support_products']==['p']
    obs=projected['observations'][0]
    assert obs['facts']==original['observations'][0]['facts'] and obs['image_evidence']==original['observations'][0]['image_evidence']
    assert obs['presentation'][0]['garments']==frame['garments'] and obs['presentation'][0]['labels'][0]['shape']=='rectangle'
    assert 'text' not in obs['presentation'][0]['labels'][0] and 'instruction' not in projected['style']['rules'][0]


@pytest.mark.parametrize('answer',['snapshot','snapshot-default','retry','exhausted'])
def test_real_node_compiler_snapshots_and_bounded_json_retry_keep_all_receipts(tmp_path,monkeypatch,answer):
    monkeypatch.setenv('VSA_RELAY_LIVE_ENABLED','1');monkeypatch.setenv('VSA_RELAY_API_KEY','OFFLINE_FIXTURE')
    provider=tmp_path/'transport.mjs';report=tmp_path/'body.jsonl'
    code='import {createStream as relay} from '+json.dumps((PROJECT/'services/pi-runner/providers/relay-chat.mjs').as_uri())+';import {appendFileSync} from "node:fs";'+r'''
let n=0;export function createStream(args){return relay(args,async(_u,options)=>{
 const b=JSON.parse(options.body);appendFileSync(REPORT,JSON.stringify({tools:b.tools||[],reasoning:b.reasoning_effort,payload:b.messages.at(-1)})+'\n');n++;
 const content=MODE==='exhausted'||MODE==='retry'&&n===1?'':JSON.stringify(RESULT);
 const parts=[{id:'OFFLINE-'+n,choices:[{index:0,message:{role:'assistant',content},finish_reason:'stop'}]},
 {choices:[],usage:{prompt_tokens:30,completion_tokens:10,total_tokens:40}}];
 return new Response(parts.map(p=>'data: '+JSON.stringify(p)+'\n\n').join('')+'data: [DONE]\n\n',{headers:{'content-type':'text/event-stream'}});
 });}
'''.replace('REPORT',json.dumps(str(report))).replace('MODE',json.dumps(answer)).replace('RESULT',json.dumps(style()))
    provider.write_text(code)
    profile=ModelProfile(model_id='glm-5.3',provider_module=str(provider),model_location='local',provider_options={'max_tokens':16000,'reasoning_effort':'high'})
    budget=policy(per_request_input_tokens=300000,prices={'glm-5.3':{'input_per_million':'1','output_per_million':'2'}})
    config=AgentConfig(execution='custom',learning_only=True,learning_images=True,learning_compilation_version=1 if answer=='snapshot-default' else None,image_adapter='disabled',limits=Limits(image_calls=0),text_model=profile,vision_model=profile,model_budget=budget)
    a=Agent(tmp_path/'data',PROJECT);j=a.create(config)
    if answer!='snapshot-default':a.store.put(j,'model_execution_recovery','current',{'version':1,'revision':3,'timeout_seconds':540,'compact_learning':True})
    runtime=PiRuntime(a.store,j,config,PROJECT,Tools(a.store,j,config));payload={'style':style(),'observations':[{'product_id':'p','facts':['Visible fact'],'presentation':[]}],'feedback':'Reuse target safely'}
    try:
        if answer=='exhausted':
            with pytest.raises(NeedsInput,match='stage_empty_response'):runtime.run('compile','synthesize',payload)
        else:assert runtime.run('compile','synthesize',payload)==style()
        bodies=[json.loads(s) for s in report.read_text().splitlines()]
        assert len(bodies)==(1 if answer.startswith('snapshot') else 2) and all(not b['tools'] and b['reasoning']=='low' for b in bodies)
        ledger=ModelLedger(a.store).snapshot(j);assert all(r['status']=='settled' for r in ledger['calls'])
        assert all(r['reservation'].get('context_bound') for r in ledger['calls'])
        assert ledger['total_tokens']['used']==40*len(bodies)
        saved=a.store.records(j,'provider_responses');assert saved[-1]['diagnostics']['snapshot_content_chars']>=0
        if answer!='exhausted':
            count=a.store.counters(j);assert runtime.run('compile','synthesize',payload)==style() and a.store.counters(j)==count
    finally:runtime.close();a.close()


def test_author_cannot_invent_a_source_template(tmp_path):
    a=Agent(tmp_path/'data',PROJECT);j=a.create(AgentConfig())
    runtime=PiRuntime(a.store,j,AgentConfig(),PROJECT,None)
    recipe={'id':'recipe','name':'Template','substyle':'snow','image_role':'hero','rule_ids':['R'],'source_asset_id':'invented:1','applicability':'Provided target','exclusions':['source facts'],'fixed_relationships':['layout'],'variables':['target'],'prompt':'Use target'}
    payload={'style':style(),'templates':[{'asset_id':'p:1'}],'compilation_contract':{'version':1}}
    try:
        with pytest.raises(AgentError,match='real template'):runtime.validate_result('author',{'name':'style','instructions':'Use reference','recipes':[recipe],'is_mock':False},payload)
        recipe['source_asset_id']='p:1';assert runtime.validate_result('author',{'name':'style','instructions':'Use reference','recipes':[recipe],'is_mock':False},payload)['recipes'][0]['source_asset_id']=='p:1'
    finally:a.close()


def test_compact_recovery_retains_history_bills_caps_and_rejects_unresolved_usage(tmp_path):
    from visual_style_agent.model_recovery import configure_compact_learning
    from test_v4_learning import usage
    a=Agent(tmp_path/'data',PROJECT);budget=policy();config=AgentConfig(learning_only=True,learning_images=True,limits=Limits(image_calls=0),model_budget=budget)
    j=a.create(config);ledger=ModelLedger(a.store)
    try:
        frozen=a.store.job(j)['config'];old={'version':1,'revision':2,'timeout_seconds':540,'note':'Original bounded recovery'}
        a.store.put(j,'model_execution_recovery','current',old)
        ledger.reserve(j,'paid','compiler','mock-style-v1',1000,100,budget,Limits(),context_mode=True);ledger.settle(j,'paid',usage())
        raw={'stage':'compiler','model':'mock-style-v1','text':'','stop_reason':'stop'};a.store.put(j,'provider_responses','paid',raw)
        before=ledger.snapshot(j);policy3=configure_compact_learning(a.store,j,'paid','User requested the automatic chain')
        assert configure_compact_learning(a.store,j,'paid','User requested the automatic chain')==policy3
        assert a.store.get(j,'model_execution_recovery','2')==old and a.store.job(j)['config']==frozen
        assert ledger.snapshot(j)==before and a.store.get(j,'model_response_rejections','paid')['bill_retained']
        a.store.put(j,'provider_responses','paid',raw|{'text':'{}'})
        with pytest.raises(AgentError,match='complete response'):configure_compact_learning(a.store,j,'paid','User requested the automatic chain')
        a.store.put(j,'provider_responses','paid',raw)
        ledger.reserve(j,'unknown','compiler','mock-style-v1',1000,100,budget,Limits(),context_mode=True)
        with pytest.raises(NeedsInput):ledger.settle(j,'unknown',{})
        with pytest.raises(AgentError,match='Unresolved usage'):configure_compact_learning(a.store,j,'paid','User requested the automatic chain')
    finally:a.close()


def test_new_paired_visual_learning_freezes_compiler_version_without_upgrading_old_configs(tmp_path):
    module=tmp_path/'offline.mjs';module.write_text('export function createStream(){throw Error("Not called")}')
    p=ModelProfile(model_id='mock-style-v1',provider_module=str(module),model_location='local')
    config=AgentConfig(execution='custom',learning_only=True,learning_images=True,text_model=p,vision_model=p,image_adapter='disabled',limits=Limits(image_calls=0),model_budget=policy())
    a=Agent(tmp_path/'data',PROJECT)
    try:
        j=a.create(config);frozen=a.store.job(j)['config']
        assert frozen['learning_compilation_version']==1 and config.learning_compilation_version is None
        legacy={k:v for k,v in frozen.items() if k!='learning_compilation_version'}
        assert AgentConfig.model_validate(legacy).learning_compilation_version is None
    finally:a.close()
