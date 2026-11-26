import pytest
import hashlib
import re
import subprocess
import threading
from pathlib import Path

from PIL import Image
from playwright.sync_api import sync_playwright,expect

from test_api import server,call,TOKEN,submit,ready_batch,drain
from visual_style_agent.api import APIServer
from visual_style_agent.links import probe_url


def test_v2_workbench_pending_start_and_accepted_skill_download(tmp_path):
    server=APIServer(tmp_path/'data',port=0,token=TOKEN,validator=probe_url,with_worker=True)
    thread=threading.Thread(target=server.serve_forever,kwargs={'poll_interval':.05},daemon=True);thread.start()
    try:
        with sync_playwright() as playwright:
            browser=playwright.chromium.launch(channel='chrome',headless=True)
            page=browser.new_page(viewport={'width':1440,'height':1000});origin=f'http://127.0.0.1:{server.server_port}/'
            errors=[];page.on('pageerror',lambda error:errors.append(str(error)))
            page.route('**/*',lambda route:route.continue_() if route.request.url.startswith(origin) else route.abort())
            page.goto(origin+"operator");page.locator('#token').fill(TOKEN);page.get_by_role('button',name='连接工作台').click()
            page.get_by_role('button',name='＋ 新建任务').click();page.locator('#links').fill('mock://catalog/Alpha/shoes/one')
            page.locator('#workflow-v2').check();expect(page.locator('#own-product')).to_be_visible()
            config=tmp_path/'v2.json';config.write_text('{"production_workflow_version":2,"width":128,"height":128}')
            page.locator('#run-config').set_input_files(str(config));expect(page.locator('#config-label')).to_contain_text('v2.json')
            page.get_by_role('button',name='校验并提交').click()
            start=page.get_by_role('button',name='确认启动');expect(start).to_be_visible(timeout=30000)
            page.screenshot(path=str(tmp_path/'v2-desktop.png'),full_page=True);start.click()
            expect(page.get_by_role('heading',name='Skill 质检摘要')).to_be_visible(timeout=30000)
            page.set_viewport_size({'width':390,'height':844});page.screenshot(path=str(tmp_path/'v2-mobile.png'),full_page=True)
            assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
            page.get_by_role('button',name='接受学习包',exact=True).click()
            page.locator('#action-form').get_by_role('button',name='确认提交').click()
            download=page.get_by_role('button',name='下载 Skill');expect(download).to_be_visible(timeout=30000)
            with page.expect_download() as pending:download.click()
            assert pending.value.suggested_filename=='alpha-meigong.skill'
            business=browser.new_page(viewport={'width':1440,'height':1000})
            business.on('pageerror',lambda error:errors.append(str(error)))
            writes=[]
            business.on('request',lambda request:writes.append(request.url) if request.method=='POST' else None)
            business.goto(origin)
            expect(business.get_by_role('heading',name='任务总览')).to_be_visible()
            expect(business.locator('#token')).to_have_count(0)
            expect(business.locator('#queue')).not_to_contain_text('Alpha')
            business.get_by_role('link',name='全部 Skill').click()
            expect(business.locator('#overview')).to_be_hidden()
            expect(business.locator('.cover-card')).to_have_count(0)
            business.set_viewport_size({'width':390,'height':844})
            business.get_by_role('link',name='全部生成的效果图').click()
            expect(business.get_by_role('heading',name='生成效果图',exact=True)).to_be_visible()
            assert business.evaluate('document.documentElement.scrollWidth <= innerWidth')
            assert writes == [origin+'v1/workbench/session']
            assert not errors
            browser.close()
    finally:server.shutdown();server.server_close();thread.join()


def test_static_shell_has_no_credentials_and_all_data_stays_authenticated(server):
    status,data,headers=call(server,'GET','/',auth=False)
    assert status==200 and TOKEN.encode() not in data and b'/ui/business.js' in data
    assert b'/ui/app.js' in call(server,'GET','/operator',auth=False)[1]
    assert call(server,'GET','/v1/workbench',auth=False)[0]==401
    assert call(server,'GET','/v1/workbench/skills',auth=False)[0]==401
    assert "frame-ancestors 'none'" in headers['Content-Security-Policy']
    assert "script-src 'self'" in headers['Content-Security-Policy']
    assert call(server,'GET','/ui/app.js',auth=False)[0]==200
    assert call(server,'GET','/v1/snapshot',auth=False)[0]==401
    assert call(server,'GET','/',auth=False,headers={'Host':'attacker.example'})[0]==403
    assert call(server,'GET','/ui/../.env')[0]==404


