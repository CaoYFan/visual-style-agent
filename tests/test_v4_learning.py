import io
import json
import zipfile
from pathlib import Path

import pytest
from PIL import Image

from visual_style_agent.domain import AgentConfig,AgentError,Limits,ModelBudget,NeedsInput
from visual_style_agent.engine import Agent
from visual_style_agent.learning_inputs import prepare_inputs,validate_inputs
from visual_style_agent.model_budget import ModelLedger
from visual_style_agent.storage import Store,canonical,digest,file_hash,write_json
from visual_style_agent.skills import load_skill

PROJECT=Path(__file__).resolve().parents[1]


def collection(product):
    root=Path(product['asset']).parent;rows=[]
    for number,role in enumerate(['main','gallery','detail','detail','notice','gallery']):
        path=Path(product['asset']) if not number else root/f"{product['id']}-{number}.png"
        if number:Image.new('RGB',(220,1200 if role=='detail' else 220),(number*30,int(digest(product['id'])[:2],16),int(digest(product['id'])[2:4],16))).save(path)
        rows.append({'role':role,'path':str(path),'sha256':file_hash(path),'source_url':f'https://images.example/{product["id"]}/{number}'})
    # Repeated gallery bytes must never consume a second selection slot.
    rows.append(rows[1].copy())
    write_json(Path(product['asset']).with_suffix('.source.json'),{'collection_status':'complete','brand':product['brand'],'category':product['category'],'source_url':product['source_url'],'gallery':rows})


def install_collection(monkeypatch):
    from visual_style_agent.adapters import MockPlatform
    original=MockPlatform.collect
    def collect(self,ident):
        p=original(self,ident)
        if not Path(p['asset']).with_suffix('.source.json').exists():collection(p)
        return p
    monkeypatch.setattr(MockPlatform,'collect',collect)


def policy(**changes):
    cap={'input_tokens':10_000_000,'output_tokens':1_000_000,'amount':'20'}
    data={'currency':'CNY','prices':{'mock-style-v1':{'input_per_million':'1','output_per_million':'2'}},'per_request_input_tokens':100000,'run':cap,'task':cap,'batch':cap}
    return ModelBudget.model_validate(data|changes)


def test_selected_images_are_frozen_reproducible_and_bound_to_each_product(tmp_path,monkeypatch):
    install_collection(monkeypatch)
    from visual_style_agent.adapters import MockPlatform
    store=Store(tmp_path/'db')
    try:
        p=MockPlatform(tmp_path/'images').collect('seed')
        receipt_path=Path(p['asset']).with_suffix('.source.json')
        source=json.loads(receipt_path.read_text());source.update(title='Seller title',properties={'material':'Seller claim'})
        write_json(receipt_path,source)
        selected,root=prepare_inputs(store,'job',p)
        assert selected['source_text']['title']=='Seller title' and selected['source_text']['properties']=={'material':'Seller claim'}
        assert [r['source_order'] for r in selected['images']]==[1,2,3,4]
        assert [r['role'] for r in selected['images']]==['main','gallery','detail','detail']
        assert len({r['source_sha256'] for r in selected['images']})==4
        assert selected['images'][2]['crop']==[0,435,220,765]
        assert prepare_inputs(store,'job',p)[0]==selected
        bad=json.loads(canonical(selected));bad['images'][0]['product_id']='other'
        with pytest.raises(AgentError,match='identity'):validate_inputs(bad,lambda name:(root/name).read_bytes())
        (root/selected['images'][2]['preview']).write_bytes(b'changed')
        with pytest.raises(AgentError,match='bytes changed'):prepare_inputs(store,'job',p)
    finally:store.close()


def test_full_multi_image_learning_archive_loads_without_original_collection_and_rejects_false_crops(tmp_path,monkeypatch):
    install_collection(monkeypatch)
    a=Agent(tmp_path/'data',PROJECT)
    try:
        job=a.create(AgentConfig(learning_only=True,learning_images=True,model_budget=policy(),limits=Limits(image_calls=0)))
        summary=a.run(job)
        assert summary['reason']=='learning_review' and summary['rounds']==5
        artifact=summary['waiting']['artifact'];loaded=load_skill(artifact)
        visual=loaded['learning_evidence']['visual_inputs']
        assert len(visual)==6 and sum(len(r['images']) for r in visual.values())==24
        assert loaded['learning_evidence']['seed']['observation']['image_evidence']
        # Standalone reader must not depend on the original collector or selection files.
        import shutil
        shutil.rmtree(a.store.root/'jobs'/job/'learning-inputs')
        assert load_skill(artifact)['sha256']==artifact['sha256']
        import hashlib
        with zipfile.ZipFile(artifact['archive']) as z:files={name:z.read(name) for name in z.namelist()}
        evidence=json.loads(files['evidence/visual-inputs.json']);next(iter(evidence.values()))['images'][0]['crop'][2]-=1
        files['evidence/visual-inputs.json']=canonical(evidence).encode()
        manifest=json.loads(files['manifest.json']);manifest['files']['evidence/visual-inputs.json']=hashlib.sha256(files['evidence/visual-inputs.json']).hexdigest()
        files['manifest.json']=canonical(manifest).encode()
        fake=tmp_path/'tampered.skill'
        with zipfile.ZipFile(fake,'w') as z:
            for name,data in files.items():z.writestr(name,data)
        with pytest.raises(AgentError,match='crop'):load_skill({'archive':str(fake),'sha256':file_hash(fake)})
    finally:a.close()


