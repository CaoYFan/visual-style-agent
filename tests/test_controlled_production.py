"""Offline controlled production: frozen inputs, real local pixels, explicit human gates."""
import copy
import os
import shutil
import json
import zipfile
from pathlib import Path

import pytest
from PIL import Image
from pydantic import ValidationError

from test_v4_learning import install_collection,policy
from visual_style_agent.domain import AgentConfig,AgentError,NeedsInput,Limits
from visual_style_agent.engine import Agent
from visual_style_agent.skills import load_skill
from visual_style_agent.storage import file_hash,digest,Store
from visual_style_agent.controlled import freeze_selection,verified_selection,scorecard,human_assessment
from visual_style_agent.composition import compose,validate_design
from visual_style_agent.delivery import delivery_summary,export_delivery
from visual_style_agent.model_budget import ModelLedger
from visual_style_agent.pi_runtime import PiRuntime


def config(**values):
    return AgentConfig(width=256,height=256,learning_images=True,require_learning_review=True,controlled_production=True,
                       model_budget=policy(per_request_input_tokens=400000),limits=Limits(image_calls=2),**values)


@pytest.fixture
def prepared(tmp_path,monkeypatch,request):
    install_collection(monkeypatch)
    a=Agent(tmp_path/'data')
    job=a.create(config(reference_count=getattr(request,'param',5)),demo_target=True)
    result=a.run(job);assert result['reason']=='learning_review'
    w=result['waiting'];result=a.decide_learning(job,w['review_id'],{'action':'approve','hash':w['hash']})
    assert result['reason']=='production_selection' and not a.store.records(job,'image_operations')
    artifact=a.store.records(job,'skill_artifacts')[0]
    root=a.root/'jobs'/job/'loaded'/artifact['sha256'];loaded=load_skill(artifact,root)
    selection={'skill_hash':artifact['sha256'],'source_asset_id':loaded['presentation']['templates'][0]['asset_id'],'strategy':'reference_image'}
    yield a,job,loaded,root,selection
    a.close()


def assessment(card,level=4,verdict='pass',conditional=False):
    return {'ratings':{k:level for k in card['weights']},'product_verdict':verdict,'note':'Offline human-input fixture; not a real style validation','conditional_acceptance':conditional}


def test_frozen_reference_actual_pixels_double_gate_and_portable_receipts(prepared,tmp_path):
    a,j,l,root,value=prepared
    assert a.run(j,resume={'source_asset_id':'forged'})['reason']=='production_selection'
    result=a.provide_input(j,production=value)
    assert result['status']=='waiting_confirmation'
    run=a.store.records(j,'generation_runs')[0];selection=verified_selection(a.store,j)
    op=a.store.records(j,'image_operations')[0]
    assert op['payload']['reference_images']==[selection['reference']]
    assert run['plan']['presentation']==selection['presentation']
    assert all(f['status']=='uncertain' for f in run['style_evaluation']['findings'])
    rt=PiRuntime(a.store,j,config(planning_reference_count=0),a.project,None)
    _,images=rt.image_inputs('plan',{'target_asset':{'path':a.store.job(j)['request']['target'],'sha256':selection['target_hash']},'loaded':{'reference_images':[selection['reference']]},'controlled_selection':selection})
    assert [r['role'] for r in images]==['target','reference']
    _,images=rt.image_inputs('evaluate_style',{'reference_asset':selection['reference'],'outputs':run['outputs']})
    assert [r['role'] for r in images]==['style_reference','output']
    review=result['review'];decision={'action':'approve','hash':review['hash']}
    with pytest.raises(AgentError,match='assessment'):a.decide(j,review['id'],decision)
    for level,verdict in [(4,'fail'),(4,'uncertain'),(2,'pass')]:
        with pytest.raises(AgentError,match='threshold'):a.decide(j,review['id'],decision|{'assessment':assessment(run['style_card'],level,verdict)})
    result=a.decide(j,review['id'],decision|{'assessment':assessment(run['style_card'])})
    assert result['status']=='completed'
    summary=delivery_summary(a.store,j)
    assert summary['flow_complete'] and summary['style_acceptance']['score']==100 and summary['real_effects_validated'] is False
    exported=export_delivery(a.store,j)
    with zipfile.ZipFile(exported['archive']) as z:
        assert any(n.startswith('receipts/') for n in z.namelist()) and any(n.startswith('base/') for n in z.namelist())
    # A final image cannot acquire new provenance just by rewriting its hash.
    receipt=a.store.get(j,'compositions',run['composition_id']);receipt['inputs']['selection']['target_hash']='changed'
    a.store.put(j,'compositions',run['composition_id'],receipt)
    with pytest.raises(AgentError,match='receipt'):delivery_summary(a.store,j)


