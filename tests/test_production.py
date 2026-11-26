import json
import socket
import subprocess
import zipfile
from pathlib import Path

import pytest
from PIL import Image

from visual_style_agent.domain import AgentConfig,AgentError,ImageCost,NeedsInput
from visual_style_agent.engine import Agent
from visual_style_agent.production import production_preflight,production_request
from visual_style_agent.delivery import delivery_summary,export_delivery,compare_deliveries
from visual_style_agent.links import Ingress,LinkWorker
from visual_style_agent.scheduler import Scheduler
from visual_style_agent.worker import Worker
from visual_style_agent.storage import file_hash,digest
from test_v4_learning import install_collection,policy

PROJECT=Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def no_external_network(monkeypatch):
    monkeypatch.setattr(socket,'getaddrinfo',lambda *a,**k:pytest.fail('Production tests cannot access external DNS'))


def start(queue,config=None):
    request=production_request('mock://catalog/Alpha/shoes/seed',config or AgentConfig())
    batch=Ingress(queue.store).submit(request)
    links=LinkWorker(queue.store.root)
    try:links.drain(mock_only=True)
    finally:links.close()
    return queue.batch(batch)['runs'][0]['id']


def own_target(path,color='#dc781c'):
    Image.new('RGB',(220,220),color).save(path)
    return str(path)


def test_store_skill_name_and_standard_reject_ambiguous_files(monkeypatch):
    import sys
    from visual_style_agent.codex_skill import store_entry,store_skill_name
    from visual_style_agent.skill_standard import packaged_files,validate_skill

    assert store_skill_name('雪中飞')=='xuezhongfei-meigong'
    assert store_skill_name('Sweet Home')=='sweet-home-meigong'
    assert store_skill_name('雪中飞',override='own-store')=='own-store'
    monkeypatch.setitem(sys.modules,'pypinyin',None)
    assert len(store_skill_name('雪中飞').removeprefix('store-').removesuffix('-meigong'))==8
    with pytest.raises(AgentError,match='consecutive hyphens'):
        validate_skill({'SKILL.md':store_entry({'name':'test--skill','description':'Example'},'Body')},'test--skill')
    with pytest.raises(AgentError,match='angle brackets'):
        validate_skill({'SKILL.md':store_entry({'name':'test-skill','description':'<draft>'},'Body')},'test-skill')
    assert dict(packaged_files({'evals/evals.json':b'1','scripts/evals/local.py':b'2',
        'scripts/__pycache__/local.pyc':b'3'}))=={'scripts/evals/local.py':b'2'}


