import json
from pathlib import Path

import pytest

from visual_style_agent.domain import AgentConfig, Limits, NeedsInput
from visual_style_agent.engine import Agent
from visual_style_agent.model_budget import ModelLedger
from visual_style_agent.storage import Store
from test_v4_learning import policy, usage


PROJECT=Path(__file__).resolve().parents[1]


def test_new_runs_default_to_one_million_and_support_the_authorized_two_million_ceiling():
    assert AgentConfig().total_token_limit==1_000_000
    assert AgentConfig(total_token_limit=2_000_000).total_token_limit==2_000_000
    assert AgentConfig(total_token_limit=4_000_000).total_token_limit==4_000_000
    for value in (0,4_000_001):
        with pytest.raises(ValueError):AgentConfig(total_token_limit=value)


def test_explicit_execution_increase_preserves_money_usage_unknown_calls_and_wait_state(tmp_path):
    from visual_style_agent.model_budget import increase_execution_limits
    from visual_style_agent.domain import AgentError
    agent=Agent(tmp_path,PROJECT)
    try:
        budget=policy(per_request_input_tokens=60)
        job=agent.create(AgentConfig(total_token_limit=100,model_budget=budget))
        ledger=ModelLedger(agent.store)
        ledger.reserve(job,'unknown','original','mock-style-v1',1,20,budget,Limits())
        with pytest.raises(NeedsInput):ledger.settle(job,'unknown',{})
        agent.store.status(job,'waiting_input','model_budget_unknown')
        before=ledger.snapshot(job);counts=agent.store.counters(job)
        result=increase_execution_limits(agent.store,job,total_token_limit=200,model_requests=180,note='Explicit fixture user authorization')
        after=ledger.snapshot(job)
        assert after['calls']==before['calls'] and after['accounts']==before['accounts']
        assert after['total_tokens']['reserved']==before['total_tokens']['reserved']==80
        assert after['total_tokens']['ceiling']==200
        assert agent.store.job(job)['reason']=='model_budget_unknown' and agent.store.counters(job)==counts
        assert agent.store.job(job)['config']['model_budget']==budget.model_dump()
        assert increase_execution_limits(agent.store,job,total_token_limit=200,model_requests=180,note='Explicit fixture user authorization')==result
        with pytest.raises(AgentError):increase_execution_limits(agent.store,job,total_token_limit=199,model_requests=181,note='No reductions')
        with pytest.raises(AgentError):increase_execution_limits(agent.store,job,total_token_limit=201,model_requests=181,note='')
    finally:agent.close()


def test_input_plus_output_exact_boundary_is_persistent_and_denial_is_atomic(tmp_path):
    budget=policy(per_request_input_tokens=30)
    agent=Agent(tmp_path,PROJECT)
    job=agent.create(AgentConfig(total_token_limit=100,model_budget=budget))
    try:
        ledger=ModelLedger(agent.store)
        for call in ('first','repair'):
            ledger.reserve(job,call,'stage','mock-style-v1',30,20,budget,Limits())
            ledger.settle(job,call,usage(30,completion_tokens=20,total_tokens=50))
        assert ledger.snapshot(job)['total_tokens']=={'ceiling':100,'used':100,'reserved':0,'remaining':0,'overrun':False}
        before=ledger.snapshot(job);counts=agent.store.counters(job)
        with pytest.raises(NeedsInput,match='total input plus output'):
            ledger.reserve(job,'third','stage','mock-style-v1',1,1,budget,Limits())
        assert ledger.snapshot(job)==before and agent.store.counters(job)==counts
    finally:agent.close()
    store=Store(tmp_path)
    try:
        ledger=ModelLedger(store)
        assert ledger.snapshot(job)['total_tokens']['used']==100
        with pytest.raises(NeedsInput):ledger.reserve(job,'after-restart','stage','mock-style-v1',1,1,budget,Limits())
    finally:store.close()


