"""Closed loop after collection: Skill → user-started reference image set → final human verdict."""
import json
from pathlib import Path

import pytest

from test_workbench_collection import distill_config
from visual_style_agent import collection_handoff as handoff
from visual_style_agent.domain import AgentConfig, AgentError
from visual_style_agent.service import Service, ServiceError


ACTIVE = Path(__file__).resolve().parents[1] / 'verification/pants-seven-20261117/config-active.json'


def auto_file(tmp_path, monkeypatch):
    """The real machine's configuration: same models, prices and image adapter, 2M run ceiling."""
    path = tmp_path / 'auto-distill.json'
    path.write_text(ACTIVE.read_text())
    monkeypatch.setenv('VSA_AUTO_DISTILL_CONFIG', str(path))
    return path


def test_auto_config_is_opt_in_and_makes_the_run_ceiling_the_routine_stop(tmp_path, monkeypatch):
    monkeypatch.delenv('VSA_AUTO_DISTILL_CONFIG', raising=False)
    assert handoff.auto_config(tmp_path) is None
    auto_file(tmp_path, monkeypatch)
    config = handoff.auto_config(tmp_path)
    assert config.total_token_limit == 2_000_000 and config.learning_optimization.forecast is None
    budgets = config.learning_optimization.budgets
    assert all(cap.tokens >= 4_000_000 for name, cap in budgets.items() if name != 'render')
    # Money ceilings stay as backstops.
    assert str(config.model_budget.run.amount) == json.loads(ACTIVE.read_text())['model_budget']['run']['amount']


def test_effect_run_reuses_the_skill_without_a_second_learning_review(tmp_path, monkeypatch):
    auto_file(tmp_path, monkeypatch)
    distilled = distill_config()
    effect = handoff.effect_config(distilled, handoff.auto_config(tmp_path))
    assert not effect.learning_only and not effect.require_learning_review
    assert effect.image_set_version == 1 and effect.image_adapter.endswith('YingchuImages') and effect.limits.image_calls == 42
    assert effect.total_token_limit == 2_000_000 and effect.learning_optimization.forecast is None
    assert effect.text_model.model_id == distilled['text_model']['model_id']


def test_live_effect_preflight_requires_explicit_provider_settings(tmp_path, monkeypatch):
    auto_file(tmp_path, monkeypatch)
    effect = handoff.effect_config(distill_config(), handoff.auto_config(tmp_path))
    monkeypatch.delenv('VSA_RELAY_LIVE_ENABLED', raising=False)
    assert '尚未启用' in handoff.effect_start_block(effect)
    monkeypatch.setenv('VSA_RELAY_LIVE_ENABLED', '1')
    monkeypatch.delenv('VSA_RELAY_API_KEY', raising=False)
    monkeypatch.delenv('VSA_YINGCHU_IMAGE_SK', raising=False)
    message = handoff.effect_start_block(effect)
    assert 'VSA_RELAY_API_KEY' in message and 'VSA_YINGCHU_IMAGE_SK' in message


@pytest.mark.parametrize('info', [None, {}, {'category': ' '}, {'category': 'Polo', 'colors': [], 'sizes': ['S']},
                                  {'category': 'Polo', 'colors': ['灰色'], 'sizes': ['S'], 'price': 1}])
def test_product_info_is_required_and_closed(info):
    with pytest.raises(AgentError):handoff.product_brief(info)


def test_product_brief_carries_the_confirmed_facts():
    brief = handoff.product_brief({'category': 'Polo衫（长袖）', 'colors': ['灰色'], 'sizes': ['S', 'M', 'L']})
    assert brief.startswith('用户确认的商品资料：') and '灰色' in brief and 'Polo衫（长袖）' in brief


class Recorder:
    def __init__(self):self.queued = []
    def enqueue(self, run, kind, payload=None):self.queued.append((run, kind, payload))


@pytest.fixture
def review_state(tmp_path, monkeypatch):
    service = Service(tmp_path / 'data')
    store = service.store
    checked = []
    monkeypatch.setattr('visual_style_agent.image_sets.validate_review_decision',
                        lambda store, job, review, decision:checked.append((job, review, decision)))
    with store.db:
        store.put('item-1', 'collection_control', handoff.EFFECT, {'run_id': 'run-e', 'source_run_id': 'run-d'})
    yield service, store, checked
    service.close()


def test_final_review_requires_a_pending_review(review_state):
    service, store, _ = review_state
    with pytest.raises(AgentError, match='没有待确认'):
        handoff.final_review(store, Recorder(), {'id': 'item-1'}, 'approve')
    with pytest.raises(AgentError, match='还没有生成'):
        handoff.final_review(store, Recorder(), {'id': 'item-2'}, 'approve')


