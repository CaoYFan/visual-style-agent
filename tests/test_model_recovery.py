from copy import deepcopy
import json
from pathlib import Path
import subprocess

import pytest

from visual_style_agent.adapters import Tools
from visual_style_agent.domain import AgentConfig,AgentError,Limits,ModelProfile,NeedsInput,TASK_SCHEMAS
from visual_style_agent.engine import Agent
from visual_style_agent.model_budget import ModelLedger
from visual_style_agent.model_recovery import configure_recovery
from visual_style_agent.pi_runtime import PiRuntime
from visual_style_agent.storage import digest,canonical
from test_v4_learning import policy,usage

PROJECT=Path(__file__).resolve().parents[1]


def prompt(payload):
    module=(PROJECT/'services/pi-runner/stage-contract.mjs').as_uri()
    script='import {stagePrompt} from '+json.dumps(module)+';let s="";for await(const c of process.stdin)s+=c;const d=JSON.parse(s);process.stdout.write(JSON.stringify(stagePrompt("compare",d.schema,d.payload)));'
    result=subprocess.run(['node','--input-type=module','-e',script],input=canonical({'schema':TASK_SCHEMAS['compare'].model_json_schema(),'payload':payload}),capture_output=True,text=True,check=True)
    return json.loads(result.stdout)


@pytest.fixture
def legacy(tmp_path):
    module=tmp_path/'unused.mjs';module.write_text('export function createStream() {throw Error("Offline fixture only")}')
    profile=ModelProfile(model_id='mock-style-v1',provider_module=str(module),model_location='local',provider_options={'max_tokens':100,'stream':False})
    budget=policy(per_request_input_tokens=900000)
    config=AgentConfig(execution='custom',learning_only=True,image_adapter='disabled',limits=Limits(image_calls=0),text_model=profile,vision_model=profile,model_budget=budget)
    agent=Agent(tmp_path/'data',PROJECT);job=agent.create(config);ledger=ModelLedger(agent.store)
    payload={'style':{'rules':[]},'observation':{'product_id':'last-product','facts':['Offline proof fixture']}}
    identity={'task':'compare','payload':payload,'model':profile.model_id,'provider':profile.provider_module,'execution':'custom','workflow_version':4,'model_role':'text','provider_options':profile.provider_options}
    agent.store.stage_started(job,'compare',digest(identity),'compare')
    ledger.reserve(job,'legacy:1','compare','mock-style-v1',30000,100,budget,config.limits)
    with pytest.raises(NeedsInput):ledger.settle(job,'legacy:1',{})
    agent.store.status(job,'waiting_input','model_budget_unknown')
    body={'model':'mock-style-v1','max_tokens':100,'stream':False,'messages':[
        {'role':'system','content':prompt(payload)},
        {'role':'user','content':[{'type':'text','text':json.dumps({'payload':payload,'image_resources':[]},ensure_ascii=False,separators=(',',':'))}]}]}
    try:yield agent,job,ledger,budget,body
    finally:agent.close()


def test_review_keeps_unknown_bill_original_reservation_and_persistent_conservative_hold(legacy):
    a,j,ledger,budget,body=legacy;before=ledger.snapshot(j);original=before['calls'][0]['reservation'];counts=a.store.counters(j).copy()
    reviewed=ledger.review_unknown_context(j,'legacy:1',body,'User requested bounded recovery without clearing unknown usage')
    assert reviewed['reserved']['input_tokens']>=65536 and reviewed['reserved']['input_tokens']<900000
    assert ledger.review_unknown_context(j,'legacy:1',body,reviewed['note'])==reviewed
    now=ledger.snapshot(j)
    assert now['calls'][0]['reservation']==original and now['calls'][0]['status']=='unknown' and now['calls'][0]['receipt'] is None
    assert now['accounts'][0]['used']==before['accounts'][0]['used'] and a.store.counters(j)==counts
    assert now['total_tokens']['reserved']==sum(reviewed['reserved'][k] for k in ('input_tokens','output_tokens'))
    with pytest.raises(NeedsInput,match='Reconcile'):ledger.reserve(j,'next','next','mock-style-v1',1000,100,budget,Limits(),context_mode=True)
    ledger.allow_unknown(j,'legacy:1','User explicitly requested continuation with the bounded unknown reservation retained')
    configure_recovery(a.store,j,'Resume the same task, same token and monetary ceilings')
    ledger.reserve(j,'next','next','mock-style-v1',1000,100,budget,Limits(),context_mode=True)
    assert ledger.snapshot(j)['calls'][-1]['reservation']['reserved']['input_tokens']==5096
    # A later genuine bill subtracts the effective hold once, not the original
    # broad cap, and never makes another request's reservations negative.
    ledger.settle(j,'legacy:1',usage(),manual=True)
    assert ledger.total_tokens(j)['reserved']==5196
    assert all(r['reserved']>=0 for r in ledger.snapshot(j)['accounts'])
    ledger.settle(j,'next',usage(),manual=True)
    assert ledger.total_tokens(j)['reserved']==0 and ledger.total_tokens(j)['used']==80