def test_business_overview_submits_collection_without_models(tmp_path, monkeypatch):
    from test_playwright_collection import fake_driver
    from visual_style_agent.storage import file_hash, write_json
    from visual_style_agent.tmall import TmallPlatform

    monkeypatch.setenv('VSA_TMALL_LIVE_ENABLED', '1')
    monkeypatch.setenv('VSA_RELAY_LIVE_ENABLED', '0')
    monkeypatch.setenv('VSA_TMALL_PROFILE',str(tmp_path/'profile'))
    seed='https://detail.tmall.com/item.htm?id=1234567890'
    cookies=[]
    checks=[]
    launches=[]
    class Page:
        url='about:blank'
        def set_default_timeout(self,timeout):pass
        def goto(self,url,**settings):
            from types import SimpleNamespace
            self.url=url
            return SimpleNamespace(status=200)
        def evaluate(self,script):
            if 'detail_restricted' in script:return {'url':self.url,'login':not cookies}
            if 'SiteNavLogin' in script:return 'fixture-nick' if cookies else ''
            raise AssertionError('Unexpected page evaluation')
        def is_closed(self):return False
        def close(self):pass
    launches=fake_driver(monkeypatch,cookies,Page)

    def validate(platform,url,*,session,preopened=False):
        assert url == seed and preopened
        checks.append(url)
        return {'status':'valid','reason':'tmall_product_evidence','identity':{
            'brand':{'namespace':'tmall','name':'实采验证'},'category':'鞋履','product_id':'1234567890'}}

    monkeypatch.setattr(TmallPlatform,'validate_url',validate)

    def collect(platform, *, session=None):
        assert session.identity is not None
        assert platform.options['seed_url'] == seed
        assert platform.options['discovery_count'] == 5
        directory=platform.directory
        directory.mkdir(parents=True)
        products=[]
        for index in range(5):
            number=str(1234567890+index)
            image=directory/(number+'.png')
            Image.new('RGB',(24,24),(index*20,30,40)).save(image)
            sha=file_hash(image)
            source='https://detail.tmall.com/item.htm?id='+number
            products.append({'id':number if index else 'seed','brand':'实采验证','category':'鞋履','series':'unspecified',
                'source_url':source,'sha256':sha,'asset':str(image),'is_mock':False})
            write_json(image.with_suffix('.source.json'),{'asset_sha256':sha,'source_url':source,'title':'实采商品',
                'gallery':[{'path':str(image),'sha256':sha,'role':'main'}]})
        receipt={'products':products}
        write_json(directory/'reference-set.json',receipt)
        return receipt

    monkeypatch.setattr(TmallPlatform,'collect_reference_set',collect)
    server=APIServer(tmp_path/'data',port=0,token=TOKEN,with_worker=True)
    thread=threading.Thread(target=server.serve_forever,kwargs={'poll_interval':.05},daemon=True)
    thread.start()
    try:
        with sync_playwright() as playwright:
            browser=playwright.chromium.launch(channel='chrome',headless=True)
            page=browser.new_page(viewport={'width':390,'height':844})
            origin=f'http://127.0.0.1:{server.server_port}'
            page.goto(origin)
            link=page.get_by_label('商品链接',exact=True)
            submit_button=page.get_by_role('button',name='加入采集队列')
            expect(submit_button).to_be_visible()
            expect(page.locator('#token, input[type=file]')).to_have_count(0)
            assert page.evaluate("fetch('/v1/snapshot').then(r => r.status)") == 401
            # 启动付费蒸馏不是工作台 cookie 可执行的操作，必须持有 Bearer 授权。
            assert page.evaluate("""fetch('/v1/workbench/items/any/distill',{method:'POST',headers:{'Content-Type':'application/json','Idempotency-Key':'x'},
                body:'{}'}).then(r => r.status)""") == 401
            assert call(server,'POST','/v1/workbench/session',auth=False,headers={'Origin':'https://outside.invalid'})[0]==403

            link.fill('mock://catalog/QueueTest/footwear/seed')
            submit_button.click()
            expect(page.locator('#collection-error')).to_contain_text('天猫商品详情页链接')
            assert call(server,'GET','/v1/batches')[1]['batches']==[]
            link.fill(seed+'&ali_refid=fixture')
            with page.expect_response(lambda response:response.url==origin+'/v1/workbench/collections') as accepted:
                submit_button.click()
            assert accepted.value.status == 202
            expect(link).to_have_value('')
            expect(page.locator('#collection-pending')).to_contain_text('请在弹出的天猫窗口中登录',timeout=10000)
            expect(page.get_by_role('button',name='打开天猫登录')).to_have_count(0)
            page.screenshot(path=tmp_path/'workbench-login-mobile.png')
            assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
            cookies.append({'name':'tracknick','value':'fixture-nick','domain':'.taobao.com'})
            expect(page.locator('#queue')).to_contain_text('实采验证 鞋履',timeout=12000)
            # 只完成采集不算任务完成：显示完整六节点，蒸馏等待授权，不会自动花费。
            expect(page.locator('#queue .state')).to_have_text('待蒸馏',timeout=12000)
            assert checks==[seed] and sum(name=='launch' for name,_ in launches)==1
            route=page.locator('#workflow .route li')
            expect(route).to_have_count(5)
            expect(route.locator('strong')).to_have_text(['任务准备','链接校验','素材采集','风格蒸馏','Skill 审核'])
            expect(route.locator('small')).to_have_text(['已完成','已通过',re.compile(r'^已采集 \d+/\d+$'),'已采集，待蒸馏','未开始'])
            expect(page.locator('#workflow [aria-current=step]')).to_have_attribute('data-phase','learn')
            expect(page.locator('#workflow .task-outputs')).to_be_visible()
            expect(page.locator('#queue-summary')).to_contain_text('已完成0')
            chain_ui(page,server)
            run=call(server,'GET','/v1/runs')[1]['runs'][0]
            assert run['status']=='completed' and run['model_budget']['calls']==[]
            assert not run['provider_usage'] and len(run['artifacts'])==5
            assert all(artifact['kind']=='reference' for artifact in run['artifacts'])
            item=accepted.value.json()['items'][0]['id']
            assert call(server,'DELETE',f'/v1/workbench/items/{item}',{'junk':True})[0]==400
            assert call(server,'DELETE','/v1/workbench/items/unknown',{})[0]==404
            page.set_viewport_size({'width':1280,'height':900})
            page.screenshot(path=tmp_path/'workbench-completed-desktop.png')
            assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
            page.get_by_role('link',name='全部生成的效果图').click()
            page.get_by_role('button',name='查看实采验证采集原图').click()
            expect(page.locator('.gallery img').first).to_have_attribute('src',re.compile(r'^blob:'))
            assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
            page.goto(origin)
            expect(page.locator('#queue')).to_contain_text('实采验证 鞋履',timeout=10000)
            page.once('dialog',lambda dialog:dialog.accept())
            page.locator('#queue').get_by_role('button',name='删除').click()
            expect(page.locator('#queue')).to_contain_text('当前还没有采集任务')
            after=call(server,'GET','/v1/runs')[1]['runs'][0]
            assert after['status']=='completed' and after['artifacts']==run['artifacts']
            assert call(server,'GET',f"/v1/workbench/runs/{run['id']}")[0]==404
            browser.close()
    finally:
        server.shutdown();server.server_close();thread.join()


