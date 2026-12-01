import json
import socket
from io import BytesIO
from pathlib import Path
import zipfile

from PIL import Image
import pytest

from visual_style_agent import page_imports
from visual_style_agent.platforms import registry
from visual_style_agent.platforms.saved_pages import parse
from visual_style_agent.service import Service
from visual_style_agent.workbench_collection import row_for,item_state
from test_saved_pages import submit_file,view,drain,post,distill_config,mhtml


@pytest.fixture(autouse=True)
def offline(monkeypatch,request):
    if request.node.name.startswith("test_chrome"):return
    def forbidden(*args,**kwargs):pytest.fail('Saved-page parsing attempted an external connection')
    monkeypatch.setattr(socket,'getaddrinfo',forbidden)
    monkeypatch.setattr(socket.socket,'connect',forbidden)


def fixture(number,platform='manual-page',host='store.example',schema=True,brand='测试品牌'):
    url={'manual-page':f'https://{host}/goods/{number}','jd':f'https://item.jd.com/{number}.html',
        'taobao':f'https://item.taobao.com/item.htm?id={number}','vip':f'https://detail.vip.com/detail-10-{number}.html'}[platform]
    paths=[f'{number}_files/{i}.png' for i in range(3)]
    rows={'manual-page':[('', '', '')]*3,
          'jd':[('spec-list','',''),('spec-list','',''),('J-detail-content','','')],
          'taobao':[('','thumbnailItem--X','thumbnailPic--X'),('','thumbnailItem--X','thumbnailPic--X'),('','','descV8-singleImage-image')],
          'vip':[('J-img-content','J-picSlider-items','J-mer-smallImg'),('J-img-content','J-picSlider-items','J-mer-smallImg'),('','','img-detail-images')]}[platform]
    ld={'@type':'Product','name':f'外套{number}','brand':brand,'image':[paths[1],paths[0]]}
    script='<script type="application/ld+json">'+json.dumps(ld)+'</script>' if schema else ''
    html=f'<!-- saved from url=(0040){url} --><html><head><title>外套{number}</title>{script}</head><body><span class="shopName">测试店</span>'
    for (ident,parent,cls),path in zip(rows,paths):
        html+=f'<div id="{ident}" class="{parent}"><img class="{cls}" src="{path}"></div>'
    files={}
    for i,path in enumerate(paths):
        data=BytesIO();Image.new('RGB',(480,650),(number%250,i*60,40)).save(data,'PNG');files[path]=data.getvalue()
    return html+'</body></html>',files


def archive(number,**kw):
    html,files=fixture(number,**kw);out=BytesIO()
    with zipfile.ZipFile(out,'w') as z:
        z.writestr(f'{number}.html',html)
        for p,data in files.items():z.writestr(p,data)
    return out.getvalue()


@pytest.mark.parametrize('platform',['jd','taobao','vip','tmall','manual-page'])
def test_platform_import_local_only(tmp_path,platform):
    package=registry.manual_package() if platform=='manual-page' else registry.bundled()[platform]
    html,files=fixture(101,platform=platform if platform!='tmall' else 'manual-page')
    name='101.mhtml' if platform=='tmall' else '101.html'
    path=tmp_path/name;path.write_bytes(mhtml(101) if platform=='tmall' else html.encode())
    resources={}
    for key,data in files.items():
        local=tmp_path/key;local.parent.mkdir(exist_ok=True);local.write_bytes(data);resources[key]=local
    parser=parse if platform=='manual-page' else package.module('saved_product').parse_page
    product=parser(path,name,resources,tmp_path/'output',package.stamp,None)
    raw=json.loads(Path(product['asset']).with_suffix('.source.json').read_bytes())
    assert raw['platform']==platform
    assert raw['order_basis']==('saved_dom_generic' if platform=='manual-page' else 'saved_dom')
    assert raw['lower_resolution'] and len(raw['gallery'])==3
    if platform!='manual-page' and platform!='tmall':
        assert [r['role'] for r in raw['media_occurrences']]==['main','main','detail']