def test_unknown_usage_waiver_does_not_release_total_token_reservation(tmp_path):
    budget=policy(per_request_input_tokens=60)
    agent=Agent(tmp_path,PROJECT)
    job=agent.create(AgentConfig(total_token_limit=100,model_budget=budget))
    try:
        ledger=ModelLedger(agent.store)
        ledger.reserve(job,'unknown','stage','mock-style-v1',1,20,budget,Limits())
        with pytest.raises(NeedsInput):ledger.settle(job,'unknown',{})
        ledger.allow_unknown(job,'unknown','Explicit fixture authorization to continue with unknown usage')
        assert ledger.total_tokens(job)['reserved']==80
        with pytest.raises(NeedsInput,match='total input plus output'):
            ledger.reserve(job,'next','stage','mock-style-v1',20,10,policy(per_request_input_tokens=20),Limits())
        assert ledger.total_tokens(job)['reserved']==80
    finally:agent.close()


def test_near_limit_shrinks_input_grant_only_when_context_fits_and_keeps_replay_identity(tmp_path):
    budget=policy(per_request_input_tokens=30)
    agent=Agent(tmp_path,PROJECT)
    job=agent.create(AgentConfig(total_token_limit=100,model_budget=budget))
    try:
        ledger=ModelLedger(agent.store)
        ledger.reserve(job,'first','stage','mock-style-v1',1,20,budget,Limits())
        ledger.settle(job,'first',usage())
        larger=policy(per_request_input_tokens=100)
        before=ledger.snapshot(job);counts=agent.store.counters(job)
        with pytest.raises(NeedsInput):ledger.reserve(job,'too-large','stage','mock-style-v1',51,10,larger,Limits())
        assert ledger.snapshot(job)==before and agent.store.counters(job)==counts
        ledger.reserve(job,'last','stage','mock-style-v1',40,10,larger,Limits())
        row=ledger.snapshot(job)['calls'][-1]
        assert row['reservation']['reserved']['input_tokens']==50
        assert row['reservation']['requested_tokens']['input_tokens']==100
        assert ledger.total_tokens(job)['used']+ledger.total_tokens(job)['reserved']==100
        with pytest.raises(NeedsInput,match='previously granted'):
            ledger.reserve(job,'last','stage','mock-style-v1',40,10,larger,Limits())
    finally:agent.close()


def test_provider_overrun_is_recorded_and_other_budget_increase_cannot_clear_total_cap(tmp_path):
    budget=policy(per_request_input_tokens=90)
    agent=Agent(tmp_path,PROJECT)
    job=agent.create(AgentConfig(total_token_limit=100,model_budget=budget))
    try:
        ledger=ModelLedger(agent.store)
        ledger.reserve(job,'over','stage','mock-style-v1',1,10,budget,Limits())
        with pytest.raises(NeedsInput):ledger.settle(job,'over',usage(95,total_tokens=105))
        assert ledger.total_tokens(job)=={'ceiling':100,'used':105,'reserved':0,'remaining':0,'overrun':True}
        ledger.increase(job,'run',{'input_tokens':20_000_000,'output_tokens':2_000_000,'amount':'30'})
        assert ledger.snapshot(job)['calls'][0]['status']=='overrun'
        with pytest.raises(NeedsInput):ledger.reserve(job,'next','stage','mock-style-v1',1,1,budget,Limits())
    finally:agent.close()


def test_skill_main_only_records_token_overruns_without_blocking_the_next_paid_call(tmp_path):
    budget=policy(per_request_input_tokens=100,run={'input_tokens':1,'output_tokens':1,'amount':'1'})
    config=AgentConfig(skill_main_only=True,production_workflow_version=2,image_set_version=1,
                       total_token_limit=1,model_budget=budget)
    store=Store(tmp_path)
    try:
        store.create('main',config.model_dump(),{})
        ledger=ModelLedger(store)
        ledger.reserve('main','one','analyze','mock-style-v1',10,20,budget,Limits())
        receipt=usage(80,completion_tokens=90,total_tokens=170)|{'cost':'0.01','billing_unit':budget.currency}
        assert ledger.settle('main','one',receipt)=='settled'
        assert ledger.total_tokens('main')=={'ceiling':None,'used':170,'reserved':0,'remaining':None,'overrun':False}
        ledger.reserve('main','two','quality','mock-style-v1',10,20,budget,Limits())
        with pytest.raises(NeedsInput,match='exceeds its reserved budget'):
            ledger.settle('main','two',receipt|{'cost':'1'})
        assert ledger.snapshot('main')['calls'][-1]['status']=='overrun'
    finally:store.close()