def test_fact_evidence_requires_exact_coverage_and_known_selected_assets(tmp_path,monkeypatch):
    install_collection(monkeypatch)
    from visual_style_agent.adapters import MockPlatform
    from visual_style_agent.validation import validate_observation
    store=Store(tmp_path/'db')
    try:
        p=MockPlatform(tmp_path/'images').collect('seed');selection,_=prepare_inputs(store,'job',p)
        observation={'product_id':'seed','facts':['Visible seam'],'asset_ids':['seed:1'],'image_evidence':[{'fact_index':0,'asset_ids':['seed:1']}],'is_mock':True}
        validate_observation(observation,p,selection)
        for change in [{'image_evidence':[]},{'asset_ids':['other:1']},{'image_evidence':[{'fact_index':1,'asset_ids':['seed:1']}]}]:
            with pytest.raises(AgentError):validate_observation(observation|change,p,selection)
    finally:store.close()


def make_job(tmp_path,config=None):
    a=Agent(tmp_path,PROJECT);job=a.create(config or AgentConfig())
    return a,job,ModelLedger(a.store)


def usage(tokens=30,**changes):return {'model':'mock-style-v1','prompt_tokens':tokens,'completion_tokens':10,'reasoning_tokens':4}|changes


def test_budget_reserves_before_call_settles_once_and_survives_restart(tmp_path):
    a,job,ledger=make_job(tmp_path)
    try:
        ledger.reserve(job,'c1','stage','mock-style-v1',1000,4096,policy(),Limits())
        assert a.store.counters(job)['model_requests']==1
        with pytest.raises(NeedsInput,match='previously granted'):ledger.reserve(job,'c1','stage','mock-style-v1',1000,4096,policy(),Limits())
        assert ledger.settle(job,'c1',usage())=='settled'
        before=ledger.snapshot(job);ledger.settle(job,'c1',usage());assert ledger.snapshot(job)==before
        with pytest.raises(AgentError,match='Conflicting'):ledger.settle(job,'c1',usage(31))
    finally:a.close()
    reopened=Store(tmp_path)
    try:
        accounts=ModelLedger(reopened).snapshot(job)['accounts']
        assert next(r for r in accounts if r['kind']=='input_tokens')['used']==30
        assert next(r for r in accounts if r['kind']=='output_tokens')['used']==10 # reasoning already included
        assert all(r['reserved']==0 for r in accounts)
    finally:reopened.close()


@pytest.mark.parametrize('receipt',[{},usage(cost='1',billing_unit='credit'),usage(model='another'),usage(prompt_tokens=-1),usage(cost='999999999999999999',billing_unit='CNY')])
def test_unknown_usage_keeps_reservation_and_blocks_new_calls_until_manual_reconciliation(tmp_path,receipt):
    a,job,ledger=make_job(tmp_path)
    try:
        ledger.reserve(job,'c1','s','mock-style-v1',1,100,policy(),Limits())
        with pytest.raises(NeedsInput) as err:ledger.settle(job,'c1',receipt)
        assert err.value.reason=='model_budget_unknown'
        with pytest.raises(NeedsInput):ledger.reserve(job,'c2','s','mock-style-v1',1,100,policy(),Limits())
        assert a.store.counters(job)['model_requests']==1
        ledger.settle(job,'c1',usage(),manual=True)
        ledger.reserve(job,'c2','s','mock-style-v1',1,100,policy(),Limits())
        assert a.store.counters(job)['model_requests']==2
    finally:a.close()


def test_excess_actual_cost_is_committed_then_stops_and_increase_never_resets_usage(tmp_path):
    a,job,ledger=make_job(tmp_path)
    try:
        ledger.reserve(job,'c','s','mock-style-v1',1,100,policy(),Limits())
        with pytest.raises(NeedsInput) as err:ledger.settle(job,'c',usage(cost='21',billing_unit='CNY'))
        assert err.value.reason=='model_budget_exceeded'
        account=next(r for r in ledger.snapshot(job)['accounts'] if r['kind']=='amount')
        assert account['used']==21_000_000_000 and account['reserved']==0
        with pytest.raises(NeedsInput) as stopped:ledger.reserve(job,'next','s','mock-style-v1',1,100,policy(),Limits())
        assert stopped.value.reason=='model_budget_exceeded'
        ledger.increase(job,'run',{'input_tokens':10_000_000,'output_tokens':1_000_000,'amount':'30'})
        assert next(r for r in ledger.snapshot(job)['accounts'] if r['kind']=='amount')['used']==account['used']
        ledger.reserve(job,'next','s','mock-style-v1',1,100,policy(),Limits())
    finally:a.close()


