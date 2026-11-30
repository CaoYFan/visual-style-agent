import json
import subprocess
from pathlib import Path

import pytest
from pydantic import ValidationError

from visual_style_agent.domain import Layout, NeedsInput, PURPOSE_LABELS
from visual_style_agent.measurement_mapping import mapping, migrate
from visual_style_agent.skill_release import _slot_table
from visual_style_agent.visual_distill import infer_categories


def geometry():
    return dict(role='hero',product_views=[],subject=dict(x=.1,y=.05,width=.8,height=.9),whitespace='两侧',
                people=[],background_color='白',light_direction='左上',labels=[],observed='轮廓清晰',inferred='留出边距')


@pytest.mark.parametrize('repair_field',[False,True])
def test_recover_independent_valid_frames_only_from_bound_receipts(tmp_path,repair_field):
    import json
    from visual_style_agent.storage import Store
    from visual_style_agent.visual_measure_review import recover_measured_frames

    layout=geometry() | dict(purpose='product_showcase',background_kind='pure_white',light_kind='studio_soft',crop='garment_only')
    store=Store(tmp_path)
    sources=[{'image_id':ident,'sha256':ident*32} for ident in ('aa','bb')]
    resources=[{'asset_id':s['image_id'],'source_sha256':s['sha256']} for s in sources]
    try:
        store.create('job',{'execution':'custom'},{})
        store.stage_started('job','batch','same-input','visual_measure')
        for call,valid in [('first','aa'),('second','bb')]:
            frames=[{'image_id':s['image_id'],'layout':layout if s['image_id']==valid else {},'source_copy':[]} for s in sources]
            if repair_field:
                frames[0]['layout']=layout | ({'product_views':['three_quarter']} if call=='first' else
                                              {'role':'invalid','product_views':['front','side']})
            text=json.dumps({'is_mock':False,'frames':frames})
            if call=='second':text='```json\n'+text+'\n```'
            store.db.execute('INSERT INTO model_calls VALUES(?,?,?,?,?,?,?)',('job',call,'batch','vision','settled','{}','{}'))
            store.put('job','provider_responses',call,{'model':'vision','stage':'batch','stop_reason':'stop',
                      'text':text})
            store.put('job','model_request_inputs',call,{'input_hash':'same-input','image_resources':resources})
        assert recover_measured_frames(store,'job','batch',list(reversed(sources))) is None
        result=recover_measured_frames(store,'job','batch',sources)
        assert [f['image_id'] for f in result['frames']]==['aa','bb']
        origins=store.get('job','visual_measure_frame_receipts','batch')['origins']
        assert [origins[i]['call_id'] for i in ('aa','bb')]==['first','second']
        if repair_field:
            assert origins['aa']['fields']['product_views']['call_id']=='second'
            assert result['frames'][0]['layout']['product_views']==['front','side']
    finally:
        store.close()


def test_unresolved_batch_allows_other_images_and_holdout_to_be_measured(tmp_path):
    from test_pipeline_workers import album
    from visual_style_agent.pipeline_collection import collect_handoff,load_collection
    from visual_style_agent.storage import Store
    from visual_style_agent.visual_distill import distill

    receipt=collect_handoff(album(tmp_path),tmp_path)
    data=load_collection(receipt)
    seen=[]
    layout=geometry() | dict(purpose='product_showcase',background_kind='pure_white',light_kind='studio_soft',crop='garment_only')
    def model(key,task,payload):
        assert task=='visual_measure'
        seen.extend(s['sha256'] for s in payload['sources'])
        if len(seen)==4:
            raise NeedsInput('model_output_invalid','frames.0.layout.labels.0.kind 标签类型需要补充')
        return {'is_mock':False,'frames':[{'image_id':s['image_id'],'source_copy':[],'layout':layout} for s in payload['sources']]}
    store=Store(tmp_path/'data')
    try:
        with pytest.raises(NeedsInput,match='1 个图组'):
            distill(receipt,tmp_path/'run',model,store=store,job='job',rounds=0)
        assert len(seen)==len(set(seen))==len(data['assets'])
        notice=store.get('job','visual_manual_fields','current')
        assert len(notice['batches'])==1 and notice['images']==seen[:4]
        assert not (tmp_path/'run'/'distill-handoff.json').exists()
    finally:
        store.close()