@pytest.mark.parametrize('prepared',[1],indirect=True)
def test_label_only_revision_reuses_raw_image_without_new_remote_submission(prepared):
    a,j,l,root,value=prepared
    first=a.provide_input(j,production=value);review=first['review'];old=review['bundle']['run']
    a.decide(j,review['id'],{'action':'changes','hash':review['hash'],'feedback':'Only repair the label layer'})
    assert a.store.job(j)['reason']=='production_selection'
    stage=a.store.records(j,'image_operations')[0]['stage_run_id'] if 'stage_run_id' in a.store.records(j,'image_operations')[0] else next(r['key'] for r in a.store.db.execute("SELECT key FROM records WHERE job=? AND kind='image_operations'",(j,)))
    before=a.store.counters(j)['image_calls']
    second=a.provide_input(j,production=value|{'strategy':'label_repair','base_stage':stage})
    assert second['status']=='waiting_confirmation'
    assert a.store.counters(j)['image_calls']==before and len(a.store.records(j,'image_operations'))==1
    runs=a.store.records(j,'generation_runs');assert len(runs)==2 and runs[-1]['id']!=old['id']
    assert delivery_summary(a.store,j)['generations'][-1]['base_outputs']==old['base_outputs']


def test_local_composition_preserves_target_pixels_and_is_replay_safe(prepared,tmp_path):
    a,j,l,root,value=prepared
    target=Path(a.store.job(j)['request']['target'])
    with Image.open(target) as im:size=im.size
    mask=tmp_path/'mask.png';Image.new('L',size,255).save(mask)
    selection=freeze_selection(a.store,j,value|{'strategy':'composite','mask':str(mask),'background_color':'#eee'},l,root)
    asset={'path':str(target),'sha256':file_hash(target)}
    result,receipt=compose(a.store,j,'local',selection,asset,256,256,True)
    assert receipt['remote_image_calls']==0 and receipt['transform']['method'].startswith('source RGB')
    transform=receipt['transform'];x,y=transform['offset'];w,h=transform['output_size']
    with Image.open(target) as image:expected=image.convert('RGB').resize((w,h),Image.Resampling.LANCZOS)
    with Image.open(result['outputs'][0]['path']) as image:assert image.crop((x,y,x+w,y+h)).tobytes()==expected.tobytes()
    assert compose(a.store,j,'local',selection,asset,256,256,True)[1]==receipt
    before=a.store.counters(j).get('image_calls',0)
    assert a.provide_input(j,production=value|{'strategy':'composite','mask':str(mask),'background_color':'#eee'})['status']=='waiting_confirmation'
    assert a.store.counters(j).get('image_calls',0)==before
    assert delivery_summary(a.store,j)['generations'][0]['base_outputs']==[]
    Image.new('RGB',(10,10),'red').save(mask)
    bad=copy.deepcopy(selection);bad['mask']={'path':str(mask),'sha256':file_hash(mask)}
    with pytest.raises(NeedsInput,match='grayscale'):compose(a.store,j,'bad',bad,asset,256,256,True)


def test_unsupported_capabilities_and_template_or_target_changes_stop_before_submit(prepared,tmp_path):
    a,j,l,root,value=prepared
    for strategy in ('masked_edit','try_on'):
        with pytest.raises(NeedsInput,match='no verified'):a.provide_input(j,production=value|{'strategy':strategy})
    assert not a.store.records(j,'image_operations')
    freeze_selection(a.store,j,value,l,root)
    other=l['presentation']['templates'][1]['asset_id']
    with pytest.raises(AgentError,match='frozen'):freeze_selection(a.store,j,value|{'source_asset_id':other},l,root)
    different=tmp_path/'different.png';Image.new('RGB',(32,32),'green').save(different)
    with pytest.raises(AgentError,match='frozen'):a.provide_input(j,target=str(different))


