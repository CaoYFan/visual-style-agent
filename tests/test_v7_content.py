"""Regression cases for content provenance, scoped recovery and the review UI."""
import json
from pathlib import Path
import threading

import pytest
from playwright.sync_api import expect,sync_playwright

from visual_style_agent.api import APIServer
from visual_style_agent.domain import AgentError,NeedsInput
from visual_style_agent.pipeline_collection import load_collection,read_receipt
from visual_style_agent.skill_release import check
from visual_style_agent.skill_standard import validate_skill
from visual_style_agent.storage import digest
from visual_style_agent.visual_briefs import bind_slot,overlay_spec
from visual_style_agent.visual_conditions import apply_conditions
from visual_style_agent.visual_distill import distill,package_files
from visual_style_agent.visual_public import check_public_text
from visual_style_agent.visual_skill_standard import check_standard
from visual_style_agent.visual_wait import preserve_field,resolve
from test_pipeline_workers import fixture_pipeline


@pytest.fixture(scope='module')
def pipeline(tmp_path_factory):
    with fixture_pipeline(tmp_path_factory.mktemp('content')) as value:yield value


def test_description_and_source_are_bound(pipeline):
    _,_,_,col,draft,*_=pipeline
    data=load_collection(col['collection']);h=read_receipt(draft['distilled']);root=Path(h['root'])
    files=package_files(root);obs=json.loads(files['references/research/observations.json'])
    row={'sha256':next(iter(obs))}
    ref,sha=next((p,s) for p,s in h['reference_sources'].items() if s!=row['sha256'])
    def make(ref):return bind_slot(1,row,ref,h['reference_sources'],data,obs,{s:s for s in obs},{})
    assert make(ref)['layout']['subject']==obs[sha]['subject']
    assert make(ref)['source_sha256']==make(ref)['observation']==sha
    assert make(None)['pure_rules'] and make(None)['source_sha256']==row['sha256']
    context=h | data | {'name':root.name}
    p='references/slots/slot-01.json'
    bad=json.loads(files[p]);bad['observation']='商品 99 第 1 张'
    assert any('第 1 位' in r['message'] for r in check(files | {p:json.dumps(bad).encode()},context,'visual'))


def test_conflicting_rule_and_keyword_only_rule_are_never_carriers():
    rows=[dict(products=[n],id=str(n),role='hero',background_kind='gradient',light_kind='studio_hard',
          crop='full_body',subject={'x':.2,'width':.6,'height':.8}) for n in (1,2)]
    base={'id':'r1','instruction':'纯白背景','slot_role':'hero','dimension':'lighting','topic':'background','certainty':'确定'}
    wrong=base | {'id':'r2','dimension':'detail','topic':'detail_closeup','instruction':'观察光线'}
    rules,missing=apply_conditions([base,wrong],rows,[{'category':'羽绒服'}]*2)
    assert not missing and rules[:2]==[base,wrong]
    assert rules[2]['id']=='measured-hero' and set(rules[2]['conditions'])=={'light','background'}
    assert '渐变' not in rules[2]['conditions']['light']['studio_hard']
    assert '硬光' not in rules[2]['conditions']['background']['gradient']


def test_brief_matches_index_and_public_copy_is_checked(pipeline):
    from visual_style_agent.pipeline_collection import collection_sources
    _,_,_,col,draft,*_=pipeline
    h=read_receipt(draft['distilled']);root=Path(h['root']);files=package_files(root)
    fields,_=validate_skill(files,root.name);data=load_collection(col['collection'])
    p='references/briefs/slot-01.md'
    assert '## 本图位版式' in files[p].decode() and p in files['SKILL.md'].decode()
    for name,blob in files.items():
        if not name.startswith('references/briefs/slot-') or not name.endswith('.md'):continue
        slot=json.loads(files[name.replace('/briefs/','/slots/').replace('.md','.json')])
        choices=blob.decode().split('## 场景选择\n')[1].strip()
        assert choices.startswith('### 本位参考图场景：'+slot['scene']+'\n')
        chosen,alternate=choices.split('\n### 若不适合本商品，改用：',1)
        assert '画布' in alternate
        assert '无实测' not in chosen and '画布' in chosen
        if slot['reference']:assert '../images/'+Path(slot['reference']).name in chosen
    with pytest.raises(AgentError,match='出图单'):
        check_standard(files | {p:files[p]+b'X'},data,fields,collection_sources(data,col['collection']),
                       h['holdout'],reference_sources=h['reference_sources'])
    for key,value in [('SKILL.md','禁止手工补写规则'),('references/brand-style.md','obs-217'),
                      ('references/briefs/slot-01.md','studio catalog shot'),('references/slots.md','`studio catalog shot`')]:
        with pytest.raises(AgentError):check_public_text(files | {key:files[key]+value.encode()})
    assert not json.loads(files['references/categories.json'])['inferred']
    assert '推测，无采集样本' in files['references/uncertainty.md'].decode()
    cats=json.loads(files['references/categories.json']) | {'inferred':{'帽':'推测'}}
    with pytest.raises(AgentError,match='推测品类'):
        check_standard(files | {'references/categories.json':json.dumps(cats).encode()},data,fields,
                       collection_sources(data,col['collection']),h['holdout'],reference_sources=h['reference_sources'])


