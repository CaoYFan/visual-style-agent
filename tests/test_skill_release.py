"""Publication, isolated round execution and release checks on offline fixtures."""
import ast
import json
from pathlib import Path

import pytest

from visual_style_agent.domain import AgentError
from visual_style_agent.pipeline_collection import load_collection, read_receipt
from visual_style_agent.pipeline_workers import KEY
from visual_style_agent.service import ServiceError
from visual_style_agent.skill_release import _manifest, assemble, check, claims, decide, open_review, sample_status
from visual_style_agent.skill_revision import build_plan, keep_integrity, resolve_plan, scope_for, self_check, targets
from visual_style_agent.storage import digest
from visual_style_agent.visual_distill import distill, package_files, partition
from test_pipeline_workers import fixture_pipeline


@pytest.fixture(scope='module')
def pipeline(tmp_path_factory):
    with fixture_pipeline(tmp_path_factory.mktemp('release')) as value:yield value


def test_single_publisher():
    callers=[]
    for f in Path('src/visual_style_agent').rglob('*.py'):
        tree=ast.parse(f.read_text())
        for fn in (v for v in ast.walk(tree) if isinstance(v,ast.FunctionDef)):
            for n in ast.walk(fn):
                if isinstance(n,ast.Call) and getattr(n.func,'id',getattr(n.func,'attr','')) in {'write_store_package','accept_store_skill'}:
                    callers.append((f.name,fn.name))
    assert callers==[('skill_release.py','publish')]*2


def test_tables_references_claims_and_holdout(pipeline):
    _,_,_,collect,draft,_,_=pipeline
    h=read_receipt(draft['distilled']);data=load_collection(collect['collection'])
    root=Path(h['root']);files=package_files(root)
    context=h | {'name':root.name,'assets':data['assets']}
    assert not check(files,context,'visual')
    bp=json.loads(files['references/blueprint.json'])
    slots={str(r['position']):json.loads(files[r['rule']]) for r in bp['slots']}
    author=json.loads(files['references/research/author.json'])
    draft={'profile':'visual','brand':'测试','main_image_count':bp['main_image_count'],'blueprint':bp,'slots':slots,'author':author}
    assert assemble(draft)==assemble(draft)
    bad=files | {'SKILL.md':files['SKILL.md'].replace(b'| 1 |',b'| 0 |',1)}
    assert 'entry_consistency' in {r['code'] for r in check(bad,context,'visual')}
    assert len(set(h['reference_sources'].values()))==7
    path,sha=next(iter(h['reference_sources'].items()))
    assets=context['assets'] | {sha:{'size':[750,38]}}
    assert 'reference_binding' in {r['code'] for r in check(files,context | {'assets':assets},'visual')}
    obs=json.loads(files['references/research/observations.json']);obs[sha]['purpose']='错误用途'
    assert 'reference_binding' in {r['code'] for r in check(files | {'references/research/observations.json':json.dumps(obs).encode()},context,'visual')}
    assert claims(author | {'sections':{'边界':'位 7 雪地单人，5 人'}})[0]['code']=='slot_claims'
    assert len(partition(data))==3 and len({v['product_id'] for v in partition(data).values()})==3
    values=[{'layout':{'role':'hero','background':'棚拍','light_quality':'柔光'}}]*3
    assert sample_status(values)=='single' and sample_status(values[:2])=='insufficient'
    assert sample_status(values+[{'layout':values[0]['layout'] | {'role':'detail'}}])=='sufficient'


def test_scoped_model_calls_and_integrity(pipeline,tmp_path):
    svc,_,runs,collect,draft,_,_=pipeline
    store=svc.store
    h=read_receipt(draft['distilled']);parent=package_files(Path(h['root']))
    allowed=targets(parent)
    from visual_style_agent.pi_runtime import PiRuntime
    from visual_style_agent.adapters import Tools
    from visual_style_agent.domain import AgentConfig
    config=AgentConfig.model_validate(runs[1]['config'])
    for i,(opinion,expected) in enumerate([
            ('第 7 位应为单人雪地全身',['visual_measure','visual_cards']),
            ('品牌设计语言概要需要具体一些',['visual_author']),
            ('请修改光线规则',['visual_rules','visual_style_rules','visual_inference']),
            ('请补充鞋的推断',['visual_inference'])],1):
        job=f'scoped-{i}'
        store.create(job,config.model_dump(),{'seed':'fixture'})
        pi=PiRuntime(store,job,config,Path.cwd(),Tools(store,job,config));calls=[]
        def model(key,task,payload):
            calls.append(task)
            assert all('reason' not in note for note in payload.get('feedback_items',[]))
            if task=='visual_author':assert payload['sections']==['品牌设计语言概要'] and not payload['references']
            return pi.run(key,task,payload)
        try:
            plan=resolve_plan(model,{'opinion':opinion,'self_items':[]},allowed)['plan']
            assert len(plan)==1 and plan[0]['quotes']==[opinion]
            scope=scope_for(plan)
            new=distill(collect['collection'],tmp_path/job,model,store=store,job=job,rounds=2,revision=i,
                        previous=draft['distilled'],feedback={'plan':plan},scope=scope)
        finally:
            pi.close()
            store.status(job,'completed')
        assert calls==['visual_review_plan',*expected]
        v=read_receipt(new);files=package_files(Path(v['root']))
        assert v['holdout']==h['holdout']
        keep_integrity(parent,files,scope)
        with pytest.raises(AgentError,match='keep_integrity'):
            keep_integrity(parent,files | {'scripts/name_outputs.py':b'changed'},scope)
        if scope['inferred']:
            assert {p for p in parent if parent[p]!=files[p]}<={'SKILL.md','references/categories.json'}
        if not scope['rules']:assert parent['references/rules.json']==files['references/rules.json']