def latin_font():
    # 同一测试在 macOS 与 Linux 都能跑：Arial 不存在时用 DejaVu Sans。
    font=next((p for p in (Path('/System/Library/Fonts/Supplemental/Arial.ttf'),Path('/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf')) if p.is_file()),None)
    if font is None:pytest.skip('本机没有可用的测试字体')
    return font


def test_deterministic_labels_validate_font_color_and_overflow(tmp_path):
    font=latin_font()
    label={'box':{'x':.05,'y':.05,'width':.5,'height':.2},'text':'OWN','font_height_ratio':.05,'foreground':'white','background':'#13507a','shape':'rectangle','alignment':'left','font_weight':'bold','hierarchy':'primary'}
    selection={'presentation':{'labels':[label]},'font':{'path':str(font),'sha256':file_hash(font)}}
    validate_design(selection,256,256)
    label['text']='X'*500
    with pytest.raises(NeedsInput,match='overflows'):validate_design(selection,256,256)
    label['text']='OWN';label['foreground']='like the source'
    with pytest.raises(NeedsInput,match='known color'):validate_design(selection,256,256)
    label['foreground']='white';label['shape']='unknown'
    with pytest.raises(NeedsInput,match='supported design'):validate_design(selection,256,256)


@pytest.mark.parametrize('change',[{'require_learning_review':False},{'model_budget':None},{'output_count':2}])
def test_controlled_config_cannot_disable_review_budget_or_expand_outputs(change):
    data=config().model_dump()|change
    with pytest.raises(ValidationError):AgentConfig.model_validate(data)


def test_human_score_cannot_hide_wrong_product_or_posthoc_na():
    card={'weights':{'composition':25,'model':20,'labels':20,'background':15,'lighting':10,'detail':10},'limited_adaptation':False,'selection_hash':'frozen'}
    good=assessment(card)
    assert human_assessment(card,good)['score']==100
    assert not human_assessment(card,good|{'product_verdict':'fail'})['eligible']
    assert human_assessment(card,assessment(card,3,conditional=True))['status']=='conditional'
    for bad in [good|{'ratings':{'composition':4}},good|{'ratings':{k:True for k in card['weights']}},good|{'note':''}]:
        with pytest.raises(AgentError):human_assessment(card,bad)
    card['limited_adaptation']=True
    assert not human_assessment(card,good)['eligible']
    assert human_assessment(card,good|{'conditional_acceptance':True})['status']=='conditional'


def test_round_budget_survives_new_connection_and_blocks_siblings_unknown_and_count(tmp_path):
    root=tmp_path/'data';a=Agent(root);c=config(total_token_limit=1000)
    first=a.create(c);a.store.status(first,'completed')
    second=a.create(c,request_extra={'budget_parent':first});a.store.status(second,'completed')
    other=a.create(c)
    a.close();store=Store(root);ledger=ModelLedger(store)
    def reserve(job,call):ledger.reserve(job,call,call,c.model_id,10,100,c.model_budget,c.limits)
    reserve(first,'one')
    with pytest.raises(NeedsInput,match='previous'):reserve(second,'two')
    reserve(other,'other') # another brand/round has its own capacity
    ledger.settle(first,'one',{'model':c.model_id,'prompt_tokens':800,'completion_tokens':100})
    assert ledger.total_tokens(second)['remaining']==100
    with pytest.raises(NeedsInput,match='total'):reserve(second,'two')
    assert ledger.total_tokens(second)['round_id']==first
    store.close()