@pytest.mark.parametrize('change',['payload','system','image','model','output','history','stream'])
def test_reconstructed_bound_rejects_changed_inputs_provider_and_hidden_history(legacy,change):
    _,j,ledger,_,body=legacy;body=deepcopy(body);before=ledger.snapshot(j)
    if change=='payload':body['messages'][1]['content'][0]['text']='{"payload":{},"image_resources":[]}'
    if change=='system':body['messages'][0]['content']='Different instructions'
    if change=='image':body['messages'][1]['content'].append({'type':'image_url','image_url':{'url':'not-sent'}})
    if change=='model':body['model']='another'
    if change=='output':body['max_tokens']=1000
    if change=='history':body['messages'].append({'role':'assistant','content':'hidden'})
    if change=='stream':body['stream']=True
    with pytest.raises(AgentError):ledger.review_unknown_context(j,'legacy:1',body,'Explicit test review')
    assert ledger.snapshot(j)==before


def test_review_does_not_waive_overrun_if_a_later_actual_receipt_exceeds_the_bound(legacy):
    a,j,ledger,_,body=legacy
    reviewed=ledger.review_unknown_context(j,'legacy:1',body,'Retain an audited conservative estimate')
    tokens=reviewed['reserved']['input_tokens']+1
    with pytest.raises(NeedsInput) as e:ledger.settle(j,'legacy:1',usage(tokens,total_tokens=tokens+10),manual=True)
    assert e.value.reason=='model_budget_exceeded'
    row=ledger.snapshot(j)['calls'][0]
    assert row['status']=='overrun' and row['receipt']['prompt_tokens']==tokens
    assert ledger.total_tokens(j)['reserved']==0


@pytest.mark.parametrize('tamper',[False,True])
def test_legacy_wire_integer_normalization_preserves_the_original_checkpoint_hash(legacy,tamper):
    a,j,ledger,_,body=legacy
    wire=json.loads(body['messages'][1]['content'][0]['text']);original=deepcopy(wire['payload'])
    original['observation']['measurement']=1.0;wire['payload']['observation']['measurement']=False if tamper else 1
    config=a.store.job(j)['config'];p=config['text_model'];identity={'task':'compare','payload':original,'model':p['model_id'],'provider':p['provider_module'],'execution':'custom','workflow_version':4,'model_role':'text','provider_options':p['provider_options']}
    a.store.db.execute('UPDATE stages SET key=?,input_hash=? WHERE key=?',('round-2-compare',digest(identity),'compare'))
    a.store.db.execute('UPDATE model_calls SET stage=? WHERE id=?',('round-2-compare','legacy:1'))
    a.store.db.execute('INSERT INTO rounds VALUES(?,?,?,?)',(j,1,'prior',json.dumps({'output_style':original['style']})))
    a.store.stage_started(j,'round-2-observe','fixture','observe');a.store.stage_done(j,'round-2-observe',original['observation'])
    body['messages'][1]['content'][0]['text']=json.dumps(wire,separators=(',',':'))
    body['messages'][0]['content']=prompt(wire['payload'])
    before=ledger.snapshot(j)
    if tamper:
        with pytest.raises(AgentError,match='does not match'):ledger.review_unknown_context(j,'legacy:1',body,'Explicit wire reconstruction')
        assert ledger.snapshot(j)==before
    else:
        ledger.review_unknown_context(j,'legacy:1',body,'Explicit wire reconstruction')
        assert a.store.db.execute('SELECT input_hash FROM stages WHERE key=?',('round-2-compare',)).fetchone()[0]==digest(identity)


def test_recovery_cannot_run_without_continuation_or_change_its_frozen_policy(legacy):
    a,j,ledger,_,_=legacy
    with pytest.raises(AgentError,match='explicit continuation'):configure_recovery(a.store,j,'Retry after interruption')
    ledger.allow_unknown(j,'legacy:1','Explicit continuation with original reservation unchanged')
    first=configure_recovery(a.store,j,'Retry after interruption')
    assert configure_recovery(a.store,j,'Retry after interruption')==first
    with pytest.raises(AgentError,match='already frozen'):configure_recovery(a.store,j,'A different unreviewed execution policy')
    a.store.status(j,'running')
    with pytest.raises(AgentError,match='Stop the local'):configure_recovery(a.store,j,'Retry after interruption')


def test_new_context_bound_timeout_keeps_its_hold_and_still_needs_continuation(tmp_path):
    a=Agent(tmp_path/'data',PROJECT);budget=policy(per_request_input_tokens=900000);j=a.create(AgentConfig(model_budget=budget))
    try:
        ledger=ModelLedger(a.store);ledger.reserve(j,'bounded','stage','mock-style-v1',1000,100,budget,Limits(),context_mode=True)
        with pytest.raises(NeedsInput):ledger.settle(j,'bounded',{})
        assert ledger.total_tokens(j)['reserved']==5196 and ledger.total_tokens(j)['remaining']==994804
        with pytest.raises(NeedsInput,match='Reconcile'):ledger.reserve(j,'blocked','stage','mock-style-v1',1000,100,budget,Limits(),context_mode=True)
        ledger.allow_unknown(j,'bounded','Explicit continuation with the original context bound retained')
        ledger.reserve(j,'next','stage','mock-style-v1',1000,100,budget,Limits(),context_mode=True)
        assert ledger.total_tokens(j)['reserved']==10392 and ledger.snapshot(j)['calls'][0]['receipt'] is None
    finally:a.close()