def test_explicit_unknown_usage_continuation_retains_reservations_across_restart_and_still_caps_budget(tmp_path):
    cap={'input_tokens':200000,'output_tokens':1000,'amount':'1'}
    budget=policy(run=cap,task=cap,batch=cap)
    a,job,ledger=make_job(tmp_path)
    ledger.reserve(job,'uncertain','observe','mock-style-v1',1,100,budget,Limits())
    with pytest.raises(AgentError):ledger.allow_unknown(job,'uncertain','User chose to continue')
    with pytest.raises(NeedsInput):ledger.settle(job,'uncertain',{})
    before=ledger.snapshot(job)['accounts']
    ledger.allow_unknown(job,'uncertain','User chose to continue')
    ledger.allow_unknown(job,'uncertain','User chose to continue')
    assert ledger.snapshot(job)['accounts']==before
    a.close();store=Store(tmp_path)
    try:
        ledger=ModelLedger(store);ledger.reserve(job,'next','observe','mock-style-v1',1,100,budget,Limits())
        snap=ledger.snapshot(job)
        assert snap['calls'][0]['status']=='unknown' and snap['calls'][0]['receipt'] is None
        assert snap['calls'][0]['continuation']['reservation_retained']
        with pytest.raises(NeedsInput):ledger.reserve(job,'too-many','observe','mock-style-v1',1,100,budget,Limits())
        assert store.counters(job)['model_requests']==2
        ledger.settle(job,'uncertain',usage(),manual=True)
        assert ledger.snapshot(job)['calls'][0]['status']=='settled'
    finally:store.close()


def test_budget_denial_is_atomic_and_cache_hit_is_free(tmp_path):
    from visual_style_agent.adapters import Tools
    from visual_style_agent.pi_runtime import PiRuntime
    config=AgentConfig(model_budget=policy())
    a,job,ledger=make_job(tmp_path,config)
    runtime=PiRuntime(a.store,job,config,PROJECT,Tools(a.store,job,config))
    try:
        payload={'candidates':[{'id':'chosen'}]}
        runtime.run('choose','choose',payload)
        before=ledger.snapshot(job);counts=a.store.counters(job)
        assert len(before['calls'])==2 and all(c['status']=='settled' for c in before['calls'])
        runtime.run('choose','choose',payload)
        assert ledger.snapshot(job)==before and a.store.counters(job)==counts
        with pytest.raises(NeedsInput):ledger.reserve(job,'big','s','mock-style-v1',100001,100,policy(),Limits())
        assert ledger.snapshot(job)==before and a.store.counters(job)==counts
    finally:runtime.close();a.close()


def test_learning_approval_changes_reject_are_separate_and_hash_bound(tmp_path):
    a=Agent(tmp_path/'data',PROJECT)
    try:
        job=a.create(AgentConfig(learning_only=True,limits=Limits(image_calls=0)))
        result=a.run(job);review=result['learning_reviews'][-1]
        with pytest.raises(AgentError):a.decide(job,review['id'],{'action':'approve','hash':review['hash']})
        with pytest.raises(AgentError):a.decide_learning(job,review['id'],{'action':'approve','hash':'stale'})
        with pytest.raises(AgentError):a.decide_learning(job,review['id'],{'action':'changes','hash':review['hash']})
        counts=result['usage'];assert a.run(job,resume={'action':'approve','hash':review['hash']})['usage']==counts
        decision={'action':'changes','hash':review['hash'],'feedback':'Explain lighting exceptions and missing detail evidence'}
        changed=a.decide_learning(job,review['id'],decision)
        new=changed['learning_reviews'][-1]
        assert changed['reason']=='learning_review' and changed['rounds']==5
        assert new['id']!=review['id'] and new['hash']!=review['hash']
        assert new['snapshot']['artifact']['sha256']!=review['snapshot']['artifact']['sha256']
        # Repeated old decision is idempotent and cannot affect the new review.
        usage_before=changed['usage'];assert a.decide_learning(job,review['id'],decision)['usage']==usage_before
        with pytest.raises(AgentError):a.decide_learning(job,review['id'],{'action':'approve','hash':review['hash']})
        accepted={'action':'approve','hash':new['hash']};done=a.decide_learning(job,new['id'],accepted)
        assert done['status']=='completed' and len(done['accepted_learning'])==1 and not done['review']
        assert not done['external_operations'] and done['usage'].get('image_calls',0)==0
        assert a.decide_learning(job,new['id'],accepted)['status']=='completed'
    finally:a.close()
    b=Agent(tmp_path/'reject',PROJECT)
    try:
        job=b.create(AgentConfig(learning_only=True,limits=Limits(image_calls=0)))
        row=b.run(job)['learning_reviews'][0]
        result=b.decide_learning(job,row['id'],{'action':'reject','hash':row['hash']})
        assert result['status']=='cancelled' and not result['accepted_learning']
    finally:b.close()