def chain_ui(page,server):
    """蒸馏后的三个人工操作：token 授权、生成效果图、最终确认，各自只在对应状态出现并提交用户填写的内容。"""
    import json
    state={'chain_state':'distill_paused','token_gate':{'run_id':'run-d','used':2_000_100,'reserved':0,'ceiling':2_000_000,'max_total':4_000_000,'max_add':2_000_000}}
    posts=[]
    def detail(route):
        # 页面的同源 cookie 请求换成 Bearer 读取真实详情，再叠加待测状态。
        from urllib.parse import urlsplit
        data=call(server,'GET',urlsplit(route.request.url).path+'?view=collection')[1]
        if data.get('collection_only'):data|=state
        route.fulfill(status=200,content_type='application/json',body=json.dumps(data))
    def write(route):
        posts.append((route.request.url.rsplit('/',1)[-1],json.loads(route.request.post_data)))
        route.fulfill(status=202,content_type='application/json',body='{}')
    runs=re.compile(r'/v1/workbench/runs/[^/?]+(\?.*)?$')
    page.route(runs,detail)
    for action in ('tokens','effects','final-review','redistill','effect-cancel'):page.route('**/v1/workbench/items/*/'+action,write)
    workflow=page.locator('#workflow')
    expect(workflow).to_contain_text('已达 token 上限',timeout=10000)
    expect(workflow).to_contain_text('已使用 2,000,100 / 上限 2,000,000')
    workflow.get_by_label('追加 tokens').fill('300000')
    with page.expect_response(lambda r:r.request.method=='POST' and '/v1/workbench/items/' in r.url):
        workflow.get_by_role('button',name='允许继续').click()
    assert posts[-1]==('tokens',{'add_tokens':300000})
    state.clear();state.update(chain_state='skill_review', skill_review={'id':'review-1','hash':'skill-hash','status':'pending'})
    skill_route='**/v1/workbench/items/*/skill'
    skill={'review':{'id':'review-1','hash':'skill-hash','status':'pending'},'artifact':{'sha256':'abc'},
           'rules':[],'recipes':[],'templates':[],'usage':[],'risks':[],'processing_log':[]}
    page.route(skill_route,lambda route:route.fulfill(json=skill))
    panel=workflow.get_by_role('region',name='Skill 审核')
    expect(panel.locator('.audit-stat-grid strong')).to_have_text(['0','0','0'],timeout=10000)
    expect(panel.get_by_role('button',name='返修',exact=True)).to_be_enabled()
    expect(workflow.get_by_role('region',name='生成参考效果图')).to_have_count(0)
    page.once('dialog',lambda dialog:dialog.dismiss())
    panel.get_by_role('button',name='拒绝').click()
    assert posts[-1][0]=='tokens'
    panel.get_by_role('button',name='返修',exact=True).click()
    expect(panel.get_by_role('button',name='提交返修')).to_be_disabled()
    panel.get_by_label('返修意见').fill('核对标签字重')
    panel.get_by_label('重新观察已冻结的图片').check()
    page.route('**/v1/workbench/items/*/skill-review',write)
    with page.expect_response(lambda r:r.request.method=='POST' and r.url.endswith('/skill-review')):
        panel.get_by_role('button',name='提交返修').click()
    assert posts[-1]==('skill-review',{'action':'changes','hash':'skill-hash','feedback':'核对标签字重','refresh_observations':True})
    skill['review']['status']='approved'
    state.clear();state.update(chain_state='completed',can_generate=True,
        skill_review={'id':'review-1','hash':'skill-hash','status':'approved','sha256':'abc0123456'})
    expect(panel).to_contain_text('已通过',timeout=10000)
    expect(workflow.get_by_role('region',name='效果图',exact=True)).to_have_count(0)
    sample='60a90e7c38281caa0e68897c0263a69bfb25687db1a0e8fb19c6b5e9a07245aa.png'
    asset={'url':'/v1/workbench/history/'+sample}
    run_state={'id':'run-e','brand':'示例','category':'Polo','source_id':'run-d','skill_sha256':'abc0123456',
        'status':'running','skill_run':True,'effect_owner':'fixture','steps':[{'key':'gallery','label':'生成主图','state':'active'}]}
    page.route('**/v1/workbench/skill-runs',lambda route:route.fulfill(json={'runs':[run_state]}))
    page.route('**/v1/workbench/skill-runs/run-e',lambda route:route.fulfill(json=run_state))
    page.get_by_role('link',name='全部 Skill').click()
    workflow=page.locator('#skill-workflow')
    made={'run_id':'run-e','stage':'生成效果图','status':'running','reason':None,'verdict':None,'progress':{'done':1,'total':3},
          'used_tokens':730,'image_calls':1,'cost':'0.13','currency':'credit','version':3,'outputs':[]}
    run_state.update(chain_state='generating',effect=made)
    expect(workflow.get_by_role('progressbar',name='出图进度')).to_have_attribute('value','1',timeout=10000)
    made['progress']['done']=2
    expect(workflow.get_by_role('progressbar',name='出图进度')).to_have_attribute('value','2',timeout=10000)
    page.once('dialog',lambda dialog:dialog.dismiss())
    workflow.get_by_role('button',name='取消生成').click()
    assert posts[-1][0]=='skill-review'
    page.once('dialog',lambda dialog:dialog.accept())
    with page.expect_response(lambda r:r.request.method=='POST' and r.url.endswith('/effect-cancel')):
        workflow.get_by_role('button',name='取消生成').click()
    assert posts[-1]==('effect-cancel',{'run_id':'run-e','run_version':3})
    run_state.update(chain_state='effect_failed',status='failed',effect=made|{'status':'failed','cost':'0','reason_text':'启动失败：种子链接不一致'})
    expect(workflow.locator('.effect-error')).to_contain_text('种子链接不一致',timeout=10000)
    expect(workflow.locator('.effect-error')).to_contain_text('未产生费用')
    run_state.update(chain_state='effect_review',final_review={'run_id':'run-e','review_id':'r1','slots':['s1','s2']},effect=made|{'status':'waiting_input','reason':'image_set_review','verdict':None})
    expect(workflow.get_by_role('button',name='通过')).to_be_visible(timeout=10000)
    workflow.get_by_label('返修原因').select_option('美工排版')
    workflow.get_by_label('意见').fill('标题字号过大')
    with page.expect_response(lambda r:r.request.method=='POST' and '/v1/workbench/items/' in r.url):
        workflow.get_by_role('button',name='返修').click()
    assert posts[-1]==('final-review',{'action':'changes','feedback':'标题字号过大','reason':'美工排版'})
    # B10: main-image batch review — side-by-side slots, counts, forecast confirm, slot-level repair.
    forecast={'batch':'detail','label':'详情图','occurrences':21,'plan_calls':6,'image_calls':21,'tokens':412345,
              'used':{'tokens':180000,'image_calls':6},'remaining':{'tokens':1820000,'image_calls':36},
              'limits':{'tokens':2000000,'image_calls':42},'sufficient':True}
    comparison=[{'slot':f'slot-00{i}','position':i,'title':f'主图{i}','blocked_reason':'背面不可见' if i==6 else '',
                 'source_url':asset['url'],'output_url':None if i==6 else asset['url']} for i in range(1,7)]
    batch_review={'run_id':'run-e','review_id':'image-set-batch-gallery-1','hash':'hb','slots':[f'slot-00{i}' for i in range(1,6)],
                  'batch':{'name':'gallery','label':'主图','next':'detail','next_label':'详情图','occurrences':6,'next_occurrences':21},
                  'next_batch':forecast,'planned':6,'blocked':1,'generated':5,'comparison':comparison}
    run_state.update(chain_state='effect_batch_review',final_review=batch_review,
                               effect=made|{'status':'waiting_input','reason':'image_batch_review','verdict':None})
    card=workflow.locator('.batch-review')
    expect(card).to_contain_text('主图已生成，是否继续生成详情图',timeout=10000)
    expect(card).to_contain_text('计划 6 / 可出 5 / 拦截 1')
    expect(card.locator('.batch-slot')).to_have_count(6)
    expect(card.locator('.batch-slot.blocked')).to_contain_text('已拦截：背面不可见')
    card.get_by_role('button',name='通过并生成详情图').click()
    confirm=page.get_by_role('dialog',name='确认继续生成详情图')
    expect(confirm).to_contain_text('412,345 tokens')
    expect(confirm).to_contain_text('21 次图片调用')
    confirm.get_by_role('button',name='取消',exact=True).click()
    assert posts[-1][0]=='final-review' and posts[-1][1]['action']=='changes'  # 取消不提交
    card.locator('input[data-slot="slot-002"]').check()
    expect(card.get_by_role('button',name='返修所选 1 张')).to_be_visible()
    with page.expect_response(lambda r:r.request.method=='POST' and '/v1/workbench/items/' in r.url):
        card.get_by_role('button',name='返修所选 1 张').click()
    assert posts[-1]==('final-review',{'action':'changes','feedback':'','reason':'保真','review_hash':'hb','slots':['slot-002']})
    card.get_by_role('button',name='通过并生成详情图').click()
    with page.expect_response(lambda r:r.request.method=='POST' and '/v1/workbench/items/' in r.url):
        page.get_by_role('dialog',name='确认继续生成详情图').get_by_role('button',name='确认继续').click()
    assert posts[-1]==('final-review',{'action':'continue','feedback':'','review_hash':'hb'})
    run_state['final_review']=batch_review|{'next_batch':forecast|{'sufficient':False}}
    expect(card).to_contain_text('剩余额度不足，不能继续',timeout=10000)
    expect(card.get_by_role('button',name='通过并生成详情图')).to_be_disabled()
    page.get_by_role('link',name='任务总览').click()
    workflow=page.locator('#workflow')
    state.clear();state.update(chain_state='distill_ended',distill={'batch_id':'b','run_id':'run-d','status':'cancelled','reason':'user_cancelled','item_status':'linked','learning_only':True,'auto':True},can_redistill=True)
    expect(workflow.get_by_role('button',name='重新蒸馏')).to_be_visible(timeout=10000)
    expect(workflow).to_contain_text('沿用同一份已采集的商品集合')
    with page.expect_response(lambda r:r.request.method=='POST' and '/v1/workbench/items/' in r.url):
        workflow.get_by_role('button',name='重新蒸馏').click()
    assert posts[-1]==('redistill',{})
    assert [name for name,_ in posts]==['tokens','skill-review','effect-cancel','final-review','final-review','final-review','redistill']  # 只有用户点击才会提交
    state.clear()
    page.unroute(runs)
    page.unroute(skill_route)
    page.unroute('**/v1/workbench/skill-runs')
    page.unroute('**/v1/workbench/skill-runs/run-e')
    page.unroute('**/v1/workbench/items/*/skill-review')
    for action in ('tokens','effects','final-review','redistill','effect-cancel'):page.unroute('**/v1/workbench/items/*/'+action)
    expect(workflow.locator('.chain-panel')).to_have_count(0,timeout=10000)