def test_v2_link_only_preflight_start_and_final_skill_review(tmp_path):
    from visual_style_agent.service import Service
    service=Service(tmp_path/'data');worker=Worker(service.store.root);links=LinkWorker(service.store.root)
    try:
        config={'production_workflow_version':2,'width':128,'height':128}
        _,batch=service.write('/v1/productions',{'config':config,'url':['https://item.invalid/1','mock://catalog/Alpha/shoes/seed']},'new-v2')
        assert not batch['runs']
        assert worker.once() is None
        links.drain(mock_only=False)
        batch=service.batch(batch['id']);run_id=batch['runs'][0]['id']
        assert [item['status'] for item in batch['items']]==['invalid','grouped']
        run=service.run(run_id)
        assert run['reason']=='production_start' and run['production_start']=={'mode':'A','products':6,'total_tokens':2_000_000,'max_redo_rounds':2,'estimate':None}
        assert worker.once() is None
        service.write(f'/v1/runs/{run_id}/production-start',{},'approve-start',run['version'])
        assert worker.once()['reason']=='learning_review'
        run=service.run(run_id);first=run['learning_reviews'][0]
        service.write(f"/v1/runs/{run_id}/learning-reviews/{first['id']}/decision",
            {'action':'changes','hash':first['hash'],'feedback':'明确保留目标商品的原始颜色。'},'adjust-skill',run['version'])
        assert worker.once()['reason']=='learning_review'
        run=service.run(run_id);review=run['learning_reviews'][-1]
        assert review['snapshot']['artifact']['revision']==2 and review['id']!=first['id']
        service.write(f"/v1/runs/{run_id}/learning-reviews/{review['id']}/decision",{'action':'approve','hash':review['hash']},'approve-skill',run['version'])
        assert worker.once()['status']=='completed'
        run=service.run(run_id)
        assert run['accepted_learning'][0]['sha256']==review['snapshot']['artifact']['sha256']
        packaged=next(asset for asset in run['store_skill_exports'] if asset['source_artifact_sha256']==review['snapshot']['artifact']['sha256'])
        candidate=review['snapshot']['store_skill']
        assert packaged['candidate_sha256']==candidate['sha256']
        assert packaged['sha256']!=candidate['sha256'] and packaged['accepted'] and packaged['version']==2
        assert packaged['name']=='alpha-meigong'
        from visual_style_agent.codex_skill import export_store_skill
        from visual_style_agent.skill_standard import validate_skill
        timestamp=Path(candidate['archive']).stat().st_mtime_ns
        assert export_store_skill(service.store,run_id,review['snapshot']['artifact'])==candidate
        assert Path(candidate['archive']).stat().st_mtime_ns==timestamp
        with zipfile.ZipFile(service.artifact(run_id,packaged['sha256'])) as archive:
            assert f"{packaged['name']}/SKILL.md" in archive.namelist()
            assert not any(Path(name).suffix in {'.png','.jpg'} for name in archive.namelist())
            files={name.split('/',1)[1]:archive.read(name) for name in archive.namelist()}
            assert 'scripts/check_missing_angles.py' in files and 'references/design-language.md' in files
            assert 'evals/evals.json' not in files and (Path(packaged['entry']).parent/'evals/evals.json').is_file()
            fields,_=validate_skill(files,packaged['name'])
            assert fields['metadata']['accepted'] is True
            assert '保留目标商品的原始颜色' in files['references/qa-feedback.md'].decode()
        assert run['usage'].get('image_calls',0)==0
        assert delivery_summary(service.store,run_id)['flow_complete']
        assert export_delivery(service.store,run_id)['sha256']==packaged['sha256']
        with pytest.raises(AgentError):service.scheduler.enqueue(run_id,'production_start')
    finally:links.close();worker.close();service.close()


def test_v2_target_is_frozen_with_the_validated_seed(tmp_path):
    queue=Scheduler(tmp_path/'data');links=LinkWorker(queue.store.root)
    try:
        config=AgentConfig(production_workflow_version=2,learning_images=True)
        source=own_target(tmp_path/'own.png')
        with pytest.raises(AgentError,match='category, colors and sizes'):
            production_request('mock://catalog/Alpha/shoes/seed',config,target=source)
        request=production_request('mock://catalog/Alpha/shoes/seed',config,target=source,
            product_info={'category':'下装','colors':['黑色'],'sizes':['M']})
        batch_id=Ingress(queue.store).submit(request)
        links.drain(mock_only=True)
        run_id=queue.batch(batch_id)['runs'][0]['id'];run=queue.run(run_id)
        assert not run['config']['require_learning_review'] and run['config']['image_set_version']==1
        queue.enqueue(run_id,'production_start')
        claimed=queue.claim()
        assert [item['role'] for item in claimed['snapshot']['items']]==['reference','target']
        assert claimed['snapshot']['items'][1]['value']!=source
    finally:links.close();queue.close()


@pytest.mark.parametrize('outside',[False,True])
def test_explicit_recipe_is_enforced_before_any_image_submission(tmp_path,monkeypatch,outside):
    from visual_style_agent.pi_runtime import PiRuntime
    original=PiRuntime.run
    def model(runtime,key,task,payload):
        result=original(runtime,key,task,payload)
        if task=='author':result['recipes'].append({'id':'restricted','rule_ids':['r1']})
        if task=='plan' and outside:result['rule_ids']=[r['id'] for r in payload['loaded']['style']['rules']]
        return result
    monkeypatch.setattr(PiRuntime,'run',model)
    a=Agent(tmp_path/'data',PROJECT)
    try:
        job=a.create(AgentConfig(width=128,height=128),target=own_target(tmp_path/'own.png'),request_extra={'recipe_id':'restricted'})
        if outside:
            with pytest.raises(AgentError,match='outside the selected recipe'):a.run(job)
            assert not a.store.records(job,'image_operations') and a.store.counters(job).get('image_calls',0)==0
        else:
            result=a.run(job)
            assert result['status']=='waiting_confirmation' and result['usage']['image_calls']==1
            run=a.store.records(job,'generation_runs')[0]
            assert run['recipe_id']=='restricted' and run['plan']['rule_ids']==['r1']
    finally:a.close()