def test_historical_frozen_config_is_not_rewritten_or_usage_reset(tmp_path):
    agent=Agent(tmp_path,PROJECT)
    job=agent.create(AgentConfig())
    try:
        config=agent.store.job(job)['config'];config.pop('total_token_limit')
        agent.store.db.execute('UPDATE jobs SET config=? WHERE id=?',(json.dumps(config),job))
        ledger=ModelLedger(agent.store)
        ledger.reserve(job,'old','stage','mock-style-v1',1,10,policy(),Limits())
        ledger.settle(job,'old',usage())
        assert ledger.total_tokens(job)['ceiling'] is None
        assert ledger.total_tokens(job)['used']==40
        assert 'total_token_limit' not in agent.store.job(job)['config']
    finally:agent.close()


def test_one_exhausted_brand_yields_to_another_with_its_own_token_cap(tmp_path):
    from test_queue import submit
    from visual_style_agent.scheduler import Scheduler
    from visual_style_agent.worker import Worker
    queue=Scheduler(tmp_path/'data');worker=Worker(queue.store.root)
    try:
        batch=submit(queue,['mock://catalog/A/shoes/a','mock://catalog/B/shoes/b'],
                     config={'learning_only':True,'limits':{'image_calls':0},'model_budget':policy().model_dump()})
        a,b=batch['runs'];agent=Agent(queue.store.root,PROJECT)
        try:
            claimed=queue.claim('fixture');worker.materialize(agent,claimed)
            ledger=ModelLedger(agent.store)
            ledger.reserve(a['id'],'last','fixture','mock-style-v1',1,100000,policy(per_request_input_tokens=900000),Limits())
            ledger.settle(a['id'],'last',usage(900000,completion_tokens=100000,total_tokens=1000000))
            with pytest.raises(NeedsInput):ledger.reserve(a['id'],'blocked','fixture','mock-style-v1',1,100,policy(),Limits())
            agent.store.status(a['id'],'waiting_input','model_budget_exceeded')
            queue.finish(a['id'],'fixture',claimed['token'],agent.summary(a['id']))
        finally:agent.close()
        result=worker.once()
        assert result['id']==b['id'] and result['reason']=='learning_review'
        assert queue.run(a['id'])['reason']=='model_budget_exceeded'
        assert ModelLedger(queue.store).total_tokens(a['id'])['used']==1_000_000
        assert ModelLedger(queue.store).total_tokens(b['id'])['remaining']>0
    finally:worker.close();queue.close()


def test_production_preflight_rejects_indivisible_reservation_larger_than_total_limit():
    from visual_style_agent.production import production_preflight
    config=AgentConfig(total_token_limit=100,model_budget=policy(per_request_input_tokens=1_000_000))
    # Custom preparation may be incomplete; token incompatibility must still be explicit.
    config=config.model_copy(update={'execution':'custom'})
    result=production_preflight(config,{})
    assert 'model_budget.output_reservation_exceeds_total_token_limit' in result['missing']
    config=config.model_copy(update={'skill_main_only':True})
    assert 'model_budget.output_reservation_exceeds_total_token_limit' not in production_preflight(config,{})['missing']