def test_batch_production_ui_contract_creates_two_brand_runs(server):
    status,batch,_=call(server,'POST','/v1/productions',{
        'url':['mock://catalog/Alpha/shoes/one','mock://catalog/Beta/shoes/two'],
        'config':{'execution':'mock'}},key='two-brand-productions')
    assert status==202
    ready=ready_batch(server,batch)
    # Wait for both independent link validations.
    from test_api import wait_for
    ready=wait_for(lambda:(b if len((b:=call(server,'GET','/v1/batches/'+batch['id'])[1])['runs'])==2 else None))
    assert len({r['task_id'] for r in ready['runs']})==2
    assert call(server,'POST','/v1/productions',{'url':['https://detail.tmall.com/item.htm?id=1'],
        'config':{'execution':'mock'}},key='no-real-links-in-mock')[0]==400


def test_learning_preview_api_exposes_selected_order_not_whole_album_claim(server,monkeypatch):
    from visual_style_agent.adapters import ScopedPlatform
    from test_v4_learning import collection
    original=ScopedPlatform.collect
    def collect(platform,ident):
        product=original(platform,ident);collection(product);return product
    monkeypatch.setattr(ScopedPlatform,'collect',collect)
    batch=ready_batch(server,submit(server,config={'learning_images':True,'require_learning_review':True}))
    run=drain(server)[0]
    assert run['reason']=='learning_review'
    status,data,_=call(server,'GET',f"/v1/runs/{run['id']}/learning-inputs")
    assert status==200 and data['selected_images']==24 and data['whole_album_analyzed'] is False
    preview=data['items'][0]['images'][0]
    status,image,headers=call(server,'GET',preview['preview_url'])
    assert status==200 and headers['Content-Type']=='image/jpeg'
    assert hashlib.sha256(image).hexdigest()==preview['preview_sha256']
    assert call(server,'GET',preview['preview_url'],auth=False)[0]==401
    from visual_style_agent.storage import Store
    store=Store(server.root)
    try:
        product=store.get(run['id'],'products','seed')
        store.put(run['id'],'products','seed',product|{'asset':str(server.root.parent/'outside.png')})
    finally:
        store.close()
    status,detail,_=call(server,'GET',f"/v1/workbench/runs/{run['id']}?images=1")
    assert status==200,detail
    seed=next(row for row in detail['collection']['products'] if row['id']=='seed')
    assert seed['gallery_kind']=='learning' and seed['images']
    assert call(server,'GET',seed['cover'])[0]==200