def test_model_budget_shared_scope_and_unknown_run_do_not_block_other_brands(tmp_path):
    from test_queue import submit
    from visual_style_agent.scheduler import Scheduler
    from visual_style_agent.worker import Worker
    q=Scheduler(tmp_path/'data');worker=Worker(q.store.root)
    try:
        batch=submit(q,['mock://catalog/A/shoes/a','mock://catalog/B/shoes/b'],config={'learning_only':True,'limits':{'image_calls':0},'model_budget':policy().model_dump()})
        a,b=batch['runs']
        # Materialize A and leave an uncertain charged call as if its worker crashed.
        agent=Agent(q.store.root,PROJECT)
        try:
            claimed=q.claim('fixture');worker.materialize(agent,claimed)
            ledger=ModelLedger(agent.store);ledger.reserve(a['id'],'uncertain','seed-observe','mock-style-v1',1,4096,policy(),Limits())
            agent.store.status(a['id'],'waiting_input','model_budget_unknown')
            q.finish(a['id'],'fixture',claimed['token'],agent.summary(a['id']))
        finally:agent.close()
        result=worker.once()
        assert result['id']==b['id'] and result['reason']=='learning_review'
        assert q.run(a['id'])['reason']=='model_budget_unknown'
        assert q.store.db.execute('SELECT COUNT(*) FROM leases').fetchone()[0]==0
        accounts=ModelLedger(q.store).snapshot(b['id'])['accounts']
        batch_in=next(r for r in accounts if r['scope']=='batch' and r['kind']=='input_tokens')
        assert batch_in['reserved']==policy().per_request_input_tokens and batch_in['used']>0
        task_in=next(r for r in accounts if r['scope']=='task' and r['kind']=='input_tokens')
        assert task_in['reserved']==0 and task_in['used']>0
    finally:worker.close();q.close()


@pytest.mark.parametrize('action',['approve','changes'])
def test_managed_learning_decision_recovers_after_commit_before_checkpoint(tmp_path,monkeypatch,action):
    from test_queue import submit
    from visual_style_agent.scheduler import Scheduler
    from visual_style_agent.worker import Worker
    import visual_style_agent.learning_review as review_module
    q=Scheduler(tmp_path/'data');worker=Worker(q.store.root)
    try:
        batch=submit(q,['mock://catalog/A/shoes/a'],config={'learning_only':True,'limits':{'image_calls':0}})
        run=worker.once();row=q.store.records(run['id'],'learning_reviews')[0]
        decision={'action':action,'hash':row['hash']}
        if action=='changes':decision['feedback']='Clarify evidence exceptions'
        q.enqueue(run['id'],'learning_decision',{'review_id':row['id'],'decision':decision})
        original=review_module.commit_decision
        def crash(*args):
            original(*args)
            from visual_style_agent.domain import LeaseLost
            raise LeaseLost('fixture crash after learning commit')
        monkeypatch.setattr(review_module,'commit_decision',crash)
        assert worker.once()['status']=='lease_lost'
        monkeypatch.setattr(review_module,'commit_decision',original)
        with q.store.db:q.store.db.execute('UPDATE runs SET lease_until=0 WHERE id=?',(run['id'],))
        q.recover();done=worker.once()
        assert done['status']==('completed' if action=='approve' else 'waiting_input')
        assert len(q.store.records(run['id'],'accepted_learning'))==(1 if action=='approve' else 0)
        if action=='changes':assert len(q.store.records(run['id'],'learning_reviews'))==2
        assert len(q.store.records(run['id'],'learning_decisions'))==1
    finally:worker.close();q.close()


def test_learning_http_action_is_versioned_idempotent_and_visible_in_event_feed(tmp_path):
    from test_queue import submit
    from visual_style_agent.service import Service,ServiceError
    from visual_style_agent.worker import Worker
    service=Service(tmp_path/'data');worker=Worker(service.store.root)
    try:
        submit(service.scheduler,['mock://catalog/A/shoes/a'],config={'learning_only':True,'limits':{'image_calls':0}})
        run=worker.once();view=service.run(run['id']);review=view['learning_reviews'][0]
        assert service.pending()[0]['actions']==['inspect_learning_package','approve_learning','request_learning_changes','reject_learning','cancel']
        url=f"/v1/runs/{run['id']}/learning-reviews/{review['id']}/decision"
        with pytest.raises(ServiceError) as missing:service.write(url,{'action':'approve','hash':review['hash']},'no-version')
        assert missing.value.status==428
        body={'action':'changes','hash':review['hash'],'feedback':'Add clear missing-dimension notes'}
        first=service.write(url,body,'learning-changes',view['version'])
        assert first[0]==202 and service.write(url,body,'learning-changes',view['version'])==first
        result=worker.once();assert result['reason']=='learning_review'
        changed=service.run(run['id']);new=changed['learning_reviews'][-1]
        with pytest.raises(ServiceError):service.write(url,{'action':'approve','hash':review['hash']},'stale',changed['version'])
        url2=f"/v1/runs/{run['id']}/learning-reviews/{new['id']}/decision"
        service.write(url2,{'action':'approve','hash':new['hash']},'accept-new',changed['version'])
        assert worker.once()['status']=='completed'
        events=service.events(limit=1000)['events']
        assert any(e['kind']=='learning_reviews' for e in events)
        assert any(e['kind']=='accepted_learning' for e in events)
    finally:worker.close();service.close()