def test_real_node_recovery_preserves_old_cache_config_and_counts_with_offline_transport(tmp_path,monkeypatch):
    monkeypatch.setenv('VSA_RELAY_LIVE_ENABLED','1');monkeypatch.setenv('VSA_RELAY_API_KEY','OFFLINE_FIXTURE')
    provider=tmp_path/'transport.mjs';log=tmp_path/'requests.jsonl'
    provider.write_text('import {createStream as relay} from '+json.dumps((PROJECT/'services/pi-runner/providers/relay-chat.mjs').as_uri())+';\nimport {appendFileSync} from "node:fs";\n'+'''
export function createStream(args){return relay(args,async(_url,opts)=>{
  const body=JSON.parse(opts.body);
  appendFileSync(LOG,JSON.stringify({max_tokens:body.max_tokens,stream:body.stream,timeout:args.provider_options.timeout_ms,reasoning:body.reasoning_effort})+'\\n');
  return new Response(JSON.stringify({id:'OFFLINE_RECEIPT',choices:[{index:0,message:{role:'assistant',content:JSON.stringify({product_id:'ref',reason:'Offline choice',is_mock:false})},finish_reason:'stop'}],usage:{prompt_tokens:30,completion_tokens:10,total_tokens:40}}),{headers:{'content-type':'application/json'}});
});}
'''.replace('LOG',json.dumps(str(log))))
    price={'input_per_million':'1','output_per_million':'2'}
    budget=policy(per_request_input_tokens=300000,prices={'glm-5.3':price})
    profile=ModelProfile(model_id='glm-5.3',provider_module=str(provider),model_location='local',provider_options={'max_tokens':8192,'reasoning_effort':'high'})
    config=AgentConfig(execution='custom',learning_only=True,image_adapter='disabled',limits=Limits(image_calls=0),text_model=profile,vision_model=profile,model_budget=budget)
    a=Agent(tmp_path/'data',PROJECT);j=a.create(config);payload={'candidates':[{'id':'ref'}]}
    try:
        original=a.store.job(j)['config'];runtime=PiRuntime(a.store,j,config,PROJECT,Tools(a.store,j,config))
        try:assert runtime.run('choice','choose',payload)['product_id']=='ref'
        finally:runtime.close()
        count=a.store.counters(j).copy();old_hash=a.store.db.execute('SELECT input_hash FROM stages WHERE key=\'choice\'').fetchone()[0]
        a.store.status(j,'waiting_input','model_error');configure_recovery(a.store,j,'Explicit same-run recovery')
        runtime=PiRuntime(a.store,j,config,PROJECT,Tools(a.store,j,config))
        try:
            assert runtime.run('choice','choose',payload)['product_id']=='ref' and a.store.counters(j)==count
            assert runtime.run('new-choice','choose',payload)['product_id']=='ref'
        finally:runtime.close()
        requests=[json.loads(line) for line in log.read_text().splitlines()]
        assert len(requests)==2 and requests[0]['stream'] is False
        assert requests[1]=={'max_tokens':4096,'stream':True,'timeout':535000,'reasoning':'low'}
        assert a.store.job(j)['config']==original and a.store.db.execute('SELECT input_hash FROM stages WHERE key=\'choice\'').fetchone()[0]==old_hash
        assert a.store.db.execute('SELECT status FROM stages WHERE key=\'new-choice-execution-1\'').fetchone()[0]=='succeeded'
        assert ModelLedger(a.store).total_tokens(j)['used']==80
    finally:a.close()