def test_feedback_and_conditions():
    from visual_style_agent.visual_skill_standard import coverage_issues
    evidence=[{'role':'hero','light_kind':k,'background_kind':'pure_white','products':[1,2]}
              for k in ('studio_soft','natural_bright')]
    rules=[{'id':'r03','dimension':'lighting','topic':'scene_lighting','certainty':'确定','conditions':{'studio_soft':'保留阴影层次'}}]
    problem,=[p for p in coverage_issues(rules,evidence) if p['code']=='conditional_dimension']
    assert problem['rule_ids']==['r03'] and 'natural_bright' in problem['message'] and 'studio_soft' not in problem['message']
    rules[0]['conditions']['natural_bright']='保留亮部'
    assert not any(i['code']=='conditional_dimension' for i in coverage_issues(rules,evidence))
    backgrounds=[e | {'background_kind':k} for e,k in zip(evidence,('outdoor_snow','pure_white'))]
    both,=[i for i in coverage_issues([rules[0] | {'conditions':{}}],backgrounds) if i['code']=='conditional_dimension']
    assert both['rule_ids']==['r03'] and all(v in both['message'] for v in ('studio_soft','outdoor_snow'))
    target='sections/品牌设计语言概要';allowed={target:'品牌设计语言概要','rules':'规则'}
    report={'scores':[{'skill':{'light':0},'baseline':{'light':2},'reason':'SEALED','truth':'SECRET'}]}
    opinion='品牌设计语言概要需要具体一些'
    plan=resolve_plan(lambda *_:{'items':[{'target':target,'instruction':opinion,'quote':opinion}]},
                      {'opinion':opinion,'self_items':self_check({},report)},allowed)['plan']
    both=next(i for i in plan if i['target']==target)
    assert both['source']==['opinion','self_check'] and both['quotes']==[opinion]
    assert 'SECRET' not in str(plan) and 'SEALED' not in str(plan) and '基线 2' in str(plan)
    with pytest.raises(AgentError):
        build_plan([{'target':target,'source':'opinion','instruction':'修改','quote':'并未提到'}],allowed,opinion)


def test_review_publication_contract(tmp_path):
    from visual_style_agent.storage import Store, file_hash
    from visual_style_agent.pipeline_collection import freeze_file
    from visual_style_agent.pipeline_workers import set_record
    # A small standalone, non-mock package with controlled acceptance receipts tests publication in isolation.
    store=Store(tmp_path);job='fixture';root=tmp_path/'jobs'/job/'candidate'/'sample'
    root.mkdir(parents=True)
    (root/'SKILL.md').write_text('---\nname: sample\ndescription: Review fixture\n---\n# Sample\n')
    (root/'references').mkdir();(root/'references'/'rule.md').write_text('Bound rule')
    sha=digest(_manifest(package_files(root)))
    layers=[{'name':n,'passed':True} for n in ('格式检查','完整性检查','加载测试','两臂盲评')]
    report={'skill_sha256':sha,'passed':True,'score_difference':2,'layers':layers,'scores':[],'blind_sample':'sufficient'}
    receipt=freeze_file(root.parent/'report.json',report)
    handoff=freeze_file(root.parent/'distill.json',{'skill_sha256':sha})
    fidelity=root.parent/'FIDELITY.md';fidelity.write_text('Fixture report')
    version={'review_id':'fixture-review','run_id':job,'profile':'visual','root':str(root),'files':_manifest(package_files(root)),
             'skill_sha256':sha,'revision':0,'round':0,'attempt':0,'mode':'initial','report':report,
             'report_receipt':receipt,'distilled':handoff,'fidelity_sha256':file_hash(fidelity),'is_mock':False}
    try:
        with store.transaction():
            r=open_review(store,job,version)
            set_record(store,job,KEY,'result',{'state':'awaiting_review','report':receipt})
        from visual_style_agent.pipeline_generation import publication
        with pytest.raises(ServiceError):publication(store,job)
        assert not list(tmp_path.rglob('*.zip'))
        base={'review_id':r['id'],'hash':r['hash']}
        for d in ({'action':'second'},{'action':'redistill'},{'action':'approve','hash':'old'},{'action':'approve','opinion':'x'}):
            with pytest.raises(ServiceError):decide(store,job,base | d)
            assert store.get(job,'skill_reviews',r['id'])['status']=='pending'
        result=decide(store,job,base | {'action':'approve'})
        assert result==decide(store,job,base | {'action':'approve'})
        assert publication(store,job)[0]['state']=='skill_accepted'
        assert store.get(job,KEY,'latest')['version']==sha
        assert Path(result['package']['archive']).is_file()
        for label,facts in [('single',{'is_mock':False}),('mock',{'is_mock':True})]:
            v=version | facts | {'review_id':label,'report':report | {'passed':False,'sample_only':True,'blind_sample':'single',
                              'layers':layers[:-1]+[layers[-1]|{'passed':False,'reason':'样本单一'}]}}
            with store.transaction():r=open_review(store,job,v)
            if label=='single':assert decide(store,job,{'review_id':r['id'],'hash':r['hash'],'action':'approve'})['package']
            if label=='mock':
                with pytest.raises(ServiceError):decide(store,job,{'review_id':r['id'],'hash':r['hash'],'action':'approve'})
                assert r['snapshot']['actions']==['redistill','discard']
                decide(store,job,{'review_id':r['id'],'hash':r['hash'],'action':'discard'})
                assert store.get(job,'skill_reviews',r['id'])['status']=='decided'
                assert store.get(job,'skill_reviews',r['id']+'-next')['snapshot']['actions']==['redistill']
    finally:store.close()