def test_shared_batch_token_budget_is_atomic_between_two_process_connections(tmp_path):
    from test_queue import submit
    from visual_style_agent.scheduler import Scheduler
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    q=Scheduler(tmp_path/'data')
    caps={'input_tokens':100000,'output_tokens':100000,'amount':'20'}
    p=policy(batch=caps);barrier=Barrier(2)
    try:
        batch=submit(q,['mock://catalog/A/shoes/a','mock://catalog/B/shoes/b'])
        def compete(run):
            store=Store(q.store.root)
            try:
                barrier.wait(timeout=5)
                try:ModelLedger(store).reserve(run['id'],'c','s','mock-style-v1',1,100,p,Limits());return 'granted'
                except NeedsInput:return 'denied'
            finally:store.close()
        with ThreadPoolExecutor(max_workers=2) as pool:results=list(pool.map(compete,batch['runs']))
        assert sorted(results)==['denied','granted']
        account=q.store.db.execute("SELECT * FROM model_budget_accounts WHERE scope='batch' AND id=? AND kind='input_tokens'",(batch['id'],)).fetchone()
        assert account['reserved']==100000
        assert q.store.db.execute('SELECT COUNT(*) FROM model_calls').fetchone()[0]==1
        assert q.store.db.execute("SELECT SUM(used) FROM counters WHERE kind='model_requests'").fetchone()[0]==1
    finally:q.close()


def test_builtin_live_relay_needs_explicit_prices_and_limits_before_starting_node(tmp_path,monkeypatch):
    from visual_style_agent.adapters import Tools
    from visual_style_agent.pi_runtime import PiRuntime
    config=AgentConfig(execution='custom',learning_only=True,image_adapter='disabled',limits=Limits(image_calls=0),
        provider_module=str(PROJECT/'services/pi-runner/providers/relay-chat.mjs'),model_id='glm-5.3')
    a,job,_=make_job(tmp_path,config);runtime=PiRuntime(a.store,job,config,PROJECT,Tools(a.store,job,config))
    monkeypatch.setenv('VSA_RELAY_LIVE_ENABLED','1')
    monkeypatch.setattr(runtime,'start',lambda:pytest.fail('Unbudgeted live request started Node'))
    try:
        with pytest.raises(NeedsInput) as denied:runtime.run('choose','choose',{'candidates':[{'id':'one'}]})
        assert denied.value.reason=='model_budget_unknown' and a.store.counters(job)=={}
    finally:runtime.close();a.close()


def test_cancelled_managed_model_call_can_be_reconciled_without_restarting_execution(tmp_path):
    from test_queue import submit
    from visual_style_agent.scheduler import Scheduler
    from visual_style_agent.worker import Worker
    q=Scheduler(tmp_path/'data');worker=Worker(q.store.root);agent=Agent(q.store.root,PROJECT)
    try:
        submit(q,['mock://catalog/A/shoes/a'],config={'learning_only':True,'limits':{'image_calls':0}})
        run=q.claim('fixture');worker.materialize(agent,run)
        ledger=ModelLedger(agent.store);ledger.reserve(run['id'],'uncertain','s','mock-style-v1',1,100,policy(),Limits())
        agent.store.status(run['id'],'waiting_input','model_budget_unknown')
        q.finish(run['id'],'fixture',run['token'],agent.summary(run['id']));q.cancel(run['id'])
        q.enqueue(run['id'],'model_budget',{'call_id':'uncertain','receipt':usage()})
        done=worker.once()
        assert done['status']=='cancelled'
        state=ledger.snapshot(run['id']);assert state['calls'][0]['status']=='settled'
        assert all(a['reserved']==0 for a in state['accounts'])
        assert agent.store.counters(run['id'])['model_requests']==1
    finally:agent.close();worker.close();q.close()


def test_learning_cli_review_and_decision_are_usable_in_fresh_processes(tmp_path):
    import subprocess
    config=tmp_path/'config.json';config.write_text(AgentConfig(learning_only=True,limits=Limits(image_calls=0)).model_dump_json())
    root=tmp_path/'data'
    def cli(*args):
        result=subprocess.run([str(PROJECT/'agent'),'--data-dir',str(root),*args],cwd=PROJECT,capture_output=True,text=True,timeout=20)
        assert result.returncode==0,result.stdout+result.stderr
        return json.loads(result.stdout)
    created=cli('create','--config',str(config),'--job-id','learning-cli')
    cli('run',created['job']);row=cli('review',created['job'])
    assert row['id']=='learning-review-1' and row['snapshot']['artifact']['revision']==1
    result=cli('learning-decision',created['job'],'--review',row['id'],'--hash',row['hash'],'--action','approve')
    assert result['status']=='completed' and len(result['accepted_learning'])==1