def test_api_template_selection_queue_isolation_and_shared_child_budget(server,monkeypatch):
    import base64
    from io import BytesIO
    from test_api import call,submit,ready_batch,drain
    from visual_style_agent.adapters import ScopedPlatform
    from test_v4_learning import collection
    original=ScopedPlatform.collect
    def collect(platform,ident):
        product=original(platform,ident);collection(product);return product
    monkeypatch.setattr(ScopedPlatform,'collect',collect)
    batch=ready_batch(server,submit(server,items=['mock://catalog/A/shoes/one','mock://catalog/B/shoes/two'],config=config(reference_count=1).model_dump()))
    results=drain(server);assert len(results)==2 and all(r['reason']=='learning_review' for r in results)
    ident=results[0]['id'];base='/v1/runs/'+ident
    def detail():return call(server,'GET',base)[1]
    run=detail();review=run['learning_reviews'][-1]
    assert call(server,'POST',base+'/learning-reviews/'+review['id']+'/decision',{'action':'approve','hash':review['hash']},key='accept-learning',version=run['version'])[0]==202
    assert drain(server)[0]['reason']=='target_input'
    data=BytesIO();Image.new('RGB',(140,150),'#8c8e77').save(data,'PNG')
    asset=call(server,'POST','/v1/assets',{'data':base64.b64encode(data.getvalue()).decode()},key='own-product')[1]
    run=detail();assert call(server,'POST',base+'/inputs',{'target_asset':asset['id']},key='target',version=run['version'])[0]==202
    assert drain(server)[0]['reason']=='production_selection'
    templates=call(server,'GET',base+'/presentation')[1];t=templates['templates'][0]
    assert call(server,'GET',t['full_preview_url'])[0]==200
    assert call(server,'GET','/v1/production-capabilities')[1]['try_on'] is False
    selected={'skill_hash':templates['skill_hash'],'source_asset_id':t['asset_id'],'strategy':'try_on'}
    run=detail();assert call(server,'POST',base+'/inputs',{'production':selected},key='unsupported',version=run['version'])[0]==202
    assert drain(server)[0]['reason']=='provider_capability'
    assert not detail()['external_operations']
    run=detail();assert call(server,'POST',base+'/inputs',{'production':selected|{'strategy':'reference_image'}},key='select',version=run['version'])[0]==202
    assert drain(server)[0]['status']=='waiting_confirmation'
    run=detail();image_review=run['reviews'][-1]
    assert call(server,'POST',base+'/reviews/'+image_review['id']+'/decision',{'action':'approve','hash':image_review['hash']},key='missing-assessment',version=run['version'])[0]>=400
    assert call(server,'POST','/v1/generations',{'source_run_id':ident,'skill_hash':templates['skill_hash'],'config':{'execution':'mock'}},key='no-policy-bypass')[0]==400
    status,child,_=call(server,'POST','/v1/generations',{'source_run_id':ident,'skill_hash':templates['skill_hash']},key='shared-child')
    assert status==202 and child['run']['snapshot']['budget_parent']==ident
    assert drain(server)[0]['reason']=='learning_review'
    child_detail=call(server,'GET','/v1/runs/'+child['run']['id'])[1]
    assert child_detail['model_budget']['total_tokens']['round_id']==run['model_budget']['total_tokens']['round_id']
    assert call(server,'GET','/v1/runs/'+results[1]['id'])[1]['reason']=='learning_review'

from test_api import server