@pytest.mark.parametrize('reuse',[True,False])
def test_fresh_round_rebuilds_rules_and_author_from_frozen_collection(pipeline,tmp_path,reuse):
    from visual_style_agent.pi_runtime import PiRuntime
    from visual_style_agent.adapters import Tools
    from visual_style_agent.domain import AgentConfig
    svc,_,runs,collect,draft,_,_=pipeline
    store=svc.store
    config=AgentConfig.model_validate(runs[1]['config'])
    frozen=read_receipt(draft['distilled'])
    job='fresh-'+str(reuse)
    store.create(job,config.model_dump(),{'seed':'fixture'})
    pi=PiRuntime(store,job,config,Path.cwd(),Tools(store,job,config))
    tasks=[];measured=[]
    def model(key,task,request):
        tasks.append(task)
        if task=='visual_measure':measured.extend(r['sha256'] for r in request['sources'])
        return pi.run(key,task,request)
    try:
        new=distill(collect['collection'],tmp_path/job,model,store=store,job=job,rounds=2,revision=2,
                    measurements=draft['distilled'] if reuse else None,sealed=frozen['holdout'])
        assert read_receipt(new)['holdout']==frozen['holdout']
        assert {'visual_author','visual_rules','visual_style_rules'}<=set(tasks)
        assert set(measured)==(set() if reuse else set(load_collection(collect['collection'])['assets']))
    finally:
        pi.close()
        store.status(job,'completed')


def test_principle_copy_repair_preserves_unflagged_fields(pipeline,tmp_path):
    from visual_style_agent.pipeline_collection import freeze_file
    from visual_style_agent.pi_runtime import PiRuntime
    from visual_style_agent.adapters import Tools
    from visual_style_agent.domain import AgentConfig
    svc,_,runs,collect,draft,*_=pipeline
    store=svc.store
    config=AgentConfig.model_validate(runs[1]['config'])
    job='copy-field-repair'
    store.create(job,config.model_dump(),{'seed':'fixture'})
    pi=PiRuntime(store,job,config,Path.cwd(),Tools(store,job,config))
    h=read_receipt(draft['distilled'])
    source=freeze_file(tmp_path/'measurements.json',h | {'excluded_copy':h['excluded_copy']+['来源专属指标']})
    def model(key,task,payload):
        answer=pi.run(key,task,payload)
        if task=='visual_rules':
            if 'field_errors' not in payload:answer['principles'][0]['distinctive']='来源专属指标'
            else:
                assert '来源专属指标' in payload['field_errors'][0]
                answer['principles'][0]['distinctive']='横向对照图呈现实测差异'
                answer['principles'][0]['exception']='多余改动'
        return answer
    try:
        receipt=distill(collect['collection'],tmp_path/'out',model,store=store,job=job,rounds=2,measurements=source)
        p=json.loads((Path(read_receipt(receipt)['root'])/'references/principles.json').read_bytes())['principles'][0]
        assert p['distinctive']=='横向对照图呈现实测差异' and p['exception']!='多余改动'
    finally:pi.close()


def test_recheck_reads_without_touching_artifacts(pipeline):
    from visual_style_agent.skill_review_page import recheck
    svc,_,_,_,draft,_,_=pipeline
    root=Path(read_receipt(draft['distilled'])['root'])
    def snapshot():
        return {p:p.stat().st_mtime_ns for p in root.rglob('*')} , _manifest(package_files(root)),svc.store.db.total_changes
    before=snapshot()
    report=recheck(root)
    assert report=={'profile':'visual','issues':[]}
    assert before==snapshot()