def test_browser_submit_review_target_upload_and_mobile_layout(tmp_path):
    server=APIServer(tmp_path/'data',port=0,token=TOKEN,validator=probe_url,with_worker=True)
    thread=threading.Thread(target=server.serve_forever,kwargs={'poll_interval':.05},daemon=True);thread.start()
    try:
        with sync_playwright() as playwright:
            browser=playwright.chromium.launch(channel='chrome',headless=True)
            page=browser.new_page(viewport={'width':1440,'height':1000})
            errors=[];page.on('pageerror',lambda error:errors.append(str(error)))
            page.route('**/*',lambda route:route.continue_() if route.request.url.startswith(f'http://127.0.0.1:{server.server_port}/') else route.abort())
            page.goto(f'http://127.0.0.1:{server.server_port}/operator')
            page.locator('#token').fill(TOKEN);page.get_by_role('button',name='连接工作台').click()
            expect(page.locator('#app')).to_be_visible()
            page.get_by_role('button',name='＋ 新建任务').click()
            page.locator('#links').fill('mock://catalog/Alpha/shoes/one\nmock://catalog/Beta/shoes/two')
            page.get_by_role('button',name='校验并提交').click()
            expect(page.locator('.task-card')).to_have_count(2,timeout=30000)
            page.locator('.task-card').first.click()
            expect(page.get_by_role('button',name='接受学习包',exact=True)).to_be_visible(timeout=30000)
            page.get_by_role('button',name='接受学习包',exact=True).click()
            page.locator('#action-form').get_by_role('button',name='确认提交').click()
            expect(page.get_by_role('button',name='补充我的商品图')).to_be_visible(timeout=30000)
            target=tmp_path/'own.png';Image.new('RGB',(230,250),'#a39477').save(target)
            page.get_by_role('button',name='补充我的商品图').click()
            page.locator('#target-file').set_input_files(str(target))
            page.locator('#action-form').get_by_role('button',name='确认提交').click()
            expect(page.get_by_role('button',name='接受这张图片',exact=True)).to_be_visible(timeout=30000)
            expect(page.locator('img[data-image]').last).to_have_js_property('complete',True)
            page.screenshot(path=str(tmp_path/'workbench-desktop.png'),full_page=True)
            page.set_viewport_size({'width':390,'height':844})
            page.screenshot(path=str(tmp_path/'workbench-mobile.png'),full_page=True)
            assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
            lint=page.evaluate('''() => {
              const failures=[];
              const rgb=v=>(v.match(/[\\d.]+/g)||[]).slice(0,3).map(Number);
              const lum=c=>c.map(v=>{v/=255;return v<=.04045?v/12.92:((v+.055)/1.055)**2.4;}).reduce((s,v,i)=>s+v*[.2126,.7152,.0722][i],0);
              for(const e of document.querySelectorAll('body *')) {
                if(!e.getClientRects().length||!e.textContent.trim()||['SCRIPT','STYLE'].includes(e.tagName))continue;
                if(![...e.childNodes].some(n=>n.nodeType===3&&n.textContent.trim()))continue;
                const style=getComputedStyle(e),size=parseFloat(style.fontSize);
                if(size<12)failures.push('tiny:'+e.tagName);
                let p=e,bg='rgb(255,255,255)';
                while(p){const value=getComputedStyle(p).backgroundColor;if(value!=='rgba(0, 0, 0, 0)'&&value!=='transparent'){bg=value;break;}p=p.parentElement;}
                const a=lum(rgb(style.color)),b=lum(rgb(bg)),ratio=(Math.max(a,b)+.05)/(Math.min(a,b)+.05);
                const threshold=size>=24||size>=18.66&&Number(style.fontWeight)>=700?3:4.5;
                if(ratio<threshold-.02)failures.push('contrast:'+e.tagName+':'+ratio.toFixed(2));
              }
              for(const image of document.images)if(!image.alt)failures.push('missing-alt');
              return failures;
            }''')
            assert not lint,lint
            assert page.locator('#token').input_value()==''
            assert page.evaluate('localStorage.length===0 && sessionStorage.length===0')
            assert not errors,errors
            page.get_by_role('button',name='接受这张图片',exact=True).click()
            page.locator('#action-form').get_by_role('button',name='确认提交').click()
            expect(page.locator('#detail .badge').first).to_have_text('已完成',timeout=30000)
            page.get_by_role('button',name='断开连接').click()
            expect(page.locator('#login')).to_be_visible()
            browser.close()
    finally:server.shutdown();server.server_close();thread.join(timeout=3)