@pytest.mark.parametrize('refresh',[False,True])
@pytest.mark.parametrize('presentation_version',[1,2])
def test_portable_multi_image_package_can_be_revised_without_original_dataset(tmp_path,monkeypatch,refresh,presentation_version):
    install_collection(monkeypatch)
    a=Agent(tmp_path/'source',PROJECT)
    config=AgentConfig(learning_only=True,learning_images=True,presentation_learning_version=presentation_version,limits=Limits(image_calls=0))
    try:
        job=a.create(config);source=a.run(job)['waiting']['artifact']
        portable=tmp_path/'portable.skill';portable.write_bytes(Path(source['archive']).read_bytes())
    finally:a.close()
    import shutil
    shutil.rmtree(tmp_path/'source')
    b=Agent(tmp_path/'destination',PROJECT)
    try:
        job=b.create(config,skill_archive=str(portable),skill_hash=file_hash(portable))
        review=b.run(job)['learning_reviews'][0]
        decision={'action':'changes','hash':review['hash'],'feedback':'Explain the image evidence more clearly'}
        if refresh:
            decision['refresh_observations']=True
            from visual_style_agent.pi_runtime import PiRuntime
            original=PiRuntime.run;seen=[]
            def pause_second(runtime,key,task,payload):
                if key.startswith('learning-reobserve-'):
                    seen.append(key)
                    if len(seen)==2:raise NeedsInput('fixture_pause','Pause after one durable refreshed observation')
                return original(runtime,key,task,payload)
            monkeypatch.setattr(PiRuntime,'run',pause_second)
        changed=b.decide_learning(job,review['id'],decision)
        if refresh:
            assert changed['reason']=='fixture_pause' and changed['usage']['model_requests']==(2 if presentation_version==1 else 1)
            monkeypatch.setattr(PiRuntime,'run',original)
            b.close();b=Agent(tmp_path/'destination',PROJECT)
            changed=b.run(job)
        new=changed['waiting']['artifact'];loaded=load_skill(new)
        assert loaded['revision']==2 and len(loaded['learning_evidence']['visual_inputs'])==6
        assert len(b.store.records(job,'visual_inputs'))==6
        assert changed['usage']['model_requests']==(6*(2 if presentation_version==1 else 1)+3 if refresh else 3)
        assert loaded['presentation']['version']==presentation_version
        revision=loaded['learning_evidence']['revisions'][-1]
        assert revision['revision']==2 and revision['refreshed'] is refresh and len(revision['observations'])==6
        # A repeated decision or resume cannot repeat refreshed observations or paid stages.
        assert b.decide_learning(job,review['id'],decision)['usage']==changed['usage']
        assert b.run(job)['usage']==changed['usage']
        if refresh:
            import hashlib
            with zipfile.ZipFile(new['archive']) as z:files={name:z.read(name) for name in z.namelist()}
            rows=json.loads(files['evidence/revisions.json']);rows[0]['observations'][0]['image_evidence'][0]['asset_ids']=['invented:1']
            files['evidence/revisions.json']=canonical(rows).encode();manifest=json.loads(files['manifest.json'])
            manifest['files']['evidence/revisions.json']=hashlib.sha256(files['evidence/revisions.json']).hexdigest()
            files['manifest.json']=canonical(manifest).encode();bad=tmp_path/'bad-revision.skill'
            with zipfile.ZipFile(bad,'w') as z:
                for name,data in files.items():z.writestr(name,data)
            with pytest.raises(AgentError,match='evidence'):load_skill({'archive':str(bad),'sha256':file_hash(bad)})
    finally:b.close()


@pytest.mark.parametrize('changes',[
    {'action':'approve','refresh_observations':True},
    {'action':'changes','refresh_observations':'yes','feedback':'Reinspect'},
    {'action':'changes','refresh_observations':True,'feedback':'Reinspect'},
])
def test_invalid_refresh_or_missing_frozen_evidence_never_starts_a_model(tmp_path,changes):
    a=Agent(tmp_path/'data',PROJECT)
    try:
        job=a.create(AgentConfig(learning_only=True,limits=Limits(image_calls=0)))
        before=a.run(job);row=before['learning_reviews'][0]
        with pytest.raises(AgentError):a.decide_learning(job,row['id'],{'hash':row['hash'],**changes})
        assert a.summary(job)['usage']==before['usage'] and row['status']=='pending'
    finally:a.close()