def test_final_review_builds_validated_decisions_and_never_signs_for_the_user(review_state):
    service, store, checked = review_state
    with store.db:
        store.put('run-e', 'waiting', 'current', {'review_id': 'r1', 'reason': 'image_set_review'})
        store.put('run-e', 'image_set_reviews', 'r1', {'id': 'r1', 'hash': 'h1',
                  'snapshot': {'report': {'ordered_outputs': [{'slot_id': 's1'}, {'slot_id': 's2'}]}}})
    row = {'id': 'item-1'}
    for action in ('', 'sign', None):
        with pytest.raises(AgentError):handoff.final_review(store, Recorder(), row, action)
    with pytest.raises(AgentError, match='返修原因'):
        handoff.final_review(store, Recorder(), row, 'changes', reason='颜色')
    assert not checked
    queue = Recorder()
    result = handoff.final_review(store, queue, row, 'changes', reason='保真', feedback=' 领口变形 ')
    decision = {'action': 'changes', 'hash': 'h1', 'feedback': '领口变形', 'slots': {'s1': '保真', 's2': '保真'}}
    assert checked[-1] == ('run-e', 'r1', decision)
    assert queue.queued == [('run-e', 'image_set_decision', {'review_id': 'r1', 'decision': decision})]
    assert result == {'run_id': 'run-e', 'action': 'changes', 'skill_approved': False}
    queue = Recorder()
    # Even an existing, pending Skill review receives no decision.
    with store.db:
        store.put('run-d','learning_reviews','learning-review-1',{'id':'learning-review-1','status':'pending','hash':'skill-hash'})
        store.db.execute("INSERT INTO jobs VALUES(?, '{}', '{}', 'waiting_input', 'learning_review')",('run-d',))
    assert handoff.final_review(store, queue, row, 'approve')['skill_approved'] is False
    assert queue.queued == [('run-e', 'image_set_decision', {'review_id': 'r1', 'decision': {'action': 'approve', 'hash': 'h1'}})]


def test_workbench_cookie_may_only_reach_the_chain_actions_of_an_item():
    import inspect
    from visual_style_agent.api import Handler
    source = inspect.getsource(Handler._auth)
    assert all(f"'{action}'" in source for action in ('tokens', 'effects', 'final-review'))


def test_chain_endpoints_reject_unknown_items_and_fields(tmp_path):
    service = Service(tmp_path / 'data')
    try:
        base = '/v1/workbench/items/' + 'missing/'
        for suffix, body in (('tokens', {'add_tokens': 1}), ('effects', {'history_image': 'x.png', 'product_info': {}}),
                             ('final-review', {'action': 'approve'})):
            with pytest.raises(ServiceError) as error:service.write(base + suffix, body, 'k-' + suffix)
            assert error.value.status == 404
            with pytest.raises(ServiceError) as error:service.write(base + suffix, body | {'other': 1}, 'x-' + suffix)
            assert error.value.status == 400
    finally:
        service.close()


def test_effect_start_requires_a_distilled_skill(tmp_path, monkeypatch):
    auto_file(tmp_path, monkeypatch)
    service = Service(tmp_path / 'data')
    try:
        with pytest.raises(AgentError, match='Skill 尚未通过审核'):
            handoff.start_effect(service.store, Recorder(), {'id': 'item-1'}, tmp_path / 'x.png',
                                 {'category': 'Polo', 'colors': ['灰色'], 'sizes': ['S']}, service.store.root)
    finally:
        service.close()


class Sent(Exception):
    pass


@pytest.mark.parametrize('stage_cap,palette,expected', [(6144, False, 4096), (6144, True, 6144), (20000, False, 20000)])
def test_collection_structure_output_cap_is_lifted_only_by_an_explicit_large_stage_setting(tmp_path, monkeypatch, stage_cap, palette, expected):
    """A thinking model's structure step may need ~20k output; old configs keep their 4096/8192 cap."""
    from visual_style_agent.adapters import Tools
    from visual_style_agent.engine import Agent
    from visual_style_agent.pi_runtime import PiRuntime
    data = distill_config()
    data['learning_optimization']['stages']['organize_collection']['max_tokens'] = stage_cap
    data['model_budget']['per_request_output_tokens'] = max(8192, stage_cap)
    config = AgentConfig.model_validate(data)
    agent = Agent(tmp_path / 'data', Path(__file__).resolve().parents[1])
    job = agent.create(config)
    runtime = PiRuntime(agent.store, job, config, agent.project, Tools(agent.store, job, config))
    sent = []
    def capture(message):
        if message.get('type') == 'start':
            sent.append(message)
            raise Sent
    monkeypatch.setattr(runtime, 'send', capture)
    monkeypatch.setattr(runtime, 'start', lambda: None)
    monkeypatch.setenv('VSA_RELAY_LIVE_ENABLED', '1')
    monkeypatch.setenv('VSA_RELAY_API_KEY', 'fixture-only')
    design = {'sha256': 'd1', 'color_appearances': {}, 'sequence': [], 'frames': []}
    if palette:design['palette'] = {'variants': []}
    try:
        with pytest.raises(Sent):runtime.run('collection-structure-v1', 'organize_collection', {'design': design})
        assert sent[0]['max_output_tokens'] == expected
        assert sent[0]['provider_options']['max_tokens'] == expected
    finally:
        runtime.close();agent.close()


