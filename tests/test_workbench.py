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
        assert platform.options['discovery_count'] == 4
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
            expect(page.locator('#queue .state')).to_have_text('已完成',timeout=12000)
            assert checks==[seed] and sum(name=='launch' for name,_ in launches)==1
            expect(page.locator('#workflow .route li')).to_have_count(2)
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