def test_actual_label_layer_repair_keeps_base_and_uses_only_approved_copy(tmp_path,monkeypatch):
    install_collection(monkeypatch)
    original=PiRuntime.validate_result
    def with_label(runtime,task,result,payload):
        result=copy.deepcopy(result)
        if task=='observe':
            for frame in result.get('presentation',[]):
                frame['labels']=[{'box':{'x':.02,'y':.02,'width':.6,'height':.15},'kind':'selling_point','text':'SOURCE CLAIM','legibility':'readable',
                                  'foreground':'white','background':'#145382','shape':'rectangle','alignment':'left','hierarchy':'primary','font_weight':'bold','font_height_ratio':.035}]
        return original(runtime,task,result,payload)
    monkeypatch.setattr(PiRuntime,'validate_result',with_label)
    font=str(latin_font())
    a=Agent(tmp_path/'labels')
    try:
        j=a.create(config(reference_count=1,label_font=font),demo_target=True)
        r=a.run(j);w=r['waiting'];a.decide_learning(j,w['review_id'],{'action':'approve','hash':w['hash']})
        artifact=a.store.records(j,'skill_artifacts')[0];loaded=load_skill(artifact)
        value={'skill_hash':artifact['sha256'],'source_asset_id':loaded['presentation']['templates'][0]['asset_id'],'strategy':'reference_image','labels':[{'index':0,'text':'OWN COPY'}]}
        first=a.provide_input(j,production=value);assert first['status']=='waiting_confirmation'
        review=first['review'];run=review['bundle']['run'];op=a.store.records(j,'image_operations')[0]
        assert 'SOURCE CLAIM' not in op['payload']['plan']['prompt'] and 'OWN COPY' not in op['payload']['plan']['prompt']
        assert run['base_outputs'][0]['sha256']!=run['outputs'][0]['sha256']
        receipt=a.store.get(j,'compositions',run['composition_id']);assert receipt['layers'][0]['text']=='OWN COPY'
        a.decide(j,review['id'],{'action':'changes','hash':review['hash'],'feedback':'Shorten the label to OK'})
        second=a.provide_input(j,production=value|{'strategy':'label_repair','base_stage':op['stage'],'labels':[{'index':0,'text':'OK'}]})
        assert second['status']=='waiting_confirmation'
        updated=second['review']['bundle']['run']
        assert a.store.records(j,'image_operations')==[op] and a.store.counters(j)['image_calls']==1
        assert updated['outputs'][0]['sha256']!=run['outputs'][0]['sha256']
        assert updated['base_outputs']==run['base_outputs']
        assert delivery_summary(a.store,j)['generations'][-1]['composition_id']==updated['composition_id']
        # High style ratings cannot hide a recorded garment defect.
        from visual_style_agent.review import validate_decision
        fake=copy.deepcopy(second['review']);fake['bundle']['run']['evaluation']['checks']=[{'aspect':'structure','status':'mismatch'}];fake['hash']=digest(fake['bundle'])
        with pytest.raises(AgentError,match='product mismatch'):
            validate_decision(fake,{'action':'approve','hash':fake['hash'],'assessment':assessment(updated['style_card'])})
    finally:a.close()


def test_shared_round_counts_and_unknown_waivers_never_reset_usage(tmp_path):
    a=Agent(tmp_path/'ledger');c=config(total_token_limit=20000)
    first=a.create(c);a.store.status(first,'completed');second=a.create(c,request_extra={'budget_parent':first})
    ledger=ModelLedger(a.store)
    ledger.consume_image(first,2);ledger.consume_image(second,99)
    with pytest.raises(NeedsInput,match='Shared'):ledger.consume_image(second,99)
    ledger.reserve(first,'lost','style','mock-style-v1',10,100,c.model_budget,c.limits)
    with pytest.raises(NeedsInput):ledger.settle(first,'lost',{})
    with pytest.raises(NeedsInput,match='previous'):ledger.reserve(second,'other','style','mock-style-v1',10,100,c.model_budget,c.limits)
    before=ledger.total_tokens(second)
    ledger.allow_unknown(first,'lost','Explicit test fixture waiver; preserve reserved capacity')
    assert ledger.total_tokens(second)==before and before['reserved']>0
    a.close()