@pytest.mark.parametrize('outcome',['corrected','still_invalid','budget_denied'])
def test_observation_validation_correction_is_bounded_billed_and_receives_pixels(tmp_path,monkeypatch,outcome):
    from test_closure import provider_file
    from visual_style_agent.adapters import MockPlatform,Tools
    from visual_style_agent.pi_runtime import PiRuntime
    install_collection(monkeypatch)
    provider=provider_file(tmp_path,'''
const envelope=JSON.parse(context.messages.find(m=>m.role==='user').content.find(p=>p.type==='text').text);
const pixels=context.messages.flatMap(m=>m.content).filter(p=>p.type==='image');
if(pixels.length!==4)throw Error('Missing actual frozen images');
const ids=payload.visual_inputs.images.map(r=>r.asset_id),fix=envelope.validation_feedback;
if(fix&&(!fix.error.includes('asset inventory')||!fix.previous_result))throw Error('Missing local validator feedback');
const result={product_id:payload.product.id,facts:['Fixture visible seam'],is_mock:false,
 asset_ids:fix&&CORRECT?[ids[0]]:ids,image_evidence:[{fact_index:0,asset_ids:[ids[0]]}],
 presentation:ids.map(asset_id=>({asset_id,frame_type:'other',garments:[],models:[],labels:[],
 uncertain:['This pixel-transfer fixture does not measure presentation']}))};
'''.replace('CORRECT','false' if outcome=='still_invalid' else 'true'))
    provider.write_text(provider.read_text().replace("const s=new EventStream", "m.relay_usage={model:'mock-style-v1',prompt_tokens:50,completion_tokens:10,cost:'0.001',billing_unit:'CNY'};\n  const s=new EventStream"))
    config=AgentConfig(execution='custom',provider_module=str(provider),image_adapter='disabled',learning_only=True,
        learning_images=True,presentation_learning_version=1,model_budget=policy(per_image_input_tokens=16384),limits=Limits(image_calls=0,model_requests=1 if outcome=='budget_denied' else 2,stage_requests=2))
    a=Agent(tmp_path/'data',PROJECT);job=a.create(config)
    product=MockPlatform(tmp_path/'assets').collect('seed');runtime=PiRuntime(a.store,job,config,PROJECT,Tools(a.store,job,config))
    try:
        if outcome=='corrected':
            result=runtime.run('observe','observe',{'product':product})
            assert result['asset_ids']==['seed:1']
            assert runtime.run('observe','observe',{'product':product})==result
        else:
            with pytest.raises((AgentError,NeedsInput)):runtime.run('observe','observe',{'product':product})
            assert a.store.db.execute('SELECT status FROM stages WHERE key=?',('observe',)).fetchone()[0]!='succeeded'
        calls=ModelLedger(a.store).snapshot(job)['calls']
        assert len(calls)==(1 if outcome=='budget_denied' else 2)
        assert all(c['status']=='settled' and c['receipt']['cost']=='0.001' for c in calls)
        assert a.store.counters(job)['model_requests']==len(calls)
        if outcome=='budget_denied':
            assert a.store.get(job,'model_validation_feedback','observe')['status']=='pending'
            runtime.close()
            config=config.model_copy(update={'limits':Limits(image_calls=0,model_requests=2,stage_requests=2)})
            runtime=PiRuntime(a.store,job,config,PROJECT,Tools(a.store,job,config))
            assert runtime.run('observe','observe',{'product':product})['asset_ids']==['seed:1']
            assert a.store.counters(job)['model_requests']==2
            assert a.store.get(job,'model_validation_feedback','observe')['status']=='resolved'
    finally:runtime.close();a.close()


def test_style_revision_repairs_unknown_product_ids_before_cache_with_reasoning_token_reservation(tmp_path):
    from test_closure import provider_file
    from visual_style_agent.adapters import Tools
    from visual_style_agent.pi_runtime import PiRuntime
    style={'rules':[{'id':'r','layer':'brand_visual','dimension':'layout','instruction':'Fixture clean layout','evidence':['seed'],'exceptions':[]}],
        'support_products':['seed'],'validation_status':'unvalidated','is_mock':False,
        'missing_dimensions':['product','lighting','detail','outfit'],'missing_layers':['category','task_recipe']}
    provider=provider_file(tmp_path,'''
const envelope=JSON.parse(context.messages.find(m=>m.role==='user').content.find(p=>p.type==='text').text);
const result=structuredClone(payload.style);
if(!envelope.validation_feedback)result.rules[0].evidence=['typo-seed'];
else if(!envelope.validation_feedback.error.includes('evidence'))throw Error('Missing exact validation feedback');
''')
    provider.write_text(provider.read_text().replace('const s=new EventStream',"m.relay_usage={model:'mock-style-v1',prompt_tokens:50,completion_tokens:5000,cost:'0.01',billing_unit:'CNY'};\n  const s=new EventStream"))
    config=AgentConfig(execution='custom',provider_module=str(provider),image_adapter='disabled',learning_only=True,
        model_budget=policy(per_request_output_tokens=6000),limits=Limits(image_calls=0,model_requests=2,stage_requests=2))
    a=Agent(tmp_path/'data',PROJECT);job=a.create(config);runtime=PiRuntime(a.store,job,config,PROJECT,Tools(a.store,job,config))
    try:
        assert runtime.run('revise','synthesize',{'style':style})==style
        assert runtime.run('revise','synthesize',{'style':style})==style
        calls=ModelLedger(a.store).snapshot(job)['calls']
        assert len(calls)==2 and all(c['status']=='settled' and c['reservation']['reserved']['output_tokens']==6000 for c in calls)
        assert all(c['receipt']['completion_tokens']==5000 for c in calls)
        assert a.store.get(job,'model_validation_feedback','revise')['status']=='resolved'
    finally:runtime.close();a.close()