def test_overlay_specs_include_only_style_layers():
    base={'box':{'x':0,'y':0,'width':.1,'height':.1},'hierarchy':'primary','foreground':'black','font_height_ratio':.04}
    spec=overlay_spec([base | {'kind':k} for k in ('brand','selling_point','price','promotion')])
    assert all(w in spec for w in ('左上','品牌标识','卖点文字','黑色','一级','4%'))
    assert all(w not in spec for w in ('brand','selling_point','price','promotion'))
    assert spec.count('价格')==spec.count('促销')==1


def test_wait_replays_only_flagged_principle(pipeline,tmp_path):
    from visual_style_agent.pi_runtime import PiRuntime
    from visual_style_agent.adapters import Tools
    from visual_style_agent.domain import AgentConfig
    from visual_style_agent.pipeline_collection import freeze_file
    from visual_style_agent.pipeline_workers import enqueue
    svc,worker,runs,col,draft,*_=pipeline;store=svc.store
    parent=runs[1];cfg=AgentConfig.model_validate(parent['config'])
    with store.transaction():job=enqueue(store,parent,'distill',parent['config'],parent['snapshot'] | {'revision':99,'attempt':1})
    store.create(job,cfg.model_dump(),{'seed':'fixture'})
    pi=PiRuntime(store,job,cfg,Path.cwd(),Tools(store,job,cfg))
    h=read_receipt(draft['distilled']);receipt=freeze_file(tmp_path/'source.json',h | {'excluded_copy':h['excluded_copy']+['清洁度']})
    def caller(key,task,payload):
        answer=pi.run(key,task,payload)
        if task=='visual_rules':
            p=answer['principles'][0]
            if 'repair_choice' in payload:p.update(distinctive='通过图面留白强调衣身轮廓',exception='范围外改写')
            else:p['distinctive']='清洁度'
        return answer
    try:
        with pytest.raises(NeedsInput):distill(col['collection'],tmp_path/'out',caller,store=store,job=job,rounds=0,measurements=receipt)
        notice=store.get(job,'visual_manual_fields','current');assert notice['copy_hits']==['清洁度']
        with store.transaction():store.db.execute("UPDATE runs SET status='waiting_input',reason='visual_manual_fields' WHERE id=?",(job,))
        resolve(store,job,digest(notice),'exclude',via='CLI')
        saved=store.records(job,'visual_wait_history')
        assert len(saved)==1 and saved[0]['resolved_by']=='agent' and saved[0]['method']=='CLI'
        outcome=distill(col['collection'],tmp_path/'out',caller,store=store,job=job,rounds=0,measurements=receipt)
        updated=json.loads((Path(read_receipt(outcome)['root'])/'references/research/principles.json').read_bytes())['principles']
        original=store.get(job,'visual_field_baseline','principles-v4')['original']['principles']
        assert updated[0]['distinctive']=='通过图面留白强调衣身轮廓'
        assert updated==[original[0] | {'distinctive':updated[0]['distinctive']},*original[1:]]
        with pytest.raises(ValueError,match='雪景'):preserve_field('商品 3 在雪景下拍摄，保持全身和足部留白。','按商品拍摄')
    finally:
        pi.close()
        with store.transaction():store.db.execute("UPDATE runs SET status='completed' WHERE id=?",(job,))