def test_open_graph_gallery_ignores_icons_and_keeps_declared_cover(tmp_path):
    html,files=fixture(107,schema=False)
    html=html.replace('<title>', '<meta property="og:title" content="商品标题"><meta property="og:site_name" content="市场名称"><meta property="og:image" content="107_files/1.png"><title>')
    html=html.replace('<span class="shopName">测试店</span>', '<img src="icon.png"><img src="banner.png">')
    for name,size in [('icon.png',64),('banner.png',250)]:
        buf=BytesIO();Image.new('RGB',(size,size)).save(buf,'PNG');files[name]=buf.getvalue()
    document=tmp_path/'107.html';document.write_text(html)
    local={}
    for key,data in files.items():
        path=tmp_path/key;path.parent.mkdir(exist_ok=True);path.write_bytes(data);local[key]=path
    product=parse(document,'107.html',local,tmp_path/'parsed',registry.manual_package().stamp,None)
    proof=json.loads(Path(product['asset']).with_suffix('.source.json').read_bytes())
    from hashlib import sha256
    assert (proof['title'],proof['brand'],proof['shop'])==('商品标题','市场名称',None)
    choices=proof['image_choices']
    assert [c['key'] for c in choices if c['role']=='main']==[sha256(files['107_files/1.png']).hexdigest()]
    assert [c['role'] for c in choices].count('detail')==2
    assert sha256(files['icon.png']).hexdigest() not in {c['key'] for c in choices}


def test_unknown_store_from_upload_to_queue(tmp_path,monkeypatch):
    config=tmp_path/'model.json';config.write_text(json.dumps(distill_config()));monkeypatch.setenv('VSA_AUTO_DISTILL_CONFIG',str(config))
    svc=Service(tmp_path/'data')
    try:
        result=svc.write('/v1/workbench/collections',{'url':'https://store.example/goods/100'},'new')[1]
        task=svc,result['items'][0]['id']
        assert item_state(svc.store,row_for(svc.store,task[1]))['manual_import']['target']==5
        submit_file(task,'seed.zip',archive(100));drain(svc)
        first=view(task)['products'][0]
        assert first['status']=='图片分组待确认'
        choices=list(reversed(first['image_choices']))
        for index,c in enumerate(choices):c['role']='unused' if index==2 else 'main'
        post(task,'/review',{'product_id':first['id'],'brand':'测试品牌','choices':choices,'list_hash':view(task)['list_hash']})
        assert view(task)['valid']==1
        for n in range(101,105):submit_file(task,f'{n}.zip',archive(n,host='other.example' if n==102 else 'store.example'))
        drain(svc)
        assert view(task)['valid']==4 and any(p['status']=='非同店，不计入' for p in view(task)['products'])
        target=next(p for p in view(task)['products'] if p.get('title')=='外套101')
        post(task,'/seed',{'product_id':target['id']})
        submit_file(task,'105.zip',archive(105));drain(svc)
        row=row_for(svc.store,task[1]);assert row['run_status']=='completed',view(task)
        manifest=json.loads(Path(svc.store.get(row['run_id'],'reference_sets','complete')['manifest']).read_bytes())
        assert manifest['platform']=='manual-page' and manifest['products'][0]['source_url'].endswith('/101')
        assert svc.store.db.execute("SELECT count(*) FROM runs WHERE json_extract(snapshot,'$.stage_owner')='distill'").fetchone()[0]==1
    finally:svc.close()