def test_frozen_text_replacement_keeps_completed_stages_and_unknown_reservation(tmp_path,monkeypatch):
    from test_production_learning import optimization
    from visual_style_agent.frozen_platform import FROZEN_ADAPTER
    from visual_style_agent.model_recovery import configure_text_replacement,confirm_model_switch

    monkeypatch.setenv('VSA_RELAY_LIVE_ENABLED','1');monkeypatch.setenv('VSA_RELAY_API_KEY','OFFLINE_FIXTURE')
    provider=tmp_path/'transport.mjs'
    provider.write_text('import {createStream as relay} from '+json.dumps((PROJECT/'services/pi-runner/providers/relay-chat.mjs').as_uri())+';'+'''
export function createStream(args){return relay(args,async(_url,options)=>{
    const body=JSON.parse(options.body);
    if(body.messages.some(m=>Array.isArray(m.content)&&m.content.some(p=>p.type==='image_url')))throw Error('Text model got an image');
    const message={role:'assistant',content:JSON.stringify({product_id:'ref',reason:body.model,is_mock:false})};
    const usage={prompt_tokens:30,completion_tokens:10,total_tokens:40};
    if(body.model==='glm-5.3')return Response.json({model:body.model,choices:[{index:0,finish_reason:'stop',message}],usage});
    if(body.model!=='qwen3.5-omni-plus'||!body.stream||body.reasoning_effort)throw Error('Wrong fallback profile');
    const row={model:body.model,choices:[{index:0,finish_reason:'stop',delta:message}],usage};
    return new Response('data: '+JSON.stringify(row)+'\\n\\ndata: [DONE]\\n\\n',{headers:{'content-type':'text/event-stream'}});
});}
''')
    seed='https://detail.tmall.com/item.htm?id=100'
    products=[{'id':i,'source_url':url,'brand':'Test','category':'coat','series':'test','asset':str(tmp_path/(i+'.png')),
               'sha256':i,'is_mock':False} for i,url in [('seed',seed),('ref','https://detail.tmall.com/item.htm?id=101')]]
    manifest=tmp_path/'reference-set.json';manifest.write_text(json.dumps({'status':'collected','products':products}))
    text=ModelProfile(model_id='glm-5.3',provider_module=str(provider),model_location='local')
    vision=text.model_copy(update={'model_id':'qwen3.5-omni-plus'})
    rates={'input_per_million':'1','output_per_million':'2'}
    budget=policy(prices={text.model_id:rates,vision.model_id:rates})
    config=AgentConfig(execution='custom',learning_only=True,image_adapter='disabled',limits=Limits(image_calls=0),
        platform_adapter=FROZEN_ADAPTER,platform_options={'reference_manifest':str(manifest)},
        text_model=text,vision_model=vision,model_budget=budget,learning_optimization=optimization())
    agent=Agent(tmp_path/'data',PROJECT);job=agent.create(config,seed=seed)
    runtime=PiRuntime(agent.store,job,config,PROJECT,Tools(agent.store,job,config))
    payload={'candidates':[{'id':'ref'}]};ledger=ModelLedger(agent.store)
    try:
        original=agent.store.job(job)['config']
        assert runtime.run('completed','choose',payload)['reason']==text.model_id
        ledger.reserve(job,'unresolved','incomplete',text.model_id,100,1024,budget,config.limits,context_mode=True)
        with pytest.raises(NeedsInput):ledger.settle(job,'unresolved',{})
        agent.store.stage_started(job,'incomplete','legacy-input','choose')
        agent.store.status(job,'waiting_input','model_budget_unknown')
        proposal=configure_text_replacement(agent.store,job,'Use the already priced Qwen model for unfinished text work')
        ledger.allow_unknown(job,'unresolved','Continue with the old hold retained')
        before=ledger.total_tokens(job)
        assert runtime.run('completed','choose',payload)['reason']==text.model_id
        with pytest.raises(NeedsInput) as pending:
            runtime.run('incomplete','choose',payload)
        assert pending.value.reason=='model_switch'
        assert agent.store.job(job)['reason']=='model_switch'
        assert len(ledger.snapshot(job)['calls'])==2
        with agent.store.transaction():
            confirm_model_switch(agent.store,job,proposal['hash'])
        assert runtime.run('incomplete','choose',payload)['reason']==vision.model_id
        assert runtime.run('incomplete','choose',payload)['reason']==vision.model_id
        assert agent.store.job(job)['config']==original
        assert ledger.total_tokens(job)['reserved']==before['reserved']
        assert [(c['stage'],c['model'],c['status']) for c in ledger.snapshot(job)['calls']]==[
            ('completed',text.model_id,'settled'),('incomplete',text.model_id,'unknown'),
            ('incomplete-text-replacement-v1',vision.model_id,'settled')]
    finally:runtime.close();agent.close()