def test_review_buttons_submit_the_snapshot_in_chrome(pipeline):
    import base64
    svc,_,_,_,draft,*_=pipeline
    files=package_files(Path(read_receipt(draft['distilled'])['root']))
    server=APIServer(svc.store.root,port=0,token='local-fixture')
    thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
    try:
        with sync_playwright() as api:
            browser=api.chromium.launch(channel='chrome');page=browser.new_page()
            model=dict(simple=True,title='离线测试候选',job='fixture',review_id='snapshot',hash='frozen',actions=['approve','second','redistill'],
                       resolutions=[{'resolved_by':'agent','method':'CLI'}],
                       scene_status='场景适配表未生成，出图将按兜底规则。',status='pending',layers=[],history=[],diff=[],scores=[],plan=[],files={'SKILL.md':{'text':'# 测试'}})
            for path,blob in files.items():
                if path.endswith('.jpg'):
                    model['files'][path]={'image':'data:image/jpeg;base64,'+base64.b64encode(blob).decode()}
                elif path.startswith(('references/briefs/','references/slots/')):model['files'][path]={'text':blob.decode()}
            slot=json.loads(files['references/slots/slot-01.json'])
            sent=[]
            def route(req):
                if req.request.method=='POST':sent.append(req.request.post_data_json)
                req.fulfill(json={} if req.request.method=='POST' else model)
            page.route('**/v1/workbench/items/fixture/skill-review',route)
            url=f'http://127.0.0.1:{server.server_port}/skill-review?run=fixture'
            for label,action in [('通过','approve'),('重新蒸馏','redistill')]:
                page.goto(url);expect(page.get_by_role('button')).to_have_count(3)
                expect(page.get_by_role('status').first).to_contain_text('出图将按兜底规则')
                expect(page.locator('.agent-resolution')).to_have_css('color','rgb(165, 38, 38)')
                expect(page.get_by_label('查看场景描述').locator('option:checked')).to_have_text('本位参考图场景：'+slot['scene'])
                expect(page.get_by_alt_text('所选场景参考图')).to_have_attribute('src',model['files'][slot['reference']]['image'])
                copy=page.locator('#brief p').last;copy.click()
                assert page.evaluate('window.getSelection().toString()')==copy.inner_text()
                with page.expect_navigation(), page.expect_response(lambda r:r.request.method=='POST' and r.url.endswith('skill-review')):
                    page.get_by_role('button',name=label,exact=True).click()
                assert sent[-1]=={'action':action,'hash':'frozen','review_id':'snapshot','reviewer':'caoyifan',
                                  **({'reuse_measurements':True,'redistill_reason':''} if action=='redistill' else {})}
            browser.close()
    finally:server.shutdown();server.server_close();thread.join(5)


def test_wait_page_choices_are_snapshot_bound(pipeline):
    from visual_style_agent.pipeline_workers import enqueue
    svc,_,runs,*_=pipeline
    store=svc.store
    with store.transaction():
        job=enqueue(store,runs[1],'distill',runs[1]['config'],runs[1]['snapshot'] | {'revision':100})
        store.db.execute("UPDATE runs SET status='waiting_input',reason='visual_manual_fields' WHERE id=?",(job,))
    notice={'task':'visual_rules','stage':'principles','field_errors':['obs-217：清洁度'],'copy_hits':['清洁度'],'images':[]}
    store.put(job,'visual_manual_fields','current',notice)
    server=APIServer(store.root,port=0,token='test-wait')
    thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
    try:
        with sync_playwright() as api:
            browser=api.chromium.launch(channel='chrome');page=browser.new_page()
            page.goto(f'http://127.0.0.1:{server.server_port}/skill-review?run={job}')
            expect(page.locator('#layers')).to_contain_text('清洁度')
            expect(page.locator('#layers')).to_contain_text('已用 0 tokens')
            expect(page.locator('#scores')).not_to_be_visible()
            with page.expect_response(lambda r:r.url.endswith('/skill-wait')) as response:
                page.get_by_role('button',name='排除来源文案（推荐）').click()
            assert response.value.status==202
            expect(page.locator('#waitChoices')).to_contain_text('已记录选择')
            browser.close()
        record,=store.records(job,'visual_wait_history')
        assert record['method']=='页面' and record['resolved_by']=='user' and record['wait_hash']==digest(notice)
        from visual_style_agent.service import ServiceError
        with pytest.raises(ServiceError):resolve(store,job,digest(notice),'exclude',via='页面')
    finally:
        server.shutdown();server.server_close();thread.join(5)
        with store.transaction():store.db.execute("UPDATE runs SET status='completed' WHERE id=?",(job,))