def test_learning_scoped_rounds_and_frozen_restart(tmp_path,monkeypatch):
    """Replay captured model outputs locally to exercise the real-provenance review gates."""
    from collections import defaultdict
    from copy import deepcopy
    from test_pipeline_workers import album
    from visual_style_agent.domain import AgentConfig
    from visual_style_agent.engine import Agent
    from visual_style_agent.frozen_platform import FROZEN_ADAPTER
    from visual_style_agent.learning_review import resume_review
    from visual_style_agent.pi_runtime import PiRuntime
    from visual_style_agent.skill_directory import latest_directory
    from visual_style_agent.skill_review_page import find_review
    from visual_style_agent.skills import load_skill
    from visual_style_agent.storage import file_hash

    inputs=tmp_path/'input';inputs.mkdir()
    receipt=album(inputs,single=True)
    options={'reference_manifest':receipt['manifest'],'reference_manifest_sha256':receipt['sha256']}
    config=AgentConfig(learning_only=True,production_workflow_version=2,reference_count=5,collection_design_version=None,max_redo_rounds=0,
                       limits={'image_calls':0})
    from visual_style_agent.adapters import MockPlatform
    from visual_style_agent.frozen_platform import FrozenPlatform
    fixture=FrozenPlatform(options)
    monkeypatch.setattr(MockPlatform,'collect',lambda _platform,ident:fixture.collect(ident))
    monkeypatch.setattr(MockPlatform,'discover',lambda _platform,seed:fixture.discover(seed))
    golden=Agent(tmp_path/'recorded')
    try:
        ref=golden.create(config)
        assert golden.run(ref)['reason']=='learning_review'
        recorded={r['key']:json.loads(r['result']) for r in golden.store.db.execute(
            "SELECT key,result FROM stages WHERE job=? AND status='succeeded'",(ref,))}
    finally:golden.close()
    manifest=Path(receipt['manifest'])
    doc=json.loads(manifest.read_bytes())
    for product in doc['products']:product['is_mock']=False
    manifest.write_text(json.dumps(doc))
    config=config.model_copy(update={'execution':'custom','image_adapter':'disabled',
        'platform_adapter':FROZEN_ADAPTER,'provider_module':str(Path.cwd()/'services/pi-runner/providers/relay-chat.mjs'),
        'platform_options':options | {'reference_manifest_sha256':file_hash(manifest)}})
    calls=defaultdict(list)
    def recorded_model(pi,key,task,payload):
        calls[pi.job].append(task)
        if task=='visual_review_plan':
            assert payload['opinion'] in ('尚未想好','颜色太灰了，不像品牌调性',rule_id+' 调整留白')
            assert rule_id in payload['allowed']
            if payload['opinion']=='尚未想好':return {'items':[],'explanation':'请描述画面变化。'}
            return {'items':[{'target':rule_id,'instruction':payload['opinion'],'quote':payload['opinion']}]}
        if task=='patch_style' and key.startswith('learning-patch'):
            return {'is_mock':False,'operations':[{'op':'modify','feedback_id':item['feedback_id'],'rule_id':rule_id,
                    'field':'instruction','value':new_text} for item in payload['feedback_items']]}
        if key.startswith('skill-author-'):key='skill-author-1'
        value=deepcopy(recorded[key])
        value['is_mock']=False
        if 'validation_status' in value:value['validation_status']='unvalidated'
        return value
    monkeypatch.setattr(PiRuntime,'run',recorded_model)
    agent=Agent(tmp_path/'learning');store=agent.store
    try:
        job=agent.create(config,seed=doc['products'][0]['source_url'])
        assert agent.run(job)['reason']=='learning_review'
        first=find_review(store,job)
        snap=first['snapshot']
        first_runtime=store.get(job,'learning_reviews',snap['learning_review'])['snapshot']['artifact']
        rules=load_skill(first_runtime)['style']['rules']
        rule_id=rules[0]['id'];new_text='保留画面四周的留白。'
        def submit(job,row,action,**params):
            decision={'review_id':row['id'],'hash':row['hash'],'action':action,**params}
            result=decide(store,job,decision)
            resume_review(agent,job,row,decision,result)
            return result
        submit(job,first,'second',opinion='尚未想好')
        retry=find_review(store,job)
        assert retry['snapshot']['previous_opinion']=='尚未想好' and retry['snapshot']['actions']==snap['actions']
        assert store.job(job)['reason']=='learning_review'
        assert not store.records(job,'learning_revisions') and len(store.get(job,'skill_lineage',job))==1
        assert store.get(job,'learning_reviews',snap['learning_review'])['status']=='pending'
        assert not store.get(job,'learning_decisions',snap['learning_review'])
        assert len(calls[job]) and calls[job][-1]=='visual_review_plan'
        submit(job,retry,'second',opinion='颜色太灰了，不像品牌调性')
        assert store.get(job,'learning_forecast_work','current')['workload']['distill']['visual_review_plan']==2
        assert calls[job].count('visual_review_plan')==2
        second=find_review(store,job)
        assert second['snapshot']['mode']=='second'
        runtime=store.get(job,'learning_reviews',second['snapshot']['learning_review'])['snapshot']['artifact']
        updated=load_skill(runtime)['style']['rules']
        assert updated[1:]==rules[1:] and updated[0]['instruction']==new_text
        assert load_skill(first_runtime)['style']['rules']==rules
        previous=second
        for note in ('构图左右留白均匀。','画面上部留出标题空间。'):
            new_text=note
            submit(job,previous,'second',opinion=rule_id+' 调整留白')
            previous=find_review(store,job)
        assert previous['snapshot']['round']==3
        result=submit(job,previous,'redistill',reuse_measurements=True)
        child=result['run_id']
        assert child!=job and 'observe' not in calls[child] and {'initialize','synthesize','author'}<=set(calls[child])
        fresh=find_review(store,child)
        assert fresh['snapshot']['mode']=='fresh' and fresh['snapshot']['parent_sha256']==previous['snapshot']['skill_sha256']
        assert not store.records(child,'accepted_store_skill_exports')
        historical=find_review(store,job,second['id']+'-next')
        approved=submit(job,historical,'approve',acknowledge_blind_sample=True)
        assert latest_directory(store,child)['sha256']==approved['package']['sha256']
        submit(child,fresh,'approve',acknowledge_blind_sample=True)
        assert latest_directory(store,job)['sha256']==latest_directory(store,child)['sha256']
        assert Path(latest_directory(store,child)['entry']).exists()
        approved_version=latest_directory(store,child)['sha256']
        submit(child,find_review(store,child),'second',opinion='尚未想好')
        assert store.job(child)['reason']=='learning_review'
        retry=find_review(store,child)
        assert retry['snapshot']['previous_opinion']=='尚未想好'
        new_text='降低画面灰度，保持商品本色。'
        submit(child,retry,'second',opinion='颜色太灰了，不像品牌调性')
        assert find_review(store,child)['snapshot']['parent_sha256']==fresh['snapshot']['skill_sha256']
        assert latest_directory(store,child)['sha256']==approved_version
    finally:agent.close()


@pytest.fixture
def visual_review(pipeline,request):
    # Give an isolated offline candidate signed human-review actions. The worker keeps its mock provider.
    svc,worker,runs,*_=pipeline
    store=svc.store
    job=runs[-1]['id']
    parent=store.get(job,'skill_reviews','review-'+job)['snapshot']
    ident='test-'+digest(request.node.nodeid)[:16]
    with store.transaction():
        row=open_review(store,parent['lineage'],parent | {'review_id':ident,'is_mock':False})
    def submit(row,opinion='',self_check=False):
        decision={'action':'second','review_id':row['id'],'hash':row['hash'],'opinion':opinion,'self_check':self_check}
        return svc.write('/v1/workbench/items/'+job+'/skill-review',decision,digest(decision))
    return store,worker,row,submit