def test_chrome_upload_only_create_review_and_handoff(tmp_path,monkeypatch):
    import threading
    from visual_style_agent.api import APIServer
    from playwright.sync_api import sync_playwright,expect
    config=tmp_path/'auto.json';config.write_text(json.dumps(distill_config()))
    monkeypatch.setenv('VSA_AUTO_DISTILL_CONFIG',str(config))
    server=APIServer(tmp_path/'data',port=0)
    thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
    try:
        with sync_playwright() as driver:
            browser=driver.chromium.launch(channel='chrome')
            page=browser.new_page()
            origin=f'http://127.0.0.1:{server.server_port}/'
            external=[];errors=[]
            def route(r):
                if r.request.url.startswith(origin):r.continue_()
                else:external.append(r.request.url);r.abort()
            page.route('**/*',route)
            page.on('pageerror',lambda e:errors.append(str(e)))
            page.goto(origin);page.get_by_role('button',name='上传商品页').click()
            panel=page.locator('.manual-pages').first
            expect(panel).to_contain_text('上传至少 5 个')
            shop=panel.get_by_label('店铺名称（选填）')
            shop.fill('测试店')
            with page.expect_response(lambda response:response.url.endswith('/page-imports/shop')) as saved:
                panel.get_by_role('button',name='保存店铺名称').click()
            assert saved.value.ok
            expect(shop).to_have_value('测试店')
            panel.locator('[data-files]').set_input_files([{'name':f'{n}.zip','mimeType':'application/zip','buffer':archive(n)} for n in range(100,105)])
            expect(panel.locator('[data-group]')).to_have_count(5,timeout=20000)
            group=panel.locator('[data-group]').first
            expect(group.get_by_label('按推荐使用')).to_be_checked()
            thumb=group.locator('[data-photo] img').first
            thumb.scroll_into_view_if_needed()
            expect(thumb).to_have_js_property('naturalHeight',160)
            group.get_by_label('品牌').fill('测试品牌')
            group.get_by_role('button',name='确认分组').click()
            expect(page.locator('.manual-pages')).to_have_count(0,timeout=15000)
            service=Service(tmp_path/'data')
            try:assert service.store.db.execute("SELECT COUNT(*) FROM runs WHERE json_extract(snapshot,'$.stage_owner')='distill'").fetchone()[0]==1
            finally:service.close()
            assert not errors and not external
            browser.close()
    finally:server.shutdown();server.server_close();thread.join()


def test_jd_restricted_panel_and_generic_fallback(tmp_path,monkeypatch):
    from visual_style_agent.platforms import admission
    from visual_style_agent.storage import canonical
    service=Service(tmp_path/'data')
    try:
        # Start with a real workbench record and bind the admitted-package fixture.
        item=service.write('/v1/workbench/collections',{'manual':True},'jd-task')[1]['items'][0]['id']
        row=row_for(service.store,item)
        submission=json.loads(row['request'])
        submission['config']['platform_options']=registry.bundled()['jd'].stamp|{'target_products':6}
        data=json.loads(row['data']);data['value']='https://item.jd.com/100.html'
        with service.store.transaction():
            service.store.db.execute('UPDATE batches SET request=? WHERE id=?',(canonical(submission),row['batch_id']))
            service.store.db.execute("UPDATE batch_items SET data=?, reason='platform_restricted' WHERE id=?",(canonical(data),item))
        assert item_state(service.store,row_for(service.store,item))['manual_import']['platform_label']=='京东'
        html,files=fixture(100,platform='manual-page',schema=False)
        html=html.replace('https://store.example/goods/100','https://item.jd.com/100.html').replace('<span class="shopName">测试店</span>','')
        out=BytesIO()
        with zipfile.ZipFile(out,'w') as z:
            z.writestr('100.html',html)
            for k,v in files.items():z.writestr(k,v)
        task=service,item;submit_file(task,'page.zip',out.getvalue());drain(service)
        seed=view(task)['products'][0]
        assert seed['status']=='图片分组待确认' and seed['brand_suggested'] and seed['brand']=='外套100'
        assert (seed['main'],seed['detail'])==(1,2)
        post(task,'/review',{'product_id':'100','brand':'自有品牌','list_hash':view(task)['list_hash']})
        assert view(task)['valid']==1 and view(task)['products'][0]['brand']=='自有品牌'
    finally:service.close()