@pytest.mark.parametrize('tamper',[None,'payload','response'])
def test_paid_output_overrun_recovers_exact_response_without_rebilling(tmp_path,monkeypatch,tamper):
    from visual_style_agent.model_recovery import acknowledge_output_overrun
    monkeypatch.setenv('VSA_RELAY_LIVE_ENABLED','1');monkeypatch.setenv('VSA_RELAY_API_KEY','OFFLINE_FIXTURE')
    provider=tmp_path/'transport.mjs'
    provider.write_text('import {createStream as relay} from '+json.dumps((PROJECT/'services/pi-runner/providers/relay-chat.mjs').as_uri())+';'+'''
export function createStream(args){return relay(args,async()=>new Response(JSON.stringify({id:'PAID',choices:[{index:0,message:{role:'assistant',content:JSON.stringify({product_id:'ref',reason:'Recovered choice',is_mock:false})},finish_reason:'stop'}],usage:{prompt_tokens:30,completion_tokens:200,total_tokens:230}}),{headers:{'content-type':'application/json'}}));}
''')
    profile=ModelProfile(model_id='mock-style-v1',provider_module=str(provider),model_location='local',provider_options={'max_tokens':100})
    budget=policy(per_request_output_tokens=100)
    config=AgentConfig(execution='custom',learning_only=True,image_adapter='disabled',limits=Limits(image_calls=0),text_model=profile,vision_model=profile,model_budget=budget)
    a=Agent(tmp_path/'data',PROJECT);j=a.create(config);payload={'candidates':[{'id':'ref'}]};ledger=ModelLedger(a.store)
    try:
        frozen=a.store.job(j)['config'];configure_recovery(a.store,j,'User requested bounded continuation')
        runtime=PiRuntime(a.store,j,config,PROJECT,Tools(a.store,j,config))
        try:
            with pytest.raises(NeedsInput):runtime.run('choice','choose',payload)
        finally:runtime.close()
        call=ledger.snapshot(j)['calls'][0];assert call['status']=='overrun' and ledger.total_tokens(j)['used']==230
        a.store.status(j,'waiting_input','model_budget_exceeded')
        acknowledge_output_overrun(a.store,j,call['id'],'User requested recovery within the original aggregate caps',output_headroom=1000)
        counts=a.store.counters(j).copy()
        if tamper=='payload':payload={'candidates':[{'id':'other'}]}
        if tamper=='response':
            saved=a.store.get(j,'provider_responses',call['id']);saved['stop_reason']='length';a.store.put(j,'provider_responses',call['id'],saved)
        runtime=PiRuntime(a.store,j,config,PROJECT,Tools(a.store,j,config))
        try:
            if tamper:
                with pytest.raises(AgentError):runtime.run('choice','choose',payload)
            else:
                assert runtime.run('choice','choose',payload)['product_id']=='ref'
                assert runtime.process is None and a.store.get(j,'model_response_recoveries',call['id'])
            assert a.store.counters(j)==counts and len(ledger.snapshot(j)['calls'])==1
            assert ledger.total_tokens(j)['used']==230 and a.store.job(j)['config']==frozen
            if not tamper:
                assert runtime.run('next','choose',payload)['product_id']=='ref'
                rows=ledger.snapshot(j)['calls'];assert rows[1]['reservation']['requested_tokens']['output_tokens']==100
                assert rows[1]['reservation']['reserved']['output_tokens']==1000 and rows[1]['status']=='settled'
        finally:runtime.close()
    finally:a.close()


@pytest.mark.parametrize('truncated',[False,True])
def test_frozen_handoff_reserves_reasoning_headroom_without_raising_the_wire_limit(tmp_path,monkeypatch,truncated):
    from test_production_learning import optimization
    from visual_style_agent.frozen_platform import FROZEN_ADAPTER
    from visual_style_agent.storage import file_hash,write_json

    monkeypatch.setenv('VSA_RELAY_LIVE_ENABLED','1');monkeypatch.setenv('VSA_RELAY_API_KEY','OFFLINE_FIXTURE')
    provider=tmp_path/'transport.mjs'
    provider.write_text('import {createStream as relay} from '+json.dumps((PROJECT/'services/pi-runner/providers/relay-chat.mjs').as_uri())+';'
        +'const truncate='+json.dumps(truncated)+';'+'''
export function createStream(args) {return relay(args,async(_url,options)=>{
    const body=JSON.parse(options.body);
    if (truncate && body.max_tokens===4096) return Response.json({model:body.model,
      choices:[{index:0,finish_reason:'length',message:{role:'assistant',content:' '}}],
      usage:{prompt_tokens:100,completion_tokens:4096,total_tokens:4196}});
    if(body.max_tokens!==(truncate?20000:4096))throw Error('Provider output cap changed unexpectedly');
    const result={is_mock:false,validation_status:'unvalidated',support_products:['seed'],
      missing_dimensions:['product','lighting','detail','outfit'],missing_layers:['category','task_recipe'],
      rules:[{id:'layout',layer:'brand_visual',dimension:'layout',instruction:'Keep the observed spacing',
        evidence:['seed'],type:'visual_style',scope:'product_specific'}]};
    if(body.stream!==truncate)throw Error('Only the retry should stream');
    const message={role:'assistant',content:JSON.stringify(result)};
    const usage={prompt_tokens:100,completion_tokens:8619,total_tokens:8719};
    if(truncate) {
      if(body.stream_options?.include_usage!==true)throw Error('The stream must include the usage receipt');
      const row={model:body.model,choices:[{index:0,finish_reason:'stop',delta:message}],usage};
      return new Response('data: '+JSON.stringify(row)+'\\n\\ndata: [DONE]\\n\\n',{headers:{'content-type':'text/event-stream'}});
    }
    return Response.json({model:body.model,choices:[{index:0,finish_reason:'stop',message}],usage});
});}
''')
    seed='https://detail.tmall.com/item.htm?id=100'
    products=[{'id':ident,'source_url':url,'brand':'Test','category':'coat','series':'test',
               'asset':str(tmp_path/(ident+'.png')),'sha256':ident,'is_mock':False}
              for ident,url in [('seed',seed),('reference','https://detail.tmall.com/item.htm?id=101')]]
    manifest=tmp_path/'reference-set.json';write_json(manifest,{'status':'collected','products':products})
    profile=ModelProfile(model_id='glm-5.3',provider_module=str(provider),model_location='local')
    budget=policy(per_request_output_tokens=20000)
    budget.prices[profile.model_id]=budget.prices['mock-style-v1']
    config=AgentConfig(execution='custom',learning_only=True,image_adapter='disabled',limits=Limits(image_calls=0),
        platform_adapter=FROZEN_ADAPTER,platform_options={'reference_manifest':str(manifest),'reference_manifest_sha256':file_hash(manifest)},
        text_model=profile,vision_model=profile.model_copy(update={'model_id':'unused-vision'}),
        model_budget=budget,learning_optimization=optimization())
    agent=Agent(tmp_path/'data',PROJECT)
    job=agent.create(config,seed=seed)
    runtime=PiRuntime(agent.store,job,config,PROJECT,Tools(agent.store,job,config))
    try:
        runtime.run('seed-initialize','initialize',{'observation':{'product_id':'seed'}})
        ledger=ModelLedger(agent.store);calls=ledger.snapshot(job)['calls']
        assert len(calls)==1+int(truncated) and all(c['status']=='settled' for c in calls)
        assert ledger.total_tokens(job)['used']==8719+4196*int(truncated)
        assert [c['reservation']['requested_tokens']['output_tokens'] for c in calls]==([4096,20000] if truncated else [4096])
        assert all(c['reservation']['reserved']['output_tokens']==20000 for c in calls)
        audit=[event for event in agent.store.events(job) if event['type']=='model_output_retry']
        assert len(audit)==int(truncated)
        before=agent.store.counters(job)
        runtime.run('seed-initialize','initialize',{'observation':{'product_id':'seed'}})
        assert agent.store.counters(job)==before
    finally:runtime.close();agent.close()