@pytest.mark.parametrize('action',['approve','reject'])
def test_one_link_to_learning_review_own_target_generation_and_independent_image_decision(tmp_path,monkeypatch,action):
    install_collection(monkeypatch)
    from visual_style_agent.adapters import ScopedPlatform
    from test_v4_learning import collection
    original=ScopedPlatform.collect
    def collect(self,ident):
        product=original(self,ident);collection(product);return product
    monkeypatch.setattr(ScopedPlatform,'collect',collect)
    queue=Scheduler(tmp_path/'data');worker=Worker(queue.store.root);a=Agent(queue.store.root,PROJECT)
    config=AgentConfig(learning_images=True,model_budget=policy(per_request_input_tokens=500000),image_budget=ImageCost(model_id='mock-image',amount_per_operation='0.5'),width=128,height=128)
    try:
        job=start(queue,config);first=worker.once()
        assert first['id']==job and first['reason']=='learning_review' and first['usage'].get('image_calls',0)==0
        assert queue.run(job)['config']['require_learning_review']
        assert not delivery_summary(a.store,job)['flow_complete']
        learning=a.summary(job)['learning_reviews'][-1]
        a.decide_learning(job,learning['id'],{'action':'approve','hash':learning['hash']})
        waiting=worker.once();assert waiting['reason']=='target_input' and waiting['status']=='waiting_input'
        assert waiting['usage'].get('image_calls',0)==0
        a.provide_input(job,target=own_target(tmp_path/'own.png'));result=worker.once()
        assert result['status']=='waiting_confirmation' and result['usage']['image_calls']==1
        image=a.summary(job)['review'];assert image['bundle']['skill_hash']==learning['snapshot']['artifact']['sha256']
        report=delivery_summary(a.store,job)
        assert report['learning']['visual_input_count']==24 and len(report['generations'])==1 and report['is_mock']
        assert not report['flow_complete'] and all(call['status']=='settled' for call in report['costs']['calls'])
        image_calls=[c for c in report['costs']['calls'] if c['reservation'].get('kind')=='image_calls']
        assert len(image_calls)==1 and image_calls[0]['receipt']['cost']=='0'
        a.decide(job,image['id'],{'action':action,'hash':image['hash'],**({'scope':'generation'} if action=='approve' else {})})
        done=worker.once();assert done['status']==('completed' if action=='approve' else 'cancelled')
        report=delivery_summary(a.store,job);assert report['flow_complete']==(action=='approve')
        exported=export_delivery(a.store,job);assert export_delivery(a.store,job)==exported
        with zipfile.ZipFile(exported['archive']) as z:
            summary=json.loads(z.read('summary.json'));manifest=json.loads(z.read('manifest.json'))
            assert 'target.png' in z.namelist() and 'visual-style.skill' in z.namelist()
            assert len([n for n in z.namelist() if n.startswith('images/')])==1
            assert summary['is_mock'] and not summary['real_effects_validated']
            import hashlib
            assert all(hashlib.sha256(z.read(n)).hexdigest()==sha for n,sha in manifest['files'].items())
        output=Path(image['bundle']['outputs'][0]['path']);output.write_bytes(b'changed')
        with pytest.raises(AgentError):export_delivery(a.store,job)
    finally:a.close();worker.close();queue.close()


def test_learning_rejection_stops_full_production_before_any_image_call(tmp_path):
    a=Agent(tmp_path/'data',PROJECT)
    try:
        job=a.create(AgentConfig(require_learning_review=True))
        row=a.run(job)['learning_reviews'][0]
        done=a.decide_learning(job,row['id'],{'action':'reject','hash':row['hash']})
        assert done['status']=='cancelled' and not done['review'] and done['usage'].get('image_calls',0)==0
    finally:a.close()


def test_detail_and_crop_inputs_are_not_unseen_targets_even_after_png_reencoding(tmp_path,monkeypatch):
    install_collection(monkeypatch);a=Agent(tmp_path/'data',PROJECT)
    try:
        job=a.create(AgentConfig(learning_images=True,require_learning_review=True))
        row=a.run(job)['learning_reviews'][0]
        a.decide_learning(job,row['id'],{'action':'approve','hash':row['hash']})
        receipt=a.store.get(job,'visual_inputs','seed');source=a.root/'jobs'/job/'learning-inputs'/'seed'/receipt['images'][2]['preview']
        with Image.open(source) as image:image.convert('RGB').save(tmp_path/'copied-detail.png')
        refused=a.provide_input(job,target=str(tmp_path/'copied-detail.png'))
        assert refused['reason']=='target_is_learning_sample' and refused['usage'].get('image_calls',0)==0
        accepted=a.provide_input(job,target=own_target(tmp_path/'own.png'))
        assert accepted['status']=='waiting_confirmation'
    finally:a.close()


