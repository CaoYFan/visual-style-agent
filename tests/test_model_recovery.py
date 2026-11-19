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