@pytest.mark.parametrize('opinion,expected',[
    ('颜色太灰了，不像品牌调性',['rules']),
    ('整体氛围不够冬季户外感，模特显得太僵',['rules','sections/brand-style']),
    ('参考图重复了好几张',[f'slots/slot-{i:02}.json' for i in range(1,8)]),
    ('第7位应该是单人雪地全身',['slots/slot-07.json']),
    ('范围之外也要改',['rules']),
    ('只执行自查',[]),
])
def test_visual_opinion_through_worker(visual_review,monkeypatch,opinion,expected):
    from collections import Counter
    from visual_style_agent.pi_runtime import PiRuntime
    from visual_style_agent.skill_review_page import presentation
    store,worker,row,submit=visual_review
    snap=row['snapshot']
    parent=package_files(Path(snap['root']))
    fallback=opinion=='只执行自查'
    upper=presentation(store,row)['estimate']['second']['upper']
    uses=Counter()
    run_model=PiRuntime.run
    def model(pi,key,task,payload):
        if task=='visual_review_plan':
            assert payload['opinion']==opinion
            pre=store.get(pi.job,'learning_forecast_work','current')
            assert pre['phase']=='before_plan' and pre['planning_workload']=={'distill':{'visual_review_plan':2}}
            assert pre['request_ceiling']==2
            assert upper=={t:n for group in pre['workload'].values() for t,n in group.items() if n}
            allowed=payload['allowed']
            assert set(payload)=={'allowed','instruction','opinion'}
            assert 0<len(allowed['sections/品牌设计语言概要'])<=300 and allowed['rules'][0]['id']
            assert {'purpose','role','people','light_direction','background','reference'}<=allowed['slots/slot-01.json'].keys()
            assert allowed['inferred/鞋']==json.loads(parent['references/research/inferred.json'])['鞋']
            assert not any('holdout' in k or 'research/' in k for k in allowed)
            assert not any(r['sha256'] in json.dumps(payload) for r in json.loads(parent['references/research/holdout.json']))
        if task not in ('visual_answer','visual_load','visual_grade','visual_boundary'):
            uses[task]+=1
        if opinion=='范围之外也要改' and task=='visual_review_plan':
            return {'items':[{'target':t,'quote':opinion,'instruction':'改善颜色'} for t in ('unknown/path','rules')]}
        return run_model(pi,key,task,payload)
    monkeypatch.setattr(PiRuntime,'run',model)
    if fallback:
        monkeypatch.setattr('visual_style_agent.skill_revision.self_check',lambda *a,**k:[
            {'target':'sections/边界','source':'self_check','instruction':'补充不确定项'}])
    status,result=submit(row,opinion,self_check=fallback)
    job=result['run_id']
    assert status==200 and worker.scheduler.run(job)['status']=='queued'
    request=read_receipt(worker.scheduler.run(job)['snapshot']['feedback'])
    assert set(request)=={'allowed','opinion','self_items','skill_sha256'} and request['opinion']==opinion
    finished=worker.drain()
    assert [(r['stage_owner'],r['status']) for r in finished]==[('distill','completed'),('acceptance','completed')],finished[0]['reason']
    fact=store.get(job,KEY,'result')
    receipt=read_receipt(fact['feedback'])
    planned=receipt['plan']
    assert uses['visual_review_plan']==1
    work=store.get(job,'learning_forecast_work','current')
    limits={t:n for group in work['workload'].values() for t,n in group.items()}
    assert work['phase']=='planned' and all(count<=limits[task] for task,count in uses.items())
    assert sum(limits.values())<sum(upper.values())
    assert store.counters(job)['model_requests']<=work['request_ceiling']==sum(limits.values())
    if fallback:
        version=store.records(finished[-1]['id'],'skill_reviews')[0]
        assert presentation(store,version)['notice']=='意见未能对应，本轮只执行了系统自查'
        assert [p['source'] for p in planned]==[['self_check']]
    else:
        assert [p['target'] for p in planned]==expected
        assert all(p['quotes']==[opinion] for p in planned)
    assert receipt['dropped']==(['unknown/path'] if opinion=='范围之外也要改' else [])
    new=read_receipt(fact['distilled'])
    files=package_files(Path(new['root']))
    assert new['holdout']==read_receipt(snap['distilled'])['holdout']
    keep_integrity(parent,files,receipt['scope'])
    if opinion=='参考图重复了好几张':
        sources=new['reference_sources']
        refs=[json.loads(files['references/'+t]) for t in expected]
        assert all(s['pure_rules'] or s['reference'] in sources for s in refs)
        assert len({sources[s['reference']] for s in refs if s['reference']})==sum(not s['pure_rules'] for s in refs)
        assert all(files[path]==blob for path,blob in parent.items() if path.startswith('references/slots/')
                   and path.removeprefix('references/') not in expected)