def test_production_preflight_redacts_secrets_and_rejects_live_start_before_platform_access(tmp_path):
    config=AgentConfig.model_validate_json((PROJECT/'config/glm-learning-offline.example.json').read_text())
    report=production_preflight(config,{'VSA_RELAY_API_KEY':'never-show-secret'})
    assert not report['ready'] and 'never-show-secret' not in json.dumps(report)
    assert 'image_budget.amount_per_operation' in report['missing'] and 'generation_enabled_config' in report['missing']
    with pytest.raises(AgentError,match='incomplete'):production_request('https://detail.tmall.com/item.htm?id=975520433749',config)
    with pytest.raises(AgentError,match='mock://'):production_request('https://detail.tmall.com/item.htm?id=975520433749',AgentConfig())


def test_new_tmall_browser_production_freezes_six_products_and_capped_media(monkeypatch):
    from visual_style_agent.domain import BrowserPacing

    monkeypatch.setattr('visual_style_agent.production.production_preflight',lambda config:{'ready':True})
    config=AgentConfig(execution='custom',production_workflow_version=2,reference_count=6,max_learning_products=7,
        provider_module='tests/fixtures/fake-provider.mjs',image_adapter='disabled',
        platform_adapter='visual_style_agent.tmall:TmallPlatform',platform_options={'max_images':120})
    frozen=production_request('https://detail.tmall.com/item.htm?id=975520433749',config)['config']
    assert frozen['reference_count']==5
    options=frozen['platform_options']
    assert options=={'media_scope':'full','max_images':60,'media_limit_policy':'verified_cap','discovery_scope':'same_store',
        'discovery_pages':2,'discovery_rank':'verified_sales','discovery_entry':'seed_click','pacing':BrowserPacing().model_dump()}
    assert config.reference_count==6 and config.platform_options=={'max_images':120}


def test_image_fee_reservation_and_async_usage_settle_once_without_extra_submission(tmp_path,monkeypatch):
    from test_async_images import FakeRelay,png
    from visual_style_agent.adapters import Tools
    from visual_style_agent.relay_images import RelayImages
    from visual_style_agent.model_budget import ModelLedger
    from test_closure import provider_file
    config=AgentConfig(execution='custom',provider_module=str(provider_file(tmp_path,'const result={};')),image_adapter='builtins:dict',
        allow_remote_assets=True,model_budget=policy(),image_budget=ImageCost(model_id='doubao-seedream-5-0-pro',amount_per_operation='0.2'))
    a=Agent(tmp_path/'data',PROJECT)
    class Client(FakeRelay):
        def send(self,*args,**kwargs):
            row=super().send(*args,**kwargs)
            if row.get('usage'):row['usage']['billing_unit']='CNY'
            return row
    try:
        job=a.create(config);tools=Tools(a.store,job,config);client=Client();tools.images=RelayImages({'allow_remote_assets':True},client)
        path=tmp_path/'input.png';path.write_bytes(png());a.store.put(job,'load_receipts','fixture',{'sha256':'fixed'})
        payload={'loaded_hash':'fixed','plan':{'prompt':'Offline','width':128,'height':128,'count':1},'target_asset':{'path':str(path),'sha256':file_hash(path)},'reference_images':[]}
        with pytest.raises(NeedsInput) as waiting:tools.generate('image-stage',payload)
        assert waiting.value.reason=='image_pending' and client.submissions()==1
        ledger=ModelLedger(a.store);before=ledger.snapshot(job)
        amount=next(r for r in before['accounts'] if r['kind']=='amount');assert amount['reserved']==200000000
        assert a.store.counters(job)['image_calls']==1
        with pytest.raises(NeedsInput):ledger.reserve(job,'blocked','text','mock-style-v1',1,100,policy(),config.limits)
        client.status='completed';operation=tools.reconcile('image-stage')
        assert operation['status']=='succeeded' and client.submissions()==1
        tools.generate('image-stage',payload)
        after=ledger.snapshot(job);assert after['calls'][0]['status']=='settled'
        amount=next(r for r in after['accounts'] if r['kind']=='amount');assert amount['used']==40000000 and amount['reserved']==0
        assert a.store.counters(job)['image_calls']==1
    finally:a.close()