def test_workbench_javascript_syntax():
    path=Path(__file__).resolve().parents[1]/'src/visual_style_agent/workbench/app.js'
    result=subprocess.run(['node','--check',str(path)],capture_output=True,text=True,timeout=15)
    assert result.returncode==0,result.stderr


def test_business_workbench_reads_capture_checkpoints_without_counting_partial_products(server):
    from visual_style_agent.domain import AgentConfig
    from visual_style_agent.storage import Store,file_hash,write_json

    job='capture-checkpoint'
    directory=server.root/'jobs'/job/'assets'
    directory.mkdir(parents=True)
    urls=[f'https://detail.tmall.com/item.htm?id={ident}' for ident in (11,22)]
    config=AgentConfig(reference_count=1,collect_full_reference_set=True).model_dump() | {
        'platform_adapter':'visual_style_agent.tmall:TmallPlatform'
    }
    store=Store(server.root)
    try:
        store.create(job,config,{'seed':urls[0]})
        store.status(job,'running')
        with store.node(job,'collect_set','graph',{},node='collect_set'):
            for ident,url,status,color in ((11,urls[0],'complete','#09534b'),(22,urls[1],'partial','#e2965e')):
                path=directory/f'{ident}.png'
                Image.new('RGB',(20,20),color).save(path)
                sha=file_hash(path)
                write_json(path.with_suffix('.source.json'),{
                    'product_id':str(ident),'title':f'Captured {ident}','source_url':url,
                    'collection_status':status,'asset_sha256':sha,
                    'gallery':[{'sha256':sha,'path':str(path),'role':'main'}],
                })
                if ident==11:
                    seed={'id':'seed','source_url':url,'asset':str(path),'sha256':sha,'brand':'Alpha','category':'jacket'}
                    write_json(directory/'.reference-set-seed.json',{'product':seed})
            status,result,_=call(server,'GET',f'/v1/workbench/runs/{job}?images=1')
            assert status==200,result
            assert result['phases']['capture']['state']=='running'
            collection=result['collection']
            assert collection['target']==2 and collection['image_count']==1
            assert len(collection['products'])==1
            assert collection['products'][0]['source_url']==urls[0]
            assert collection['current']=={'title':'Captured 22','image_count':1}
            photo=collection['products'][0]['images'][0]
            assert str(directory) not in str(result)
            assert call(server,'GET',photo['url'],auth=False)[0]==401
            assert call(server,'GET',photo['url'])[:2]==(200,(directory/'11.png').read_bytes())
            (directory/'11.png').write_bytes(b'changed')
            assert call(server,'GET',photo['url'])[0]==404
    finally:
        store.close()