def test_unresolved_retry_and_browser(visual_review,monkeypatch,tmp_path):
    import os
    import threading
    from playwright.sync_api import expect,sync_playwright
    from visual_style_agent.api import APIServer
    from visual_style_agent.pi_runtime import PiRuntime
    from visual_style_agent.skill_review_page import presentation
    store,worker,row,submit=visual_review
    snap=row['snapshot'];lineage=snap['lineage'];job=snap['run_id']
    run_model=PiRuntime.run
    calls=[]
    def model(pi,key,task,payload):
        if task=='visual_review_plan' and payload['opinion']=='引用错误':
            calls.append(key)
            return {'items':[{'target':'rules','instruction':'调色','quote':q} for q in ('引用','改写原话')]}
        return run_model(pi,key,task,payload)
    monkeypatch.setattr(PiRuntime,'run',model)
    def counts():
        return [store.db.execute('SELECT count(*) FROM '+table).fetchone()[0] for table in ('runs','model_calls')]
    before=counts()
    with pytest.raises(ServiceError) as empty:submit(row,'  ')
    assert empty.value.status==400 and counts()==before
    with monkeypatch.context() as patch:
        patch.setattr('visual_style_agent.skill_revision.self_check',lambda *a,**k:[])
        with pytest.raises(ServiceError,match='系统自查没有发现需要补足的地方') as none:submit(row,self_check=True)
    assert none.value.status==400 and counts()==before
    versions=len(store.get(lineage,'skill_lineage',lineage))
    for opinion in ('引用错误','不知道'):
        status,result=submit(row,opinion)
        assert status==200
        run,=worker.drain()
        assert run['id']==result['run_id'] and run['status']=='completed'
        fact=store.get(run['id'],KEY,'result')
        assert fact['state']=='plan_unresolved' and not fact.get('distilled')
        assert '请补充说明' in fact['reason'] and len(store.get(lineage,'skill_lineage',lineage))==versions
        assert not store.records(run['id'],'auto_revisions')
        retry=store.get(job,'skill_reviews',row['id']+'-next')
        assert retry['status']=='pending' and retry['snapshot']['actions']==snap['actions']
        assert presentation(store,retry)['previous_opinion']==opinion
        assert submit(row,opinion)==(status,result) and worker.once() is None
        row=retry
    assert '请描述希望改变的画面效果' in fact['reason']
    assert len(calls)==len(set(calls))==2
    evidence=Path(os.environ.get('VSA_REVIEW_SCREENSHOTS',tmp_path))
    evidence.mkdir(parents=True,exist_ok=True)
    server=APIServer(store.root,port=0,token='test-review')
    thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
    try:
        with sync_playwright() as playwright:
            browser=playwright.chromium.launch(channel='chrome',headless=True)
            page=browser.new_page(extra_http_headers={'Authorization':'Bearer test-review'})
            url=f'http://127.0.0.1:{server.server_port}/skill-review?run={job}&review={row["id"]}'
            for width in (1440,390):
                page.set_viewport_size({'width':width,'height':900})
                page.goto(url)
                expect(page.locator('#noticeText')).to_contain_text('请补充说明')
                expect(page.locator('#opinion')).to_have_value('不知道')
                expect(page.locator('#opinion')).to_have_attribute('placeholder','直接写哪里不满意、希望怎么改，例如『颜色太灰，不像品牌调性』『第 7 位应为单人雪地全身』。')
                expect(page.get_by_role('button')).to_have_count(3)
                expect(page.locator('#thumbnails a')).to_have_count(7)
                page.locator('#thumbnails a').nth(2).click()
                expect(page.locator('#brief h3')).to_have_text('第 3 位')
                expect(page.locator('#brief')).to_contain_text('主体高占画面')
                expect(page.get_by_role('button',name='重新蒸馏')).to_be_visible()
                page.screenshot(path=str(evidence/f'意见重提-{width}.png'),full_page=True)
                assert page.evaluate('document.documentElement.scrollWidth<=innerWidth')
            page.locator('#opinion').fill('颜色太灰了，不像品牌调性')
            with page.expect_response(lambda r:r.request.method=='POST' and r.url.endswith('/skill-review')) as sent:
                page.get_by_role('button',name='二次蒸馏').click()
            assert sent.value.status==200
            distilled,accepted=worker.drain()
            assert distilled['id']==store.get(job,'skill_reviews',row['id'])['result']['run_id'] and accepted['status']=='completed'
            for width in (1440,390):
                page.set_viewport_size({'width':width,'height':900})
                page.goto(f'http://127.0.0.1:{server.server_port}/skill-review?run='+accepted['id'])
                expect(page.get_by_role('columnheader',name='你的原话')).to_be_visible()
                expect(page.get_by_role('columnheader',name='系统理解为要修改的内容')).to_be_visible()
                expect(page.locator('#planItems tr td').first).to_have_text('颜色太灰了，不像品牌调性')
                page.locator('#roundPlan').screenshot(path=str(evidence/f'计划对照-{width}.png'))
                assert page.evaluate('document.documentElement.scrollWidth<=innerWidth')
            browser.close()
    finally:
        server.shutdown();server.server_close();thread.join(5)

def test_planner_recovers_whole_response_and_drops_unknowns():
    opinion='颜色不对'
    allowed={'rules':'色彩','sections/边界':'不确定项'}
    responses=iter([
        {'items':[{'target':target,'quote':quote,'instruction':quote} for target,quote in
                  [('sections/边界','颜色'),('rules','近义改写')]]},
        {'items':[{'target':target,'quote':opinion,'instruction':'改善色彩'} for target in ['missing','rules']]},
    ])
    result=resolve_plan(lambda *_:next(responses),{'opinion':opinion,'self_items':[]},allowed)
    assert result['planner_calls']==2 and result['dropped']==['missing']
    assert [i['target'] for i in result['plan']]==['rules']
    result=resolve_plan(lambda *_:{'items':[{'target':'missing','quote':'颜色','instruction':'改善色彩'}]},
                        {'opinion':opinion,'self_items':[]},allowed)
    assert result['state']=='plan_unresolved' and result['dropped']==['missing']