def test_unknown_image_retry_requires_exact_operation_and_retains_original_unknown_charge(tmp_path):
    from test_async_images import FakeRelay,png
    from test_closure import provider_file
    from visual_style_agent.adapters import Tools
    from visual_style_agent.relay_images import RelayImages
    from visual_style_agent.model_budget import ModelLedger
    config=AgentConfig(execution='custom',provider_module=str(provider_file(tmp_path,'const result={};')),image_adapter='builtins:dict',
        allow_remote_assets=True,model_budget=policy(),image_budget=ImageCost(model_id='doubao-seedream-5-0-pro',amount_per_operation='0.2'))
    a=Agent(tmp_path/'data',PROJECT)
    try:
        job=a.create(config);tools=Tools(a.store,job,config);client=FakeRelay();client.fault='submit_lost'
        tools.images=RelayImages({'allow_remote_assets':True},client)
        path=tmp_path/'input.png';path.write_bytes(png());a.store.put(job,'load_receipts','fixture',{'sha256':'fixed'})
        payload={'loaded_hash':'fixed','plan':{'prompt':'Offline','width':128,'height':128,'count':1},'target_asset':{'path':str(path),'sha256':file_hash(path)},'reference_images':[]}
        with pytest.raises(NeedsInput):tools.generate('image-stage',payload)
        old=a.store.get(job,'image_operations','image-stage')
        with pytest.raises(AgentError):tools.reconcile('image-stage',retry_unknown='wrong',note='Explicit test approval')
        with pytest.raises(AgentError):tools.reconcile('image-stage',retry_unknown=old['operation_id'])
        for bad_note in [None,15,'x'*1001]:
            with pytest.raises(AgentError):tools.reconcile('image-stage',retry_unknown=old['operation_id'],note=bad_note)
        assert client.submissions()==1
        tools.reconcile('image-stage',retry_unknown=old['operation_id'],note='Explicit test approval for exactly one extra attempt')
        client.fault=None
        with pytest.raises(NeedsInput):tools.generate('image-stage',payload)
        current=a.store.get(job,'image_operations','image-stage')
        assert current['operation_id']!=old['operation_id'] and current['attempt']==1 and client.submissions()==2
        assert a.store.records(job,'image_operation_history')[0]['status']=='running'
        calls=ModelLedger(a.store).snapshot(job)['calls']
        assert calls[0]['status']=='unknown' and calls[0]['receipt'] is None and calls[0]['continuation']['reservation_retained']
        assert calls[1]['status']=='reserved'
        with pytest.raises(AgentError):tools.reconcile('image-stage',retry_unknown=old['operation_id'],note='Explicit test approval for exactly one extra attempt')
        with pytest.raises(AgentError):tools.reconcile('image-stage',retry_unknown=current['operation_id'],note='Known task must only be queried')
        assert client.submissions()==2
    finally:a.close()


def test_frozen_skill_comparison_and_explicit_old_version_reuse_do_not_relearn(tmp_path):
    a=Agent(tmp_path/'data',PROJECT)
    try:
        config=AgentConfig(require_learning_review=True)
        first=a.create(config,target=own_target(tmp_path/'one.png'))
        row=a.run(first)['learning_reviews'][0];a.decide_learning(first,row['id'],{'action':'approve','hash':row['hash']})
        image=a.summary(first)['review'];a.decide(first,image['id'],{'action':'approve','hash':image['hash'],'scope':'generation'})
        artifact=row['snapshot']['artifact']
        second=a.create(config,target=own_target(tmp_path/'two.png','#ad28ba'),skill_archive=artifact['archive'],skill_hash=artifact['sha256'])
        row2=a.run(second)['learning_reviews'][0];a.decide_learning(second,row2['id'],{'action':'approve','hash':row2['hash']})
        image2=a.summary(second)['review'];a.decide(second,image2['id'],{'action':'approve','hash':image2['hash'],'scope':'generation'})
        comparison=compare_deliveries(a.store,[first,second])
        assert comparison['skill_hash']==artifact['sha256'] and all(r['flow_complete'] for r in comparison['runs'])
        assert len(a.store.rounds(second))==0 and a.store.counters(second)['model_requests']<a.store.counters(first)['model_requests']
        with pytest.raises(AgentError):compare_deliveries(a.store,[first,first])
        # Explicitly reusing the same immutable old archive is the rollback mechanism; it never edits that archive.
        assert file_hash(Path(artifact['archive']))==artifact['sha256']
    finally:a.close()