def test_scene_adaptation_corrections_use_only_measured_products():
    from visual_style_agent.source_copy import CopyCheck,policy
    from visual_style_agent.visual_scenes import correct_adaptation, example_scene, scene_reference
    stats={'雪景户外':[{'number':1,'product':'商品 1（长款、羽绒服）','count':2}],
           '室内场景':[{'number':2,'product':'商品 2（通勤、外套）','count':1}]}
    raw=[{'scene':'金属深色影棚'}, {'scene':'雪景户外','suitable':['羽绒服','清洁度'],
         'unsuitable':['针织衫'],'replacement':'金属深色影棚','products':['商品 99']},
         {'scene':'室内场景','suitable':['薄款'],'unsuitable':['春夏薄款'],'replacement':'白底影棚'}]
    result=correct_adaptation(raw,stats,CopyCheck(policy(['清洁度'])))
    assert set(result['rows'])=={'雪景户外','室内场景','白底影棚'}
    snow=result['rows']['雪景户外']
    assert any('无效' in change for change in result['changes'])
    assert snow=={'suitable':['羽绒服'],'unsuitable':['针织衫'],'replacement':'白底影棚'}
    assert not result['rows']['室内场景']['suitable'] and not result['rows']['室内场景']['unsuitable']
    assert result['changes'] and '自动修正' in result['status']
    ref=scene_reference(stats,result).decode()
    assert all(term in ref for term in ('白底影棚（兜底）','适合的商品（推断）','不适合的商品（推断）','商品 1 × 2'))
    assert all(term not in ref for term in ('商品 99','清洁度','金属深色影棚'))
    slot={'scene':'雪景户外','layout':{'people':[{}]}}
    assert example_scene({'scene':'平面设计底','layout':{'role':'worn','people':[{}]}},{},'')=='白底影棚'
    assert [example_scene(slot,result['rows'],features) for features in ('','女士针织衫','长款连帽羽绒服')]==['白底影棚','白底影棚','雪景户外']


@pytest.mark.parametrize('raw',[None,'坏表',{},[],[None,{'scene':[]}],42])
def test_optional_author_field_accepts_unusable_table(raw):
    from visual_style_agent.domain import VisualAuthor
    from visual_style_agent.source_copy import CopyCheck,policy
    from visual_style_agent.visual_scenes import correct_adaptation
    author=VisualAuthor.model_validate(dict(is_mock=True,sections={'出图步骤':'逐位规划'},brand_style='品牌概要',scene_adaptation=raw))
    result=correct_adaptation(author.scene_adaptation,{},CopyCheck(policy([])))
    assert result['rows']=={} and '出图将按兜底规则' in result['status']


def test_scene_fallback_load_and_publication_contract(pipeline):
    from visual_style_agent.codex_skill import public_members
    from visual_style_agent.skill_acceptance import check_scene_plans
    from visual_style_agent.visual_scenes import fallback,TEST_PRODUCTS
    svc,_,runs,_,draft,published,_=pipeline
    h=read_receipt(draft['distilled']); report=read_receipt(published['report'])
    files=package_files(Path(h['root']))
    entry=files['SKILL.md'].decode()
    assert '## 场景适配表' not in files['references/scenes.md'].decode()
    assert all(t in entry for t in ('1. 识别','2. 查阅','3. 逐位','4. 先给','5. 出图','不要停下来追问，不要报错','回复“出”','版式分布与主图位清单一致，场景与计划一致'))
    assert '同一商品各主图位' not in entry and '| 场景 | 实测商品及款式' not in entry
    assert report['passed'] and all(r['passed'] for r in report['layers'][:3])
    assert '未生成' in report['scene_adaptation']['status'] and 'used_tokens' in report
    assert not svc.store.get(runs[1]['id'],'visual_manual_fields','current')
    calls=svc.store.db.execute("SELECT task,count(*) FROM stages WHERE job IN (?,?) AND task IN ('visual_author','visual_load') GROUP BY task",(runs[1]['id'],runs[-1]['id'])).fetchall()
    assert dict(calls)=={'visual_author':1,'visual_load':1}
    public,_=public_members(files,h['holdout'])
    check_public_text(public)
    plans=report['scene_plans']
    main=h['slots']
    assert all([p['position'] for p in plans[product]]==list(range(1,8)) for product in TEST_PRODUCTS)
    assert all(p['scene']==fallback(p['reference_scene']) and '按兜底' in p['reason'] for p in plans[TEST_PRODUCTS[0]])
    assert check_scene_plans(plans | {TEST_PRODUCTS[1]:plans[TEST_PRODUCTS[1]][:-1]},main)[1]
    asks=[p | {'reason':'请先提供商品信息'} for p in plans[TEST_PRODUCTS[0]]]
    assert check_scene_plans(plans | {TEST_PRODUCTS[0]:asks},main)[1]
    assert not check_scene_plans(plans | {TEST_PRODUCTS[2]:'缺少参考作答'},main)[1]
    assert not check_scene_plans(plans | {TEST_PRODUCTS[1]:[p | {'scene':'雪景户外'} for p in plans[TEST_PRODUCTS[1]]]},main)[1]