def test_self_only_forecast_and_historical_sections(visual_review,monkeypatch):
    from visual_style_agent.domain import NeedsInput
    from visual_style_agent.pi_runtime import PiRuntime
    from visual_style_agent.skill_review_page import presentation
    store,worker,row,submit=visual_review
    files=package_files(Path(row['snapshot']['root']))
    files.pop('references/research/author.json')
    historical=targets(files)
    assert historical['sections/品牌设计语言概要'] and historical['sections/brand-style']
    monkeypatch.setattr('visual_style_agent.skill_revision.self_check',lambda *a,**k:[
        {'target':'sections/边界','source':'self_check','instruction':'标注不确定项'}])
    self_estimate=presentation(store,row)['estimate']['second']['self']
    run_model=PiRuntime.run
    def model(pi,key,task,payload):
        assert task!='visual_review_plan'
        return run_model(pi,key,task,payload)
    monkeypatch.setattr(PiRuntime,'run',model)
    status,result=submit(row,self_check=True)
    job=result['run_id']
    assert status==200 and [r['status'] for r in worker.drain()]==['completed','completed']
    work=store.get(job,'learning_forecast_work','current')
    assert {t:n for group in work['workload'].values() for t,n in group.items() if n}==self_estimate
    assert set(self_estimate)=={'visual_author'}
    with store.transaction():
        store.db.execute("UPDATE counters SET used=? WHERE job=? AND kind='model_requests'",(work['request_ceiling'],job))
        with pytest.raises(NeedsInput,match='已达到冻结计划'):
            store.consume(job,'model_requests',1000,'unplanned',100)

def test_learning_targets_from_historical_reference_index(monkeypatch):
    from visual_style_agent.learning_review import learning_targets
    monkeypatch.setattr('visual_style_agent.learning_review.load_skill',lambda artifact:{
        'style':{'rules':[{'id':'color','instruction':'保留面料本色'}]},'learning_evidence':None})
    snapshot={'artifact':{},'scope':[{'id':'shirt','category':'上衣'}]}
    assert learning_targets({'snapshot':snapshot})=={
        'color':'保留面料本色','观察/shirt':{'product_id':'shirt','category':'上衣'}}


def test_measurement_field_exhaustion_opens_readonly_review(pipeline,tmp_path):
    from visual_style_agent.domain import NeedsInput
    from visual_style_agent.skill_review_page import find_review,presentation
    svc,_,_,collect,*_=pipeline
    calls=[]
    def model(key,task,payload):
        calls.append((task,payload))
        return {'is_mock':True,'frames':[]}
    with pytest.raises(NeedsInput,match='需人工补充'):
        distill(collect['collection'],tmp_path,model,store=svc.store,job='manual-test',rounds=2)
    assert len(calls)==3 and all(task=='visual_measure' for task,_ in calls)
    assert all(p['field_errors'][0].startswith('frames ') for _,p in calls[1:])
    page=presentation(svc.store,find_review(svc.store,'manual-test'))
    assert page['manual']['images'] and page['actions']==[]


def test_duplicate_acceptance_issues_are_emitted_once(pipeline,tmp_path,monkeypatch):
    from visual_style_agent.pipeline_collection import freeze_file
    from visual_style_agent.skill_acceptance import acceptance
    _,_,_,collect,draft,*_=pipeline
    item={'code':'case_field','message':'请核对文字','level':'error','rule_ids':[]}
    prior=read_receipt(draft['distilled'])
    handoff=freeze_file(tmp_path/'handoff.json',prior | {'exhausted_issues':[item,item]})
    monkeypatch.setattr('visual_style_agent.skill_release.check',lambda *args:[item])
    report=read_receipt(acceptance(collect['collection'],handoff,tmp_path,lambda *args:pytest.fail(),
                                   model_name='offline',date='fixture',shuffle_seed=0))
    assert report['issues']==[item] and not report['passed']


def test_complete_evaluation_keeps_quality_and_load_failures(pipeline,tmp_path):
    from visual_style_agent.pipeline_collection import freeze_file
    from visual_style_agent.skill_acceptance import acceptance
    svc,_,runs,collect,draft,*_=pipeline
    job=runs[-1]['id']
    prior=read_receipt(draft['distilled'])
    problem={'code':'conditional_dimension','level':'error','rule_ids':['r01'],'message':'主图缺少光线分支'}
    handoff=freeze_file(tmp_path/'handoff.json',prior | {'exhausted_issues':[problem]})
    calls=[]
    def model(key,task,payload):
        calls.append(key)
        row=svc.store.db.execute('SELECT result FROM stages WHERE job=? AND key=? AND task=?',(job,key,task)).fetchone()
        result=json.loads(row[0])
        if task=='visual_load':
            result['plan'][0]['model_count']+=1
        return result
    report=read_receipt(acceptance(collect['collection'],handoff,tmp_path,model,model_name='mock',
                                   date='fixture',shuffle_seed=job,complete_evaluation=True))
    assert [layer['passed'] for layer in report['layers']]==[True,False,False,True]
    assert 'model_count' in report['layers'][2]['reason'] and report['issues']==[problem]
    assert len(report['scores'])==len(prior['holdout']) and 'boundary' in calls and report['score_difference']>0
    assert not report['passed'] and not report.get('sample_only') and not report['skipped_layers']


