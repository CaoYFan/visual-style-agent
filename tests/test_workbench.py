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
            business.locator('#token').fill(TOKEN)
            business.get_by_role('button',name='连接工作台').click()
            expect(business.get_by_role('heading',name='任务总览')).to_be_visible()
            expect(business.get_by_role('button',name='＋ 新建任务')).to_have_count(0)
            expect(business.locator('#workflow .route li')).to_have_count(4)
            business.get_by_role('link',name='全部 Skill').click()
            expect(business.locator('#overview')).to_be_hidden()
            expect(business.locator('.cover-card')).to_have_count(1)
            expect(business.locator('.cover-card img')).to_have_attribute('src',re.compile(r'^blob:'))
            business.locator('.cover-card img').evaluate('img => img.decode()')
            expect(business.locator('.cover-card .state')).to_have_text('已审核')
            business.get_by_role('button',name='查看 Skill').click()
            expect(business.locator('.skill-text')).to_contain_text('通用视觉语言')
            with business.expect_download() as verified_download:
                business.locator('#detail-dialog').get_by_role('button',name='下载 Skill').click()
            assert verified_download.value.suggested_filename=='alpha-meigong.skill'
            assert verified_download.value.path().read_bytes()==pending.value.path().read_bytes()
            business.keyboard.press('Escape')
            business.set_viewport_size({'width':390,'height':844})
            assert business.evaluate('document.documentElement.scrollWidth <= innerWidth')
            business.locator('.cover-source a').click()
            expect(business.locator('#workflow')).to_contain_text('Alpha')
            assert not writes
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
            assert collection['current']=={'title':'Captured 22','image_count':1}
            photo=collection['products'][0]['images'][0]
            assert str(directory) not in str(result)
            assert call(server,'GET',photo['url'],auth=False)[0]==401
            assert call(server,'GET',photo['url'])[:2]==(200,(directory/'11.png').read_bytes())
            (directory/'11.png').write_bytes(b'changed')
            assert call(server,'GET',photo['url'])[0]==404
    finally:
        store.close()