def test_approved_frozen_skill_runs_effect_worker_and_preserves_replaced_attempt(tmp_path,monkeypatch):
    import base64
    from PIL import Image
    from test_collection_refinement import full_album
    from test_production_learning import optimization
    from test_v4_learning import policy
    from visual_style_agent.adapters import ScopedPlatform
    from visual_style_agent.frozen_platform import FrozenPlatform
    from visual_style_agent.links import LinkWorker
    from visual_style_agent.storage import canonical,file_hash
    from visual_style_agent.workbench_data import WorkbenchView
    from visual_style_agent.worker import Worker

    original=ScopedPlatform.collect
    def collect(platform,ident):
        p=original(platform,ident)
        return full_album(p) if not Path(p['asset']).with_suffix('.source.json').exists() else p
    monkeypatch.setattr(ScopedPlatform,'collect',collect)
    service=Service(tmp_path/'data');store=service.store
    worker=Worker(store.root);links=LinkWorker(store.root)
    try:
        cap=policy(per_image_input_tokens=1024).model_dump()
        opt=optimization(require_evaluation=False)
        for name,budget in opt['budgets'].items():
            if name!='render':budget.update(tokens=4_000_000,requests=500)
        _,submitted=service.write('/v1/productions',{'url':'mock://catalog/Alpha/shoes/one','config':{
            'production_workflow_version':2,'learning_images':True,'learning_optimization':opt,'model_budget':cap,
            'width':128,'height':128,'limits':{'model_requests':500}}},'learn')
        links.drain(mock_only=True)
        source=service.batch(submitted['id'])['runs'][0]['id']
        service.write(f'/v1/runs/{source}/production-start',{},'start',service.run(source)['version'])
        learned=worker.once()
        assert learned['reason']=='learning_review',service.store.get(source,'waiting','current')
        view=WorkbenchView(service)
        run=service.run(source);review=run['learning_reviews'][0]
        candidate=review['snapshot']['store_skill']
        assert not any(card['source_id']==source for card in view.skills())
        pending_path=f"/v1/workbench/skills/{source}/{candidate['sha256']}/generation"
        with pytest.raises(ServiceError,match='尚未通过审核'):
            service.write(pending_path,{'product_info':{'category':'Polo','colors':['灰色'],'sizes':['S']}},'library-pending')
        # Restore a pre-migration approved fixture to exercise downstream image workflows.
        from visual_style_agent.codex_skill import _write_archive,selected_export_key,store_entry
        from visual_style_agent.visual_distill import package_files
        from visual_style_agent.skill_standard import validate_skill
        from visual_style_agent.pipeline_workers import set_record
        files=package_files(Path(candidate['entry']).parent)
        fields,body=validate_skill(files,candidate['name']);fields['metadata']['accepted']=True
        files['SKILL.md']=store_entry(fields,body)
        accepted=candidate|_write_archive(Path(candidate['archive']).parent/'historical',candidate['name'],files)
        runtime_sha=review['snapshot']['artifact']['sha256']
        with store.transaction():
            set_record(store,source,'accepted_store_skill_exports',selected_export_key(store,source,runtime_sha),
                       accepted|{'accepted':True,'candidate_sha256':candidate['sha256']})
            set_record(store,source,'learning_reviews',review['id'],review|{'status':'approved'})
            set_record(store,source,'learning_decisions',review['id'],{'action':'approve','hash':review['hash']})
            set_record(store,source,'accepted_learning',runtime_sha,{'sha256':runtime_sha,'review_id':review['id'],
                       'review_hash':review['hash'],'revision':1,'mock_only':True,'scope':'learning'})
            store.db.execute("UPDATE runs SET status='completed',reason=NULL WHERE id=?",(source,))
        store.status(source,'completed')
        frozen_seed=store.job(source)['request']['seed']
        products=sorted(store.records(source,'products'),key=lambda p:p['id']!='seed')
        path=tmp_path/'manifest.json';path.write_text(canonical({'status':'collected','products':products}))
        options={'reference_manifest':str(path),'reference_manifest_sha256':file_hash(path),'seed_url':frozen_seed}
        assert FrozenPlatform(options).collect('seed')['source_url']==frozen_seed
        with pytest.raises(AgentError,match='differs from the frozen collection'):
            FrozenPlatform(options|{'seed_url':'mock://catalog/unrelated'})
        parent=service.scheduler.run(source)
        source_config=parent['config'] | {'platform_options':options,'collect_full_reference_set':True}
        item,collection,collection_batch='collection-fixture-item-1','run-capture','collection-fixture'
        config={'collection_only':True,'execution':'mock'}
        with store.transaction():
            store.db.execute('UPDATE runs SET config=? WHERE id=?',(canonical(source_config),source))
            store.db.execute('INSERT INTO batches VALUES(?,?,?,?)',(collection_batch,'capture',canonical({'config':config}),1))
            store.db.execute("""INSERT INTO runs(id,task_id,scope_id,batch_id,config,mode,brief,status,created_at)
                VALUES(?,?,?,?,?,'product_art','','completed',1)""",(collection,parent['task_id'],parent['scope_id'],collection_batch,canonical(config)))
            store.db.execute("""INSERT INTO batch_items(id,batch_id,position,source,data,status,evidence,run_id)
                VALUES(?,?,0,'null','{}','grouped','[]',?)""",(item,collection_batch,collection))
        store.put(item,'collection_control','distill',{'batch_id':parent['batch_id']})
        from visual_style_agent.model_budget import ModelLedger
        from visual_style_agent.domain import AggregateBudget,NeedsInput
        from test_v4_learning import usage
        past=[]
        for i,status in enumerate(('failed','cancelled'),1):
            old_id,batch_id=f'run-old-{i}',f'distill-old-{i}'
            old_reason='Core presentation rule has no visible evidence' if i==1 else 'user_cancelled'
            store.create(old_id,source_config,{'seed':frozen_seed})
            with store.transaction():
                store.db.execute("""INSERT INTO runs(id,task_id,scope_id,batch_id,config,mode,brief,status,reason,created_at)
                    VALUES(?,?,?,?,?,'product_art','',?,?,?)""",
                    (old_id,parent['task_id'],parent['scope_id'],batch_id,canonical(source_config),status,old_reason,i))
                store.db.execute('INSERT INTO batches VALUES(?,?,?,?)',(batch_id,batch_id,'{}',i))
                service.scheduler.intake.budget('batch',batch_id,AggregateBudget().model_dump())
                store.db.execute("""INSERT INTO batch_items(id,batch_id,position,source,data,status,evidence,run_id)
                    VALUES(?,?,0,'null','{}','grouped','[]',?)""",(batch_id+'-item',batch_id,old_id))
            # Fixtures reserve against the already registered shared task/batch ledger.
            ledger=ModelLedger(store)
            frozen_config=AgentConfig.model_validate(source_config)
            ledger.reserve(old_id,'call-'+str(i),'compile','mock-style-v1',40,100,frozen_config.model_budget,frozen_config.limits)
            if i==1:ledger.settle(old_id,'call-1',usage())
            else:
                with pytest.raises(NeedsInput):ledger.settle(old_id,'call-2',{})
            store.status(old_id,status,old_reason)
            past.append({'run_id':old_id,'batch_id':batch_id,'status':status,'reason':old_reason,'archived_at':i+1})
        store.put(item,'collection_control','distill_history',past)
        assert [row['id'] for row in view.overview()['jobs']]==[collection]
        attempts=view.attempts(item)
        assert [row['status'] for row in attempts]==['failed','cancelled','completed']
        assert attempts[0]['reason_text']=='构图规则缺少可见证据，校验未通过'
        assert attempts[0]['usage'][0]['tokens']==40
        assert attempts[1]['usage'][0]['unknown'][0]['id']=='call-2'
        assert [row['id'] for row in view.unknown_calls(item)]==['call-2']
        skill_view=view.reviewed_skill(item)
        assert next(row for row in skill_view['risks'] if row['code']=='unknown_call')['details'][0]['run_id']=='run-old-2'
        image_opt=optimization(stages={task:{'max_tokens':cap} for task,cap in
            [('plan_set',6144),('analyze_target',4096),('plan',4096),('generate',2048),('evaluate',6144),
             ('evaluate_style',4096),('evaluate_set',6144)]})
        image_opt['budgets']['render']={'tokens':900_000,'requests':150,'amount':'10'}
        auto=AgentConfig(model_budget=policy(per_image_input_tokens=1024),limits={'image_calls':42},
                         total_token_limit=2_000_000,learning_optimization=image_opt)
        monkeypatch.setattr(handoff,'auto_config',lambda root:auto)
        from visual_style_agent import adapters
        load=adapters.load_adapter
        def refuse_platform(name,options,default):
            if 'seed_url' in options:pytest.fail('effect worker accessed a collector')
            return load(name,options,default)
        monkeypatch.setattr(adapters,'load_adapter',refuse_platform)
        item_url=f'/v1/workbench/items/{item}'
        png=tmp_path/'polo.png';Image.new('RGB',(128,164),'gray').save(png)
        _,target=service.write(item_url+'/effect-assets',{'data':base64.b64encode(png.read_bytes()).decode()},'upload')
        product={'category':'Polo衫（长袖）','colors':['灰色'],'sizes':['S','M','L']}
        payload={'target_asset':target['id'],'skill_sha256':review['snapshot']['artifact']['sha256'],'product_info':product}
        for fields in (payload|{'history_image':'both'},payload|{'target_asset':'0'*64},payload|{'product_info':{'category':'Polo'}}):
            with pytest.raises(ServiceError) as invalid:service.write(item_url+'/effects',fields,canonical(fields)[-100:])
            assert invalid.value.status==409
        _,first=service.write(item_url+'/effects',payload,'first')
        version=store.version('run',first['run_id'])
        with pytest.raises(ServiceError) as stale:
            service.write(item_url+'/effect-cancel',{'run_id':first['run_id'],'run_version':version+1},'stale')
        assert stale.value.status==409
        service.write(item_url+'/effect-cancel',{'run_id':first['run_id'],'run_version':version},'cancel')
        assert view.detail(collection)['chain_state']=='effect_cancelled'
        assert view.detail(collection)['can_generate']
        # S1: an effect-run unknown call is listed with phase=effect and kept out of the Skill review risk.
        held=store.db.execute("SELECT reservation FROM model_calls WHERE job='run-old-2' AND id='call-2'").fetchone()[0]
        with store.transaction():
            store.db.execute("INSERT INTO model_calls VALUES(?,?,?,?,?,?,NULL)",
                             (first['run_id'],'call-effect','plan_set','mock-style-v1','unknown',held))
        assert {(row['id'],row['phase']) for row in view.unknown_calls(item)}=={('call-2','distill'),('call-effect','effect')}
        assert [row['id'] for row in view.unknown_calls(item,'effect')]==['call-effect']
        risk=next(row for row in view.reviewed_skill(item)['risks'] if row['code']=='unknown_call')
        assert [row['id'] for row in risk['details']]==['call-2']
        assert view.detail(collection)['unknown_call_count']==2
        assert view.detail(collection)['effect']['cost_pending']==1
        _,second=service.write(item_url+'/effects',payload,'second')
        result=worker.once()
        # B4: the main images stop at the batch review; nothing of the detail batch is planned or rendered.
        assert result['reason']=='image_batch_review',result
        assert result['id']==second['run_id']
        ident=result['id']
        plans=store.records(ident,'image_set_plans')
        assert [row['batch'] for row in plans]==['gallery']
        gallery=[slot['id'] for slot in plans[0]['plan']['slots']]
        stages=[row[0] for row in store.db.execute('SELECT stage FROM model_calls WHERE job=?',(ident,))]
        assert stages and not any('-detail' in stage for stage in stages)
        assert {row['slot']['id'] for row in store.records(ident,'image_set_outputs')}<=set(gallery)
        detail=view.detail(collection)
        assert detail['chain_state']=='effect_batch_review'
        pending=detail['final_review']
        assert pending['batch']['name']=='gallery' and pending['batch']['next']=='detail'
        assert pending['planned']==len(gallery) and pending['generated']==len(pending['slots'])
        assert pending['next_batch']['plan_calls']>=1 and pending['next_batch']['sufficient']
        assert [row['slot'] for row in pending['comparison']]==gallery
        assert all(row['source_url'] for row in pending['comparison'])
        sha=pending['comparison'][0]['source_url'].rsplit('/',1)[-1]
        assert service.artifact(ident,sha).is_file()
        assert detail['effect']['progress']['label']=='主图' and detail['effect']['progress']['total']==len(gallery)
        assert detail['effect']['stage']=='主图已生成，等待确认是否继续'
        # Cancel is refused while the batch review waits for the user.
        with pytest.raises(ServiceError):
            service.write(item_url+'/effect-cancel',{'run_id':ident,'run_version':store.version('run',ident)},'cancel-batch')
        # B8: too little quota left refuses to continue; nothing is granted or queued.
        frozen=store.job(ident)['config']
        used_images=store.counters(ident).get('image_calls',0)
        with store.transaction():
            store.db.execute('UPDATE jobs SET config=? WHERE id=?',(canonical(frozen|{'limits':frozen['limits']|{'image_calls':used_images}}),ident))
        with pytest.raises(ServiceError,match='剩余额度不足以生成详情图') as short:
            service.write(item_url+'/final-review',{'action':'continue','review_hash':pending['hash']},'short')
        assert short.value.status==409 and '不会自动追加额度' in str(short.value)
        assert store.job(ident)['config']['limits']['image_calls']==used_images
        assert not json.loads(store.db.execute('SELECT command FROM runs WHERE id=?',(ident,)).fetchone()[0] or '{}')
        with store.transaction():
            store.db.execute('UPDATE jobs SET config=? WHERE id=?',(canonical(frozen),ident))
        with pytest.raises(ServiceError,match='只有返修'):
            service.write(item_url+'/final-review',{'action':'continue','review_hash':pending['hash'],'slots':gallery[:1]},'bad-slots')
        # B7: repairing one main image regenerates only that slot, then asks again.
        repaired=pending['slots'][0]
        before={row['id'] for row in store.records(ident,'generation_runs')}
        service.write(item_url+'/final-review',{'action':'changes','reason':'保真','review_hash':pending['hash'],'slots':[repaired]},'fix-one')
        result=worker.once()
        assert result['reason']=='image_batch_review',result
        fresh=[row['id'] for row in store.records(ident,'generation_runs') if row['id'] not in before]
        assert fresh and all(name.endswith('-slot-'+repaired) for name in fresh)
        pending=view.detail(collection)['final_review']
        assert pending['review_id']=='image-set-batch-gallery-2'
        # B6: continuing plans and renders the detail images, then the whole set is reviewed once.
        service.write(item_url+'/final-review',{'action':'continue','review_hash':pending['hash']},'continue')
        result=worker.once()
        assert result['reason']=='image_set_review',result
        assert sorted(row['batch'] for row in store.records(ident,'image_set_plans'))==['detail','gallery']
        report=store.get(ident,'image_set_reports','current')
        assert [slot['position'] for slot in report['plan']['slots']]==list(range(1,len(report['plan']['slots'])+1))
        assert len(report['plan']['slots'])>len(gallery)
        assert view.detail(collection)['effect']['progress']['label']=='详情图'
        created=store.job(result['id'])
        assert created['request']['seed']==frozen_seed
        assert created['config']['platform_options']==options and not created['config']['collect_full_reference_set']
        assert created['request']['target_hash']==target['id']
        assert created['request']['brief']==handoff.product_brief(product)
        assert store.get(result['id'],'load_receipts','reused')['sha256']==payload['skill_sha256']
        detail=view.detail(collection)
        assert detail['chain_state']=='effect_review' and detail['effect']['outputs']
        assert all(out['width']==128 and out['height']==128 for out in detail['effect']['outputs'])
        assert detail['effect']['progress']['done']>0 and detail['effect']['target']['sha256']==target['id']
        assert 'next_batch' not in detail['final_review']
        history=detail['effect_history']
        assert [(x['run_id'],x['status'],x['cost']) for x in history]==[(first['run_id'],'cancelled','0')]
        archived=store.get(item,'collection_control','effect_history')[0]
        assert (archived['status'],archived['reason'],archived['output_count'],archived['cost'])==('cancelled','user_cancelled',0,'0')
        assert [row['id'] for row in view.overview()['jobs']]==[collection]
        # B5: after a rejected set, a fresh effect run may end at the main images only.
        full=view.detail(collection)['final_review']
        service.write(item_url+'/final-review',{'action':'reject','review_hash':full['hash']},'reject-full')
        assert worker.once()['status']=='cancelled'
        _,third=service.write(item_url+'/effects',payload,'third')
        assert worker.once()['reason']=='image_batch_review'
        pending=view.detail(collection)['final_review']
        service.write(item_url+'/final-review',{'action':'approve','review_hash':pending['hash']},'gallery-only')
        assert worker.once()['status']=='completed'
        assert [row['batch'] for row in store.records(third['run_id'],'image_set_plans')]==['gallery']
        delivery=store.records(third['run_id'],'image_set_deliveries')
        assert delivery and len(store.get(third['run_id'],'image_set_reports','current')['ordered_outputs'])==len(pending['slots'])
        assert view.detail(collection)['chain_state']=='completed'
        # The gallery projection groups generated effects under the capture title.
        from visual_style_agent.storage import write_json
        seed=products[0].copy()
        seed_path=store.root/'jobs'/collection/'assets'/'seed.png'
        seed_path.parent.mkdir(parents=True,exist_ok=True)
        seed_path.write_bytes(Path(seed['asset']).read_bytes())
        seed['asset']=str(seed_path)
        store.put(collection,'products','seed',seed)
        write_json(seed_path.with_suffix('.source.json'),{'title':'准者样本种子','asset_sha256':seed['sha256'],'source_url':seed['source_url']})
        run_config=service.scheduler.run(result['id'])['config']
        with store.transaction():
            store.db.execute('UPDATE runs SET config=? WHERE id=?',(canonical(run_config|{'execution':'custom'}),result['id']))
            store.db.execute('UPDATE jobs SET config=? WHERE id=?',(canonical(run_config|{'execution':'custom'}),result['id']))
        group=next(row for row in view.albums() if row['kind']=='generated')
        assert group['title']=='准者样本种子' and group['source']==collection
        assert group['groups'][0]['images']

        # A library launch may reuse the accepted Skill after the collection's own effect passed.
        card=next(card for card in view.skills() if card['source_id']==source)
        assert card['status']=='approved' and card['id']!=payload['skill_sha256']
        library_path=f"/v1/workbench/skills/{source}/{card['id']}/generation"
        uploaded={'data':base64.b64encode(png.read_bytes()).decode(),'product_info':product,'allow_partial_plan':True,
                  'overlays':{'logo':base64.b64encode(png.read_bytes()).decode(),'review_detected':True}}
        with pytest.raises(ServiceError,match='无法读取商品图'):
            service.write(library_path,uploaded|{'data':base64.b64encode(b'not a picture').decode()},'library-bad')
        status,first_library=service.write(library_path,uploaded,'library-start')
        assert status==202 and service.write(library_path,uploaded,'library-start')==(status,first_library)
        library_id=first_library['run_id']
        library_run=service.scheduler.run(library_id)
        assert library_run['task_id']==parent['task_id']
        learning_budget = service.scheduler.budget('task', parent['task_id'])
        learning_model_budget = [tuple(row) for row in store.db.execute(
            "SELECT kind,used,reserved FROM model_budget_accounts WHERE scope='task' AND id=?", (parent['task_id'],))]
        assert ModelLedger(store).scopes(library_id)==[('run',library_id),('batch',library_run['batch_id'])]
        assert library_run['snapshot']['skill_artifact']['sha256']==payload['skill_sha256']
        assert library_run['snapshot']['target_sha256']==target['id']
        assert {row['id'] for row in view.overview()['jobs']}=={collection,library_id}
        assert view.detail(collection)['effect']['run_id']==third['run_id']
        library_review_path=f'/v1/workbench/runs/{library_id}/final-review'
        from visual_style_agent.pi_runtime import PiRuntime
        original_run=PiRuntime.run
        def with_copy(runtime,key,task,payload):
            result=original_run(runtime,key,task,payload)
            if task=='analyze_target' and payload.get('read_visible_selling_points'):
                return result|{'visible_selling_points':[{'text':'目标素材卖点','box':{'x':.1,'y':.2,'width':.2,'height':.1}}]}
            return result
        monkeypatch.setattr(PiRuntime,'run',with_copy)
        assert worker.once()['reason']=='album_copy_review'
        assert not store.records(library_id,'image_operations')
        copy_review=view.skill_run_detail(library_id)['album_copy']
        assert copy_review['points'][0]['text']=='目标素材卖点'
        copy_url=f'/v1/workbench/runs/{library_id}/album-copy'
        with pytest.raises(ServiceError,match='识别文案已变化'):
            service.write(copy_url,{'hash':'stale','points':[None]},'library-copy-stale')
        service.write(copy_url,{'hash':copy_review['hash'],'points':[None]},'library-copy')
        assert worker.once()['reason']=='image_set_review'
        library_detail=view.detail(library_id)
        assert library_detail['library_generation'] and library_detail['chain_state']=='effect_review'
        assert library_detail['effect']['target']['url']==f'/v1/workbench/runs/{library_id}/target'
        capture_view=view.detail(collection,collection_focus=True)
        collection_view=view.overview(collection_focus=True)
        assert [row['id'] for row in collection_view['jobs']]==[collection]
        assert not capture_view['effect'] and not capture_view['final_review'] and 'generate' not in capture_view['phases']
        assert capture_view['chain_state']=='completed'
        assert {first['run_id'],second['run_id'],third['run_id'],library_id} <= set(collection_view['skill_run_ids'])
        skill_runs={row['id']:row for row in view.skill_runs()}
        assert skill_runs[library_id]['source_id']==source
        assert skill_runs[library_id]['skill_sha256']==card['runtime_id'] and skill_runs[library_id]['cover']
        split_detail=view.skill_run_detail(library_id)
        assert split_detail['steps'][2]=={'key':'review','label':'审核主图','state':'waiting'}
        assert split_detail['final_review']['hash']==library_detail['final_review']['hash']
        assert view.skill_run_detail(third['run_id'])['effect_owner']==item
        assert view.skill_run_detail(first['run_id'])['read_only']
        main_plan, = store.records(library_id,'image_set_plans')
        slots=main_plan['plan']['slots']
        album_request=library_run['snapshot']['album_generation']
        assert not main_plan.get('batch') and main_plan['plan']['album_sha256']==album_request['album_sha256']
        source_occurrences=[slot['source_occurrence_ids'][0] for slot in slots]
        assert source_occurrences==[f"{album_request['album_id']}#{index}" for index in range(1,len(slots)+1)]
        assert len(store.records(library_id,'image_set_outputs'))==sum(not slot['blocked_reason'] for slot in slots)
        assert len(split_detail['effect']['album_slots'])==len(slots)
        assert all(row['reference_url'] for row in split_detail['effect']['album_slots'])
        assert ModelLedger(store).total_tokens(library_id)['ceiling'] is None
        assert store.db.execute("SELECT count(*) FROM model_calls WHERE job=? AND stage LIKE 'skill-main-album-v1-chunk-%'",(library_id,)).fetchone()[0]>=1
        assert not store.db.execute("SELECT 1 FROM model_calls WHERE job=? AND (stage LIKE '%-detail%' OR stage LIKE 'image-set-plan-%')",(library_id,)).fetchone()
        library_review=library_detail['final_review']
        with pytest.raises(ServiceError,match='审核已更新'):
            service.write(library_review_path,{'action':'continue','review_hash':'stale'},'library-stale')
        assert worker.once() is None
        with pytest.raises(ServiceError,match='请选择通过、返修或拒绝'):
            service.write(library_review_path,{'action':'continue','review_hash':library_review['hash']},'library-continue')
        decision={'action':'approve','review_hash':library_review['hash']}
        if any(slot['blocked_reason'] for slot in slots):
            with pytest.raises(ServiceError,match='请明确确认部分交付'):
                service.write(library_review_path,decision,'library-approve-blocked')
            decision['partial']=True
        service.write(library_review_path,decision,'library-approve')
        assert worker.once()['status']=='completed'
        assert view.detail(library_id)['chain_state']=='completed'
        assert service.scheduler.budget('task', parent['task_id'])==learning_budget
        assert [tuple(row) for row in store.db.execute(
            "SELECT kind,used,reserved FROM model_budget_accounts WHERE scope='task' AND id=?", (parent['task_id'],))]==learning_model_budget
        from visual_style_agent.workbench_skill_generation import samples
        sample_dir = store.root/'workbench-samples'
        sample_dir.mkdir()
        sample_file = sample_dir/'gray-polo.png'
        sample_file.write_bytes(png.read_bytes())
        sample, = samples(store.root)
        selected = {'sample_id':sample['id'],'sample_sha256':sample['sha256'],'product_info':product}
        with pytest.raises(ServiceError,match='只选择'):
            service.write(library_path,selected|{'data':uploaded['data']},'library-ambiguous')
        with pytest.raises(ServiceError,match='样图已更新'):
            service.write(library_path,selected|{'sample_sha256':'0'*64},'library-stale-sample')
        with pytest.raises(RuntimeError, match='rollback launch'):
            with store.transaction():
                _,rolled_back=service.write(library_path,selected,'library-rollback')
                raise RuntimeError('rollback launch')
        assert not store.db.execute('SELECT 1 FROM runs WHERE id=?', (rolled_back['run_id'],)).fetchone()
        assert not store.get(rolled_back['run_id'],'workbench_skill_generation','current')
        _,next_library=service.write(library_path,selected,'library-repeat')
        assert next_library!=first_library
        assert service.scheduler.run(next_library['run_id'])['snapshot']['target_sha256']==target['id']
        assert view.detail(library_id)['chain_state']=='completed'
    finally:links.close();worker.close();service.close()