def test_reviewed_rule_verifies_frozen_training_evidence():
    from visual_style_agent.domain import NeedsInput
    from visual_style_agent.visual_skill_standard import reviewed_slot_rules
    products=[{'id':k,'category':'羽绒服'} for k in ('a','b')]
    evidence=[{'id':k,'role':'navigation'} for k in ('obs-a','obs-b')]
    support={'obs-a':{'a'},'obs-b':{'b'}}
    style={'rules':[]}
    rule={'layer':'category','dimension':'layout','type':'visual_style','scope':'product_specific',
          'topic':'label_stack','slot_role':'navigation','instruction':'主标题与辅助字分级',
          'evidence':['obs-a','obs-b']}
    review={'style_sha256':digest(style),'evidence_sha256':digest(evidence),'rules':[rule]}
    assert reviewed_slot_rules(review,style,evidence,support,products)[0]['evidence']==['a','b']
    with pytest.raises(NeedsInput):
        reviewed_slot_rules(review,style,evidence,{'obs-a':{'a'},'obs-b':{'a'}},products)
    with pytest.raises(NeedsInput):
        reviewed_slot_rules(review,style,evidence[::-1],support,products)
    with pytest.raises(NeedsInput):
        reviewed_slot_rules(review | {'rules':[rule | {'evidence':['held-out']}]},style,evidence,support,products)


def test_unbound_donor_slots_allow_measurement_tests_but_keep_review_blocked():
    from visual_style_agent.domain import NeedsInput
    from visual_style_agent.visual_skill_standard import plan_albums
    data={'products':[{'id':key,'category':'羽绒服'} for key in ('seed','donor')],
          'occurrences':[{'product_id':'seed','sha256':'a','region':'main'},
                         {'product_id':'donor','sha256':'b','region':'detail'}]}
    frame={'role':'hero','subject':{'x':.1,'y':.1,'width':.8,'height':.8},
           'people':[],'labels':[],'inferred':'居中排列'}
    observations={'a':frame,'b':frame | {'role':'other'}}
    rules=[{'id':'r01','certainty':'确定','slot_role':'hero','categories':['羽绒服'],'topic':'hero_composition'}]
    with pytest.raises(NeedsInput,match='detail-other'):
        plan_albums(data,observations,rules)
    pending=[]
    (index,_,_),recipes=plan_albums(data,observations,rules,pending=pending)
    assert pending==['detail-other'] and index['slots'][1]['requires_rule_review']
    assert not recipes[1]['rule_ids'] and recipes[0]['rule_ids']==['r01']
    with pytest.raises(NeedsInput,match='main-other'):
        plan_albums(data,{'a':observations['b'],'b':frame},rules,pending=[])


def test_replay_preserves_blind_answer_and_requires_matching_paid_input(tmp_path):
    from visual_style_agent.skill_acceptance import replay_evaluation_answer
    from visual_style_agent.storage import Store,canonical
    store=Store(tmp_path)
    try:
        payload={'purpose':'model_display','category':'羽绒服','instruction':'提出构图'}
        key='answer-0-b'
        snapshot={'stage_owner':'acceptance','distilled':{'sha256':'version'},'collection':{'sha256':'photos'},'round':2}
        for job in ('source','next'):
            store.db.execute("""INSERT INTO runs(id,task_id,scope_id,batch_id,config,mode,brief,status,created_at,snapshot)
                VALUES(?,'task','scope','batch',?,'product_art','','completed',0,?)""",
                (job,canonical({'execution':'custom'}),canonical(snapshot)))
        store.db.execute("INSERT INTO stages VALUES('source',?,'hash','visual_answer','running',null)",(key,))
        bill={'request_id':'example','model':'fixture','total_tokens':123}
        store.db.execute("INSERT INTO model_calls(job,id,stage,model,status,reservation,receipt) VALUES('source','call',?,'fixture','settled','{}',?)",
                         (key,canonical(bill)))
        raw={'is_mock':True,'composition':'不确定','people':'不确定','light':'不确定','overlays':'不确定'}
        store.put('source','model_request_inputs','call',{'input_hash':'hash','payload':payload})
        store.put('source','provider_responses','call',{'stage':key,'model':'fixture','stop_reason':'stop','text':canonical(raw)})
        def recover(p):
            return replay_evaluation_answer(store,'source','next',key,'visual_answer',p,'fixture')
        assert recover(payload)==raw | {'is_mock':False}
        assert store.get('next','evaluation_replay',key)['reported_is_mock'] is True
        with pytest.raises(AgentError):recover(payload | {'purpose':'other'})
        store.db.execute("UPDATE model_calls SET status='reserved' WHERE job='source'")
        with pytest.raises(AgentError):recover(payload)
    finally:store.close()


def test_invalid_blind_question_never_reaches_grader_or_sample_approval(pipeline,tmp_path):
    from visual_style_agent.skill_acceptance import acceptance,BLIND_INSTRUCTION
    svc,_,runs,collect,draft,*_=pipeline
    calls=[]
    def model(key,task,payload):
        calls.append((key,task))
        if task=='visual_answer' and key.endswith(('-b','-b-retry')):
            assert payload['instruction']==BLIND_INSTRUCTION and 'runtime' not in payload
            return {'is_mock':True,'composition':'缺少图片','people':'无法判断','light':'无可用图像','overlays':'未提供'}
        if task=='visual_answer':assert payload['instruction']==BLIND_INSTRUCTION and 'runtime' in payload
        assert task!='visual_grade'
        return json.loads(svc.store.db.execute('SELECT result FROM stages WHERE job=? AND key=?',
                                               (runs[-1]['id'],key)).fetchone()[0])
    report=read_receipt(acceptance(collect['collection'],draft['distilled'],tmp_path,model,
                                   model_name='fixture',date='fixture',shuffle_seed='test'))
    assert len(report['invalid_questions'])==len(read_receipt(draft['distilled'])['holdout'])
    assert not report['scores'] and report['score_difference'] is None and not report.get('sample_only')
    assert report['passed'] and '无效题' in report['layers'][-1]['reason']
    assert sum(key.endswith('-b-retry') for key,_ in calls)==len(report['invalid_questions'])