def test_closed_layout_and_confirmed_legacy_mapping(tmp_path):
    old=geometry() | dict(purpose='product_showcase',background='White background',light_quality='soft studio',crop='full product')
    with pytest.raises(ValidationError) as invalid:Layout.model_validate(old)
    assert ('background_kind',) in {e['loc'] for e in invalid.value.errors()}
    rows={'a':old,'b':old | {'crop':'text-only banner'}}
    proposal=mapping(rows,'v4')
    assert proposal['rows'][0]['values']==dict(purpose='product_showcase',crop='garment_only',background_kind='pure_white',light_kind='studio_soft')
    assert proposal['rows'][1]['unresolved']==['crop']
    with pytest.raises(NeedsInput):migrate(rows,'v4',tmp_path)
    path=tmp_path/'measurement-mappings/v4.json'
    proposal['confirmed']=True
    path.write_text(json.dumps(proposal))
    with pytest.raises(NeedsInput):migrate(rows,'v4',tmp_path)
    proposal['rows'][1]['values']['crop']='detail_closeup'
    path.write_text(json.dumps(proposal))
    converted=migrate(rows,'v4',tmp_path)
    assert Layout.model_validate(converted['a']).background_note=='White background'
    for value,label in PURPOSE_LABELS.items():
        row=dict(position=1,rule='references/slots/slot-01.json')
        slot=dict(purpose=value,layout=converted['a'],reference=None)
        assert _slot_table(dict(main_image_count=1,slots=[row]),{'1':slot}).splitlines()[-1].split('|')[2].strip()==label


def test_inference_repairs_and_renders_only_known_ids():
    rules=[dict(id='r03',instruction='双图并列。')]
    valid={'applicable_rule_ids':['r03'],'adjustments':['为帽檐留白'],'not_applicable':'','uncertain':[]}
    calls=[]
    def model(key,task,payload):
        assert task=='visual_inference' and 'evidence' not in payload
        calls.append(payload)
        if len(calls)==1:return {'inferred':{'帽':valid | {'applicable_rule_ids':['PR-06']},'鞋':valid}}
        if len(calls)==2:return {'inferred':{'帽':valid | {'applicable_rule_ids':[]}}}
        return {'inferred':{'帽':valid}}
    exhausted=[]
    result=infer_categories(model,['帽','鞋'],rules,2,exhausted,[])
    assert not exhausted and calls[1]['categories']==['帽'] and 'r03' in calls[1]['field_errors']['帽']
    assert 'not_applicable' in calls[2]['field_errors']['帽']
    assert result['帽']['description'].startswith('适用规则：r03 双图并列')
    def invalid(*_):return {'inferred':{'帽':valid | {'adjustments':['引用 PR-06 调整']}}}
    assert 'manual_fields' in infer_categories(invalid,['帽'],rules,2,exhausted,[])['帽']
    assert exhausted[0]['target']=='inferred/帽'


def test_noninteractive_import_precedes_any_data_access(tmp_path):
    root=tmp_path/'unused'
    cmd=['./agent','--data-dir',str(root),'skill-review','--import',str(tmp_path/'missing.json')]
    result=subprocess.run(cmd,input='yes\n',text=True,capture_output=True)
    assert result.returncode!=0 and '交互终端' in result.stderr and not root.exists()


def test_export_requires_reviewer_and_personal_confirmation(tmp_path):
    from playwright.sync_api import sync_playwright,expect
    from visual_style_agent.skill_revision import target_label
    base=Path('src/visual_style_agent/workbench')
    model=dict(title='测试候选',job='fixture',review_id='offline',hash='test',actions=['discard'],status='pending',
               scores=[],layers=[],history=[],diff=[],files={'SKILL.md':{'text':'# Fixture'}},plan=[
               dict(target=t,target_label=target_label(t),instruction='核对') for t in ('rules','cards/references/images/slot-05.jpg')])
    html=(base/'skill-review.html').read_text().replace('<script src="/ui/skill-review.js" defer></script>',
        '<script type="application/json" id="snapshot">'+json.dumps(model)+'</script>').replace('</body>',
        '<script>'+(base/'skill-review.js').read_text()+'</script></body>')
    with sync_playwright() as playwright:
        browser=playwright.chromium.launch(channel='chrome')
        page=browser.new_page()
        downloads=[]
        page.on('download',lambda download:downloads.append(download))
        page.set_content(html)
        expect(page.locator('#planItems small')).to_have_text(['视觉规则、光线和背景条件','第 5 位案例卡'])
        page.get_by_role('button',name='作废').click()
        page.locator('#submit').click()
        expect(page.locator('#message')).to_contain_text('填写审核人姓名')
        page.locator('#reviewer').fill('测试审核人')
        page.locator('#submit').click()
        assert not downloads
        page.locator('#personal').check()
        with page.expect_download() as download:page.locator('#submit').click()
        decision=json.loads(Path(download.value.path()).read_bytes())
        assert decision['submitted_via']=='review_page' and decision['exported_at'].endswith('Z')
        assert decision['personal_confirmation'] and decision['reviewer']=='测试审核人'
        browser.close()