def test_overrun_uses_the_frozen_request_limit_and_chinese_reason(tmp_path):
    from visual_style_agent.domain import AgentConfig,NeedsInput
    from visual_style_agent.engine import Agent
    from visual_style_agent.model_budget import ModelLedger
    from visual_style_agent.service import Service
    from visual_style_agent.workbench_data import WorkbenchView
    from visual_style_agent.workbench_reasons import reason_fields
    from test_v4_learning import policy,usage

    data=tmp_path/'data'
    a=Agent(data);service=Service(data)
    try:
        budget=policy(per_request_output_tokens=20000)
        config=AgentConfig(model_budget=budget)
        job=a.create(config)
        ledger=ModelLedger(a.store)
        ledger.reserve(job,'frozen:1','seed-initialize','mock-style-v1',40,100,budget,config.limits)
        with pytest.raises(NeedsInput):ledger.settle(job,'frozen:1',usage(completion_tokens=101))
        row=WorkbenchView(service).call_overrun(job)
        assert row['configured_output']==20000 and row['reserved_output']==100 and row['used']==131
        assert reason_fields('model_call_overrun')=={'reason_text':'单次调用超出预留','reason_detail':None}
        assert reason_fields('fixture error')=={'reason_text':'其他原因','reason_detail':'fixture error'}
    finally:a.close();service.close()