def test_known_output_overrun_cannot_acknowledge_an_aggregate_breach_or_unknown_bill(legacy):
    from visual_style_agent.model_recovery import acknowledge_output_overrun
    a,j,ledger,_,_=legacy
    with pytest.raises(AgentError,match='known recorded'):acknowledge_output_overrun(a.store,j,'legacy:1','Explicit request')
    with pytest.raises(NeedsInput):ledger.settle(j,'legacy:1',usage(30,completion_tokens=200),manual=True)
    a.store.db.execute("UPDATE model_budget_accounts SET ceiling=1 WHERE scope='run' AND id=? AND kind='output_tokens'",(j,))
    before=ledger.snapshot(j)
    with pytest.raises(AgentError,match='Aggregate budget'):acknowledge_output_overrun(a.store,j,'legacy:1','Explicit request',output_headroom=1000)
    assert ledger.snapshot(j)==before and not a.store.get(j,'model_output_headroom','mock-style-v1')


def test_incomplete_paid_response_uses_new_policy_but_completed_stages_keep_old_identity(legacy,monkeypatch):
    from visual_style_agent.model_recovery import acknowledge_output_overrun
    a,j,ledger,budget,_=legacy;frozen=a.store.job(j)['config']
    ledger.allow_unknown(j,'legacy:1','Explicit continuation, retain unknown reservation')
    first=configure_recovery(a.store,j,'First bounded execution policy')
    a.store.stage_started(j,'failed-execution-1','original-failed-input','synthesize')
    ledger.reserve(j,'paid:1','failed-execution-1','mock-style-v1',1000,100,budget,Limits(),context_mode=True)
    with pytest.raises(NeedsInput):ledger.settle(j,'paid:1',usage(30,completion_tokens=200))
    acknowledge_output_overrun(a.store,j,'paid:1','Explicit continuation within original caps',output_headroom=1000)
    saved={'stage':'failed-execution-1','model':'mock-style-v1','stop_reason':'stop','text':'{"rules":['}
    a.store.put(j,'provider_responses','paid:1',saved)
    second=configure_recovery(a.store,j,'Retry the incomplete paid JSON at lower reasoning',incomplete_response_call='paid:1')
    assert second['revision']==2 and a.store.get(j,'model_execution_recovery','1')==first
    assert a.store.get(j,'model_response_rejections','paid:1')['bill_retained']
    a.store.stage_started(j,'cached-execution-1','old-good-input','choose')
    a.store.stage_done(j,'cached-execution-1',{'product_id':'ref','reason':'Already paid','is_mock':False})
    calls=[]
    runtime=PiRuntime(a.store,j,AgentConfig.model_validate(frozen),PROJECT,None)
    monkeypatch.setattr(runtime,'_run',lambda key,task,payload,**kw:calls.append((key,kw['execution_policy'])) or {'is_mock':False})
    runtime.run('cached','choose',{});runtime.run('failed','synthesize',{})
    assert calls==[('cached-execution-1',first),('failed-execution-2',second)]
    assert a.store.job(j)['config']==frozen and ledger.snapshot(j)['calls'][-1]['receipt']['completion_tokens']==200
    saved['text']='{"rules":[]}';a.store.put(j,'provider_responses','paid:1',saved)
    with pytest.raises(AgentError,match='Complete JSON'):configure_recovery(a.store,j,'Cannot discard complete output',incomplete_response_call='paid:1')
    assert a.store.get(j,'model_execution_recovery','current')==second