def test_schema3_cannot_claim_multi_image_evidence_with_an_empty_inventory(tmp_path):
    import hashlib
    a=Agent(tmp_path/'data',PROJECT)
    try:
        job=a.create(AgentConfig(learning_only=True,limits=Limits(image_calls=0)))
        artifact=a.run(job)['waiting']['artifact']
        with zipfile.ZipFile(artifact['archive']) as z:files={name:z.read(name) for name in z.namelist()}
        manifest=json.loads(files['manifest.json']);manifest['schema_version']=3
        files['evidence/visual-inputs.json']=b'{}';manifest['files']['evidence/visual-inputs.json']=hashlib.sha256(b'{}').hexdigest()
        files['manifest.json']=canonical(manifest).encode();path=tmp_path/'empty-multiview.skill'
        with zipfile.ZipFile(path,'w') as z:
            for name,data in files.items():z.writestr(name,data)
        with pytest.raises(AgentError,match='cover every'):load_skill({'archive':str(path),'sha256':file_hash(path)})
    finally:a.close()


def test_learning_review_display_orders_versions_numerically_after_nine_revisions(tmp_path):
    a=Agent(tmp_path/'data',PROJECT)
    try:
        job=a.create(AgentConfig(learning_only=True,limits=Limits(image_calls=0)))
        result=a.run(job)
        for revision in range(1,11):
            row=result['learning_reviews'][-1]
            assert row['id']==f'learning-review-{revision}'
            result=a.decide_learning(job,row['id'],{'action':'changes','hash':row['hash'],'feedback':f'Clarify version {revision} evidence limitations'})
        assert result['learning_reviews'][-1]['id']=='learning-review-11'
        assert [row['snapshot']['artifact']['revision'] for row in result['learning_reviews']]==list(range(1,12))
    finally:a.close()


def test_legacy_single_image_cache_keeps_its_original_downstream_input_hash(tmp_path):
    from visual_style_agent.adapters import MockPlatform,Tools
    from visual_style_agent.pi_runtime import PiRuntime
    config=AgentConfig();a,job,_=make_job(tmp_path,config)
    runtime=PiRuntime(a.store,job,config,PROJECT,Tools(a.store,job,config))
    try:
        product=MockPlatform(tmp_path/'images').collect('seed')
        old={'product_id':'seed','facts':['Legacy cached observation'],'asset_ids':['seed'],'is_mock':True}
        style=runtime.run('old-initialize','initialize',{'observation':old})
        identity={'task':'observe','payload':{'product':product},'model':config.model_id,'provider':None,'execution':'mock','workflow_version':4}
        a.store.stage_started(job,'old-observe',digest(identity),'observe');a.store.stage_done(job,'old-observe',old)
        before=a.store.counters(job)
        observation=runtime.run('old-observe','observe',{'product':product})
        assert observation==old
        assert runtime.run('old-initialize','initialize',{'observation':observation})==style
        assert a.store.counters(job)==before
    finally:runtime.close();a.close()


@pytest.mark.parametrize('managed',[False,True])
def test_previous_learning_exit_upgrades_to_hash_bound_review_without_model_calls(tmp_path,managed):
    import sqlite3
    from langgraph.checkpoint.sqlite import SqliteSaver
    from langgraph.graph import StateGraph,START,END
    from langgraph.types import interrupt
    a=Agent(tmp_path/'data',PROJECT)
    queue=worker=None
    try:
        if managed:
            from visual_style_agent.scheduler import Scheduler
            from visual_style_agent.worker import Worker
            from test_queue import submit
            queue=Scheduler(a.root);worker=Worker(a.root)
            submit(queue,['mock://catalog/A/shoes/a'],config={'learning_only':True,'limits':{'image_calls':0}})
            job=worker.once()['id'];first=a.summary(job)
        else:
            job=a.create(AgentConfig(learning_only=True,limits=Limits(image_calls=0)))
            first=a.run(job)
        artifact=first['waiting']['artifact'];before=first['usage']
        # Recreate the pre-upgrade V4 checkpoint, whose interrupt had no review ID or human decision route.
        with sqlite3.connect(a.root/'checkpoints.sqlite',check_same_thread=False) as connection:
            saver=SqliteSaver(connection);saver.delete_thread(job)
            def old_exit(state):interrupt({'reason':'learning_review','artifact':state['artifact']});return state
            graph=StateGraph(dict);graph.add_node('learning_review',old_exit);graph.add_edge(START,'learning_review');graph.add_edge('learning_review',END)
            graph.compile(checkpointer=saver).invoke({'job':job,'artifact':artifact,'skill_revision':1},config={'configurable':{'thread_id':job}})
        with a.store.db:a.store.db.execute("DELETE FROM records WHERE job=? AND kind IN ('learning_reviews','learning_deliveries')",(job,))
        a.store.put(job,'waiting','current',{'reason':'learning_review','artifact':artifact})
        if managed:queue.enqueue(job,'resume');worker.once();upgraded=a.summary(job)
        else:upgraded=a.run(job)
        assert upgraded['waiting']['review_id']=='learning-review-1' and upgraded['usage']==before
        row=upgraded['learning_reviews'][0]
        decided=a.decide_learning(job,row['id'],{'action':'approve','hash':row['hash']})
        if managed:decided=worker.once()
        assert decided['status']=='completed'
    finally:
        if worker:worker.close()
        if queue:queue.close()
        a.close()