def test_production_context_omits_learning_history_without_losing_pixels_rules_or_archive(tmp_path,monkeypatch):
    from visual_style_agent.adapters import Tools, MockPlatform
    from visual_style_agent.pi_runtime import PiRuntime
    config=AgentConfig(model_budget=policy())
    agent=Agent(tmp_path/'data',PROJECT);job=agent.create(config)
    runtime=PiRuntime(agent.store,job,config,PROJECT,Tools(agent.store,job,config))
    target=MockPlatform(tmp_path/'target').collect('target')
    reference=MockPlatform(tmp_path/'reference').collect('reference')
    loaded={'sha256':'frozen-archive','instructions':'Preserve the target',
            'style':{'rules':[{'id':'r1'}]},'recipes':[{'id':'hero','rule_ids':['r1']}],
            'reference_images':[{'path':reference['asset'],'sha256':reference['sha256']}],
            'learning_evidence':{'immutable_history':'do-not-resend-full-learning-history'}}
    payload={'loaded':loaded,'target_asset':{'path':target['asset'],'sha256':target['sha256']},
             'width':128,'height':128,'count':1,'brief':'Product test'}
    sent=[];original=runtime.send
    def capture(message):
        if message.get('type')=='start':sent.append(message)
        original(message)
    monkeypatch.setattr(runtime,'send',capture)
    try:
        result=runtime.run('plan','plan',payload)
        assert result['rule_ids']==['r1'] and result['is_mock']
        message=sent[0];model_loaded=message['payload']['loaded']
        assert 'learning_evidence' not in model_loaded
        assert model_loaded['sha256']==loaded['sha256'] and model_loaded['style']==loaded['style']
        assert model_loaded['recipes']==loaded['recipes']
        assert len(message['images'])==2
        assert [(r['role'],r['source_sha256']) for r in message['image_resources']]==[
            ('target',target['sha256']),('reference',reference['sha256'])]
        assert loaded['learning_evidence']['immutable_history']=='do-not-resend-full-learning-history'
        before=agent.store.counters(job)
        assert runtime.run('plan','plan',payload)==result and agent.store.counters(job)==before
    finally:runtime.close();agent.close()


def test_explicit_monetary_increase_keeps_unknown_holds_and_existing_usage(tmp_path):
    from visual_style_agent.model_budget import increase_execution_limits,nano
    agent=Agent(tmp_path,PROJECT)
    try:
        budget=policy(per_request_input_tokens=60);job=agent.create(AgentConfig(total_token_limit=100,model_budget=budget))
        ledger=ModelLedger(agent.store);ledger.reserve(job,'unknown','original','mock-style-v1',1,20,budget,Limits())
        with pytest.raises(NeedsInput):ledger.settle(job,'unknown',{})
        before=ledger.snapshot(job)
        increase_execution_limits(agent.store,job,total_token_limit=4_000_000,model_requests=400,amount='30',note='Explicit amount and token authorization fixture')
        after=ledger.snapshot(job)
        assert after['calls']==before['calls'] and after['total_tokens']['reserved']==80
        assert after['total_tokens']['used']==before['total_tokens']['used']
        for original,changed in zip(before['accounts'],after['accounts'],strict=True):
            assert original['used']==changed['used'] and original['reserved']==changed['reserved']
            assert changed['ceiling']==(nano('30') if changed['kind']=='amount' else original['ceiling'])
        assert agent.store.job(job)['config']['model_budget']['prices']==budget.model_dump()['prices']
    finally:agent.close()


def test_pilot_token_grant_preserves_money_receipts_and_other_jobs(tmp_path):
    from visual_style_agent.model_audit import budget_version
    money_cap={'input_tokens':5,'output_tokens':5,'amount':'0.015'}
    budget=policy(run=money_cap,per_request_input_tokens=6000)
    agent=Agent(tmp_path/"pilot",PROJECT)
    sibling=Agent(tmp_path/"other",PROJECT)
    try:
        config=AgentConfig(total_token_limit=10,model_budget=budget)
        job=agent.create(config)
        other=sibling.create(config)
        other_ledger=ModelLedger(sibling.store)
        store=agent.store
        ledger=ModelLedger(store)
        old_version=budget_version(store,job)
        store.put(job,'pilot_token_grant','current',{'binding':{'manifest_sha256':'test-manifest'},'output_limits':{'mock-style-v1':4000}})
        assert budget_version(store,job)!=old_version
        assert ledger.total_tokens(job)['ceiling'] is None
        assert other_ledger.total_tokens(other)['ceiling']==10
        with pytest.raises(NeedsInput):
            other_ledger.reserve(other,'blocked','stage','mock-style-v1',10,4000,budget,Limits())
        ledger.reserve(job,'first','stage','mock-style-v1',10,4000,budget,Limits())
        ledger.settle(job,'first',usage(5000,completion_tokens=3000))
        assert ledger.total_tokens(job)['used']==8000
        with pytest.raises(NeedsInput,match='amount'):
            ledger.reserve(job,'blocked','next','mock-style-v1',10,4000,budget,Limits())
        assert ledger.total_tokens(job)['reserved']==0
    finally:
        agent.close()
        sibling.close()