def test_browser_controlled_template_selection_scorecard_and_responsive_review(tmp_path,monkeypatch):
    import threading
    from playwright.sync_api import sync_playwright,expect
    from visual_style_agent.api import APIServer
    from visual_style_agent.links import probe_url
    from visual_style_agent.adapters import ScopedPlatform
    from test_v4_learning import collection
    from test_api import TOKEN
    original=ScopedPlatform.collect
    def collect(platform,ident):
        product=original(platform,ident);collection(product);return product
    monkeypatch.setattr(ScopedPlatform,'collect',collect)
    server=APIServer(tmp_path/'browser',port=0,token=TOKEN,validator=probe_url,with_worker=True)
    thread=threading.Thread(target=server.serve_forever,kwargs={'poll_interval':.05},daemon=True);thread.start()
    try:
        with sync_playwright() as playwright:
            browser=playwright.chromium.launch(channel='chrome',headless=True)
            page=browser.new_page(viewport={'width':1440,'height':1080});errors=[]
            page.on('pageerror',lambda e:errors.append(str(e)))
            page.route('**/*',lambda route:route.continue_() if route.request.url.startswith(f'http://127.0.0.1:{server.server_port}/') else route.abort())
            page.goto(f'http://127.0.0.1:{server.server_port}/operator')
            page.locator('#token').fill(TOKEN);page.get_by_role('button',name='连接工作台').click()
            expect(page.locator('#app')).to_be_visible()
            cfg=tmp_path/'controlled.json';cfg.write_text(config(reference_count=1).model_dump_json())
            page.get_by_role('button',name='＋ 新建任务').click();page.locator('#run-config').set_input_files(str(cfg))
            expect(page.locator('#config-label')).to_contain_text('已载入')
            page.locator('#links').fill('mock://catalog/Control/shoes/one');page.get_by_role('button',name='校验并提交').click()
            page.get_by_role('button',name='接受学习包',exact=True).wait_for(timeout=30000);page.get_by_role('button',name='接受学习包',exact=True).click()
            page.locator('#action-form').get_by_role('button',name='确认提交').click()
            page.get_by_role('button',name='补充我的商品图').wait_for(timeout=30000)
            target=tmp_path/'target.png';Image.new('RGB',(160,180),'#948671').save(target)
            page.get_by_role('button',name='补充我的商品图').click();page.locator('#target-file').set_input_files(str(target))
            page.locator('#action-form').get_by_role('button',name='确认提交').click()
            page.get_by_role('button',name='选择模板与制作方式').wait_for(timeout=30000);page.get_by_role('button',name='选择模板与制作方式').click()
            expect(page.locator('#production-dialog')).to_be_visible();expect(page.locator('#template-preview img')).to_have_count(2)
            evidence=tmp_path/'screenshots';evidence.mkdir()
            page.screenshot(path=str(evidence/'template-desktop.png'))
            page.get_by_role('button',name='冻结并继续').click()
            expect(page.locator('#style-comparison')).to_be_visible(timeout=30000)
            expect(page.locator('#style-comparison .comparison-grid img')).to_have_count(3)
            page.wait_for_function("[...document.querySelectorAll('#style-comparison .comparison-grid img')].every(i=>i.complete&&i.naturalWidth>0)")
            page.screenshot(path=str(evidence/'review-desktop.png'),full_page=True)
            page.get_by_role('button',name='接受这张图片',exact=True).click()
            expect(page.locator('#style-assessment')).to_be_visible()
            page.locator('#action-form').get_by_role('button',name='确认提交').click()
            expect(page.locator('#action-error')).to_contain_text('人工验收')
            page.set_viewport_size({'width':390,'height':844})
            page.screenshot(path=str(evidence/'assessment-mobile.png'),full_page=True)
            assert page.evaluate('document.documentElement.scrollWidth<=innerWidth')
            assert not page.locator('#style-ratings select').evaluate_all('(items)=>items.some(e=>e.value!=="")')
            page.locator('#feedback').fill('MOCK 人工输入，仅验证双门槛交互，不证明真实效果。')
            page.locator('#product-verdict').select_option('pass')
            for choice in page.locator('#style-ratings select').all():choice.select_option('4')
            page.locator('#action-form').get_by_role('button',name='确认提交').click()
            expect(page.locator('#detail .badge').first).to_have_text('已完成',timeout=30000)
            expect(page.locator('#style-comparison')).to_contain_text('人工验收 100 分')
            page.screenshot(path=str(evidence/'review-mobile.png'),full_page=True)
            # Local visual lint: no small UI text, missing alternatives or overflowing controls.
            lint=page.evaluate('''()=>{
              const errors=[];
              for(const e of document.querySelectorAll('button,input,select,textarea')){
                if(!e.getClientRects().length)continue;
                if(e.getBoundingClientRect().right>innerWidth+1)errors.push('control-overflow');
                if(parseFloat(getComputedStyle(e).fontSize)<12)errors.push('tiny-control');
              }
              for(const i of document.images)if(!i.alt)errors.push('missing-alt');
              return errors;
            }''')
            assert not lint and not errors,(lint,errors)
            if os.environ.get('VSA_UI_EVIDENCE_DIR'):
                shutil.copytree(evidence,Path(os.environ['VSA_UI_EVIDENCE_DIR']),dirs_exist_ok=True)
            browser.close()
    finally:server.shutdown();server.server_close();thread.join(timeout=3)