def test_paid_style_contract_failure_recovers_feedback_without_inventing_findings_or_new_bill(tmp_path):
    a=Agent(tmp_path/'data',PROJECT);c=AgentConfig(model_budget=policy());j=a.create(c);ledger=ModelLedger(a.store)
    key='style-qa';a.store.stage_started(j,key,'fixed-input','evaluate_style')
    ledger.reserve(j,'paid-style:1',key,'mock-style-v1',1000,100,c.model_budget,c.limits)
    ledger.settle(j,'paid-style:1',usage())
    response={'is_mock':True,'findings':[{'dimension':'labels','status':'match','reference_observation':'Fixture reference',
        'output_observation':'Fixture output','repair':''}]}
    saved={'stage':key,'model':'mock-style-v1','stop_reason':'stop','text':canonical(response)}
    a.store.put(j,'provider_responses','paid-style:1',saved);runtime=PiRuntime(a.store,j,c,PROJECT,None)
    payload={'style_card':{'weights':{'composition':100}}};before=ledger.snapshot(j)
    try:
        assert runtime._paid_collection_response(key,payload,'other-input','mock-style-v1','evaluate_style') is None
        assert not a.store.get(j,'model_validation_feedback',key)
        assert runtime._paid_collection_response(key,payload,'fixed-input','mock-style-v1','evaluate_style') is None
        feedback=a.store.get(j,'model_validation_feedback',key)
        assert feedback['feedback']['previous_result']==response and 'expected composition; received labels' in feedback['feedback']['error']
        assert feedback['input_hash']=='fixed-input' and feedback['status']=='pending'
        assert a.store.get(j,'provider_responses','paid-style:1')==saved and ledger.snapshot(j)==before
        assert runtime.process is None
    finally:runtime.close();a.close()


def test_style_contract_correction_remains_bounded_and_does_not_approve_missing_dimensions(tmp_path,monkeypatch):
    a=Agent(tmp_path/'data',PROJECT);c=AgentConfig();j=a.create(c)
    runtime=PiRuntime(a.store,j,c,PROJECT,Tools(a.store,j,c));validations=[]
    original=runtime.validate_result
    def invalid(task,result,payload):
        validations.append(task)
        if task=='evaluate_style':raise AgentError('Style observations must cover exactly the frozen scorecard: expected composition')
        return original(task,result,payload)
    monkeypatch.setattr(runtime,'validate_result',invalid)
    monkeypatch.setattr(runtime,'image_inputs',lambda task,payload:([],[]))
    try:
        with pytest.raises(NeedsInput,match='invalid after one bounded correction'):
            runtime.run('style','evaluate_style',{'style_card':{'weights':{'composition':100}}})
        assert len(validations)==2 and a.store.counters(j)['model_requests']==2
        assert not a.store.db.execute("SELECT 1 FROM stages WHERE job=? AND key='style' AND status='succeeded'",(j,)).fetchone()
    finally:runtime.close();a.close()


def test_model_reconcile_cli_settles_only_from_an_explicit_receipt(legacy,tmp_path):
    from visual_style_agent.cli import main
    agent,job,ledger,_,_=legacy
    ledger.allow_unknown(job,'legacy:1','Keep the unknown reservation until the statement arrives')
    waiver=agent.store.get(job,'model_usage_waivers','legacy:1')
    counters=agent.store.counters(job)
    args=['--data-dir',str(agent.root),'model-reconcile',job,'--call','legacy:1']
    receipt=tmp_path/'receipt.json'
    receipt.write_text(json.dumps({'prompt_tokens':-1,'completion_tokens':0,'cost':'0','billing_unit':'CNY'}))
    assert main(args+['--note','Checked statement','--receipt',str(receipt)])==2
    assert main(args+['--note',' ','--no-charge'])==2
    assert ledger.snapshot(job)['calls'][0]['status']=='unknown'
    receipt.write_text(json.dumps({'prompt_tokens':25,'completion_tokens':10,'cost':'0.000025','billing_unit':'CNY','request_id':'supplier-1'}))
    verified=args+['--note','Matched the request to the provider statement','--receipt',str(receipt)]
    assert main(verified)==main(verified)==0
    row=ledger.snapshot(job)['calls'][0]
    assert row['status']=='settled' and row['receipt']['request_id']=='supplier-1'
    assert row['continuation']==waiver and agent.store.counters(job)==counters
    audit=agent.store.records(job,'model_manual_reconciliations')
    assert len(audit)==1 and audit[0]['receipt']==row['receipt']
    assert sum(e['type']=='model_usage_manually_reconciled' for e in agent.store.events(job))==1