def test_frozen_seed_link_is_verified_without_revisiting_platform_and_other_urls_are_rejected(tmp_path,monkeypatch):
    from test_tmall_discovery import install_discovery
    from visual_style_agent.frozen_platform import FrozenPlatform
    platform,_,_,_=install_discovery(tmp_path/'collection',monkeypatch);result=platform.collect_reference_set()
    manifest=Path(platform.options['asset_directory'])/'reference-set.json'
    frozen=FrozenPlatform({'reference_manifest':str(manifest)})
    seed=result['products'][0]
    assert frozen.validate_url(seed['source_url'])['reason']=='frozen_collection_evidence'
    assert frozen.validate_url(result['products'][1]['source_url'])['status']=='invalid'
    with pytest.raises(AgentError,match='differs'):FrozenPlatform({'reference_manifest':str(manifest),'seed_url':result['products'][1]['source_url']})
    q=Scheduler(tmp_path/'queue')
    config=AgentConfig(execution='custom',learning_only=True,image_adapter='disabled',limits={'image_calls':0},provider_module=str(PROJECT/'services/pi-runner/providers/relay-chat.mjs'),platform_adapter='visual_style_agent.frozen_platform:FrozenPlatform',platform_options={'reference_manifest':str(manifest)})
    try:
        batch=Ingress(q.store).submit({'items':[seed['source_url']],'config':config.model_dump()})
        links=LinkWorker(q.store.root)
        try:verdict=links.once()
        finally:links.close()
        assert verdict['reason']=='frozen_collection_evidence'
        assert len(q.batch(batch)['runs'])==1
    finally:q.close()


def test_cli_production_enforces_review_gate_and_exports_partial_result_without_accepting(tmp_path):
    config=tmp_path/'config.json';config.write_text(AgentConfig().model_dump_json())
    root=tmp_path/'data'
    def cli(*args):
        p=subprocess.run([str(PROJECT/'agent'),'--data-dir',str(root),*args],cwd=PROJECT,capture_output=True,text=True,timeout=25)
        assert p.returncode==0,p.stdout+p.stderr
        return json.loads(p.stdout)
    batch=cli('production','mock://catalog/Alpha/shoes/seed','--config',str(config))
    job=batch['runs'][0]['id'];cli('worker','--max-runs','1')
    state=cli('status',job);assert state['reason']=='learning_review'
    report=cli('delivery',job);assert not report['flow_complete'] and not report['generations']
    exported=cli('delivery',job,'--export');assert Path(exported['archive']).is_file()


@pytest.mark.parametrize('unit,cost,reason',[('credit','0.04','model_budget_unknown'),('CNY','0.3','model_budget_exceeded')])
def test_image_unknown_currency_or_overrun_keeps_billing_facts_and_blocks_extra_calls(tmp_path,unit,cost,reason):
    from visual_style_agent.model_budget import ModelLedger
    a=Agent(tmp_path/'data',PROJECT)
    try:
        config=AgentConfig();job=a.create(config);ledger=ModelLedger(a.store)
        ledger.reserve(job,'image-1','image','seedream',0,0,policy(),config.limits,image_amount='0.2')
        with pytest.raises(NeedsInput) as paused:ledger.settle(job,'image-1',{'model':'seedream','cost':cost,'billing_unit':unit})
        assert paused.value.reason==reason
        before=ledger.snapshot(job)
        with pytest.raises(NeedsInput):ledger.reserve(job,'image-2','image','seedream',0,0,policy(),config.limits,image_amount='0.2')
        assert a.store.counters(job)=={'image_calls':1}
        amount=next(r for r in before['accounts'] if r['kind']=='amount')
        assert (amount['reserved'],amount['used'])==((200000000,0) if unit=='credit' else (0,300000000))
        if unit=='credit':
            ledger.settle(job,'image-1',{'model':'seedream','cost':'0.04','billing_unit':'CNY'},manual=True)
            assert ledger.snapshot(job)['calls'][0]['status']=='settled'
    finally:a.close()