@pytest.mark.parametrize('malformed',[False,True])
def test_author_table_flows_through_distill_load_and_review(tmp_path,monkeypatch,malformed):
    from visual_style_agent.pi_runtime import PiRuntime
    from visual_style_agent.skill_review_page import find_review,presentation
    run=PiRuntime.run
    authors=[]
    def respond(runtime,key,task,payload):
        answer=run(runtime,key,task,payload)
        if task=='visual_author':
            stats=payload['measured_scenes']
            authors.append(stats)
            rows=[{'scene':name,'suitable':['外套'],'unsuitable':['薄款'],'replacement':name}
                  for name in stats]
            answer['scene_adaptation']='损坏的可选字段' if malformed else rows+[{'scene':'未采集的布景'}]
        return answer
    monkeypatch.setattr(PiRuntime,'run',respond)
    with fixture_pipeline(tmp_path) as (svc,_,runs,_,draft,published,_):
        h=read_receipt(draft['distilled'])
        files=package_files(Path(h['root']))
        report=read_receipt(published['report'])
        assert report['passed'] and len(authors)==1
        assert not svc.store.get(runs[1]['id'],'visual_manual_fields','current')
        adaptation=report['scene_adaptation']
        assert ('未生成' if malformed else '自动修正') in adaptation['status']
        assert bool(adaptation['rows'])!=malformed
        reference=files['references/scenes.md'].decode()
        assert ('适合的商品（推断）' in reference)!=malformed
        assert '未采集的布景' not in reference
        page=presentation(svc.store,find_review(svc.store,runs[-1]['id']))
        assert page['scene_status']==adaptation['status']


def test_mock_load_reads_product_matches_from_published_scene_table(tmp_path):
    from visual_style_agent.adapters import Tools
    from visual_style_agent.domain import AgentConfig
    from visual_style_agent.engine import Agent
    from visual_style_agent.pi_runtime import PiRuntime
    from visual_style_agent.skill_acceptance import check_scene_plans
    from visual_style_agent.source_copy import CopyCheck,policy
    from visual_style_agent.visual_scenes import TEST_PRODUCTS,correct_adaptation,scene_reference

    scenes=['雪景户外','白底影棚','浅灰影棚','平面设计底','雪景户外','雪景户外','白底影棚']
    layouts=['单人首图','单人正面','正斜双拼','三格信息图','双格人像','单人加卖点小图','斜侧全身']
    stats={scene:[{'number':1,'product':'商品 1（羽绒服）','count':scenes.count(scene)}] for scene in scenes}
    adaptation=correct_adaptation([{'scene':scenes[0],'suitable':['羽绒服'],'unsuitable':['针织衫'],
                                    'replacement':'白底影棚'}],stats,CopyCheck(policy([])))
    main=[{'position':n,'purpose':'product_showcase','rule':f'references/slots/slot-{n:02}.json'} for n in range(1,8)]
    runtime={'references/blueprint.json':json.dumps({'main_image_count':7,'slots':main}),
             'references/scenes.md':scene_reference(stats,adaptation).decode()}
    for row,scene,layout in zip(main,scenes,layouts,strict=True):
        runtime[row['rule']]=json.dumps({'scene':scene,'arrangement':layout,'layout':{'subject':{'x':.1,'y':.1,'width':.8,'height':.8},
            'people':[],'light_direction':'左侧'}})
    agent=Agent(tmp_path/'mock');cfg=AgentConfig(execution='mock');job=agent.create(cfg)
    pi=PiRuntime(agent.store,job,cfg,agent.project,Tools(agent.store,job,cfg))
    try:
        response=pi.run('load','visual_load',{'runtime':runtime,'test_products':list(TEST_PRODUCTS)})
        plans,error=check_scene_plans(response['scene_plans'],main)
        assert response['is_mock'] and not error
        unknown,knit,coat=(plans[product] for product in TEST_PRODUCTS)
        assert all('按兜底' in step['reason'] for step in unknown)
        assert '雪景户外' not in [step['scene'] for step in knit]
        assert [knit[i]['arrangement'] for i in (2,3)]==['正斜双拼','三格信息图']
        assert [step['scene'] for step in coat]==scenes
        assert all('适合栏' in coat[i]['reason'] for i in (0,4,5))
    finally:
        pi.close()
        agent.store.close()