@pytest.mark.parametrize('outcome', ['success','again','unknown','total'])
def test_frozen_handoff_automatically_retries_only_known_output_overrun(tmp_path,monkeypatch,outcome):
    from test_production_learning import optimization
    from visual_style_agent.frozen_platform import FROZEN_ADAPTER
    from visual_style_agent.storage import file_hash

    monkeypatch.setenv('VSA_RELAY_LIVE_ENABLED','1');monkeypatch.setenv('VSA_RELAY_API_KEY','OFFLINE_FIXTURE')
    provider=tmp_path/'relay-fixture.mjs'
    provider.write_text('import {createStream as relay} from '+json.dumps((PROJECT/'services/pi-runner/providers/relay-chat.mjs').as_uri())+';'+"""
export function createStream(args){return relay(args,async(_url,options)=>{
    const body=JSON.parse(options.body);
    const mode=body.model.split('-').at(-1);
    const first=body.max_tokens===256;
    if(!first&&body.max_tokens!==600)throw Error('Unexpected retry output limit');
    const message={role:'assistant',content:JSON.stringify({product_id:'ref',reason:'matched',is_mock:false})};
    const completion_tokens=first?300:mode==='again'?601:10;
    const usage={prompt_tokens:40,completion_tokens,total_tokens:40+completion_tokens};
    return Response.json({model:body.model,choices:[{index:0,finish_reason:'stop',message}],
      ...(mode==='unknown'?{}:{usage})});
});}
""")
    seed='https://detail.tmall.com/item.htm?id=100'
    products=[{'id':i,'source_url':url,'brand':'Test','category':'coat','series':'test','asset':str(tmp_path/(i+'.png')),
               'sha256':i,'is_mock':False} for i,url in [('seed',seed),('ref','https://detail.tmall.com/item.htm?id=101')]]
    manifest=tmp_path/'reference-set.json';manifest.write_text(json.dumps({'status':'collected','products':products}))
    profile=ModelProfile(model_id='qwen-fixture-'+outcome,provider_module=str(provider),model_location='local')
    budget=policy(per_request_input_tokens=8192,per_request_output_tokens=20000,
                  prices={profile.model_id:{'input_per_million':'1','output_per_million':'2'}})
    opt=optimization(stages={'choose':{'max_tokens':256}})
    config=AgentConfig(execution='custom',learning_only=True,image_adapter='disabled',limits=Limits(image_calls=0),
        total_token_limit=4500 if outcome=='total' else 2_000_000,platform_adapter=FROZEN_ADAPTER,
        platform_options={'reference_manifest':str(manifest),'reference_manifest_sha256':file_hash(manifest)},
        text_model=profile,vision_model=profile,model_budget=budget,learning_optimization=opt)
    agent=Agent(tmp_path/'data',PROJECT);job=agent.create(config,seed=seed)
    runtime=PiRuntime(agent.store,job,config,PROJECT,Tools(agent.store,job,config))
    payload={'candidates':[{'id':'ref'}]};ledger=ModelLedger(agent.store)
    try:
        if outcome=='success':
            assert runtime.run('choice','choose',payload)['product_id']=='ref'
            assert runtime.run('choice','choose',payload)['product_id']=='ref'
        else:
            with pytest.raises(NeedsInput) as error:runtime.run('choice','choose',payload)
            assert error.value.reason==('model_budget_unknown' if outcome=='unknown' else 'model_call_overrun')
        calls=ledger.snapshot(job)['calls']
        assert len(calls)==(2 if outcome in {'success','again'} else 1)
        if outcome in {'success','again'}:
            retry=agent.store.get(job,'model_output_headroom','choice')
            assert retry['tokens']==600 and retry['source_call_id']==calls[0]['id']
            assert calls[0]['status']=='settled' and calls[0]['receipt']['completion_tokens']==300
        else:
            assert not agent.store.get(job,'model_output_headroom','choice')
        assert not ledger.total_tokens(job)['overrun']
    finally:runtime.close();agent.close()


@pytest.mark.parametrize('mode',['estimate','no_charge'])
def test_explicit_unknown_settlement_is_auditable_without_another_model_request(legacy,mode):
    from visual_style_agent.model_budget import reconcile_unknown_call,unknown_calls

    a,j,ledger,_,_=legacy
    calls=unknown_calls(a.store,[j])
    assert len(calls)==1 and calls[0]['id']=='legacy:1'
    assert calls[0]['run_id']==j and calls[0]['reserved_input']==900000 and calls[0]['created_at']>0
    counters=a.store.counters(j)
    kwargs={'at_reserved':mode=='estimate','no_charge':mode=='no_charge'}
    record=reconcile_unknown_call(a.store,j,'legacy:1','Reference statement unavailable; user decision',**kwargs)
    assert record==reconcile_unknown_call(a.store,j,'legacy:1','Reference statement unavailable; user decision',**kwargs)
    row=ledger.snapshot(j)['calls'][0]
    assert not unknown_calls(a.store,[j]) and counters==a.store.counters(j)
    if mode=='estimate':
        assert record['estimated'] and record['basis']=='reserved'
        assert row['receipt'] is None and row['status']=='written_off'
        assert record['amounts']['amount']==calls[0]['reserved_nano']
        actual={'prompt_tokens':4,'completion_tokens':5,'cost':'0.00002','billing_unit':'CNY'}
        corrected=reconcile_unknown_call(a.store,j,'legacy:1','Matched a late supplier receipt',actual)
        assert corrected['status']=='settled'
        assert ledger.snapshot(j)['calls'][0]['receipt']['cost']=='0.00002'
    else:
        assert row['status']=='settled' and row['receipt']['cost']=='0'
    assert counters==a.store.counters(j)