def test_full_production_skill_revision_requires_new_learning_review_and_old_version_can_be_reused(tmp_path):
    a=Agent(tmp_path/'data',PROJECT)
    try:
        config=AgentConfig(require_learning_review=True)
        job=a.create(config,target=own_target(tmp_path/'own.png'))
        first=a.run(job)['learning_reviews'][0];old=first['snapshot']['artifact']
        image=a.decide_learning(job,first['id'],{'action':'approve','hash':first['hash']})['review']
        revised=a.decide(job,image['id'],{'action':'changes','hash':image['hash'],'feedback':'Improve product detail presentation','change_scope':'skill'})
        assert revised['reason']=='learning_review' and revised['usage']['image_calls']==1
        new=revised['learning_reviews'][-1];assert new['snapshot']['artifact']['sha256']!=old['sha256']
        a.decide_learning(job,first['id'],{'action':'approve','hash':first['hash']})
        assert a.summary(job)['waiting']['review_id']==new['id']
        result=a.decide_learning(job,new['id'],{'action':'approve','hash':new['hash']});current=result['review']
        assert result['status']=='waiting_confirmation' and result['usage']['image_calls']==2
        done=a.decide(job,current['id'],{'action':'approve','hash':current['hash'],'scope':'generation'})
        assert done['status']=='completed' and delivery_summary(a.store,job)['flow_complete']
        rollback=a.create(config,target=own_target(tmp_path/'own2.png','#ab56cd'),skill_archive=old['archive'],skill_hash=old['sha256'])
        restored=a.run(rollback)
        assert restored['learning_reviews'][0]['snapshot']['artifact']['revision']==1
        assert restored['usage']=={} and not a.store.rounds(rollback)
        assert file_hash(Path(old['archive']))==old['sha256']
    finally:a.close()


def test_small_image_budget_denies_atomic_grant_before_any_image_call(tmp_path):
    from visual_style_agent.model_budget import ModelLedger
    a=Agent(tmp_path/'data',PROJECT)
    try:
        config=AgentConfig();job=a.create(config)
        cap={'input_tokens':100000,'output_tokens':100000,'amount':'0.1'}
        with pytest.raises(NeedsInput):ModelLedger(a.store).reserve(job,'image','stage','seedream',0,0,policy(run=cap),config.limits,image_amount='0.2')
        assert not a.store.counters(job) and ModelLedger(a.store).snapshot(job)['calls']==[]
    finally:a.close()


def test_explicit_provider_credit_budget_settles_without_assuming_a_cny_conversion(tmp_path):
    from visual_style_agent.model_budget import ModelLedger
    a=Agent(tmp_path/'data',PROJECT)
    try:
        config=AgentConfig();job=a.create(config);ledger=ModelLedger(a.store)
        ledger.reserve(job,'image','stage','seedream',0,0,policy(currency='credit'),config.limits,image_amount='0.2')
        ledger.settle(job,'image',{'model':'seedream','cost':'0.04','billing_unit':'credit'})
        account=next(r for r in ledger.snapshot(job)['accounts'] if r['kind']=='amount')
        assert account['currency']=='credit' and account['used']==40000000
    finally:a.close()


def test_production_config_error_does_not_echo_accidental_business_secret(tmp_path):
    from visual_style_agent.production import production_config
    secret='accidental-business-secret'
    with pytest.raises(AgentError) as error:production_config({'api_key':secret})
    assert secret not in str(error.value)
    report=production_preflight(AgentConfig(image_options={'api_key':secret}))
    assert not report['ready'] and secret not in json.dumps(report)


def test_cli_review_switches_from_learning_to_image_gate(tmp_path):
    a=Agent(tmp_path/'data',PROJECT)
    try:
        job=a.create(AgentConfig(require_learning_review=True),target=own_target(tmp_path/'own.png'))
        row=a.run(job)['learning_reviews'][0]
        a.decide_learning(job,row['id'],{'action':'approve','hash':row['hash']})
        result=subprocess.run([str(PROJECT/'agent'),'--data-dir',str(a.root),'review',job],cwd=PROJECT,capture_output=True,text=True,timeout=15)
        assert result.returncode==0,result.stderr
        assert json.loads(result.stdout)['id']=='review-1' and 'bundle' in json.loads(result.stdout)
    finally:a.close()
