"""Offline saved-page imports through the workbench's real HTTP/service boundaries."""
import base64
from email.message import EmailMessage
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import threading
import uuid
import zipfile

from PIL import Image
import pytest
from playwright.sync_api import sync_playwright, expect

from visual_style_agent import page_imports as imports
from visual_style_agent.platforms.tmall import saved_product
from visual_style_agent.api import APIServer
from visual_style_agent.collection_design import freeze_collection
from visual_style_agent.collection_handoff import collected_set
from visual_style_agent.domain import AgentError
from visual_style_agent.service import Service
from visual_style_agent.workbench_collection import row_for
from test_workbench_collection import distill_config


def image_bytes(number):
    out=BytesIO()
    Image.new('RGB',(32,48),(number%256,(number//256)%256,15)).save(out,'PNG')
    return out.getvalue()


def document(number,*,local=False,detail=True,shop='ONEWAY',shop_id=10,brand='ONEWAY',category='运动外套',shop_url='https://oneway.tmall.com/'):
    url=f'https://detail.tmall.com/item.htm?id={number}'
    data={'loaderData':{'home':{'data':{'res':{'item':{'itemId':number,'title':f'外套 {number}','brand':brand,
        'categoryName':category},'seller':{'shopName':shop,'shopId':shop_id,'shopUrl':shop_url}}}}}}
    images={}
    tags=[]
    for i,cls in enumerate(['mainPic--1','thumbnailPic--2']+(['descV8-richImg'] if detail else [])):
        source=f'https://img.alicdn.com/{number*10+i}.png'
        images[source]=image_bytes(number*10+i)
        name=f'{number}_files/{i}.png' if local else source
        tags.append(f'<img class="{cls}" src="{name}">')
    html=f'<!-- saved from url=(0045){url} --><html><head><title>外套</title></head><body><script>window.__ICE_APP_CONTEXT__={json.dumps(data)};</script>'+''.join(tags)+'</body></html>'
    return html.encode(),images


def mhtml(number,**options):
    html,images=document(number,**options)
    message=EmailMessage();message.make_related()
    page=EmailMessage();page.set_content(html.decode(),subtype='html')
    page['Content-Location']=f'https://detail.tmall.com/item.htm?id={number}';message.attach(page)
    for url,data in images.items():
        part=EmailMessage();part.set_content(data,maintype='image',subtype='png');part['Content-Location']=url;message.attach(part)
    return message.as_bytes()


def zip_page(number):
    html,images=document(number,local=True);out=BytesIO()
    with zipfile.ZipFile(out,'w') as archive:
        archive.writestr(f'中文/{number}.html',html)
        for i,data in enumerate(images.values()):archive.writestr(f'中文/{number}_files/{i}.png',data)
    return out.getvalue()


@pytest.fixture
def task(tmp_path,monkeypatch):
    monkeypatch.setenv('VSA_TMALL_LIVE_ENABLED','1')
    monkeypatch.setenv('VSA_TMALL_PROFILE',str(tmp_path/'unused-profile'))
    service=Service(tmp_path/'data')
    item=service.write('/v1/workbench/collections',{'url':'https://detail.tmall.com/item.htm?id=100'},'create')[1]['items'][0]['id']
    with service.store.transaction():
        service.store.db.execute("UPDATE link_checks SET status='needs_input' WHERE item_id=?",(item,))
        service.store.db.execute("UPDATE batch_items SET status='needs_identity',reason='platform_restricted' WHERE id=?",(item,))
    yield service,item
    service.close()


def post(task,tail,body):
    service,item=task
    return service.write('/v1/workbench/items/'+item+'/page-imports'+tail,body,uuid.uuid4().hex)[1]


def submit_file(task,name,data,*,repeat=False):
    sha=sha256(data).hexdigest()
    start=post(task,'',dict(filename=Path(name).name,relative_path=name,size=len(data),sha256=sha))
    if start.get('duplicate'):return start
    prefix='/'+start['upload_id']
    for i,at in enumerate(range(0,len(data),imports.CHUNK)):
        body={'index':i,'data':base64.b64encode(data[at:at+imports.CHUNK]).decode()}
        post(task,prefix+'/chunks',body)
        if repeat and i==2:post(task,prefix+'/chunks',body)
    post(task,prefix+'/complete',{})
    return start


def drain(service):
    while imports.process_one(service):pass


def view(task):
    service,item=task
    return imports.state(service.store,row_for(service.store,item))


def test_upload_validation_mixed_files_duplicates_and_freeze(task,monkeypatch):
    service,item=task
    for i in range(101,106):submit_file(task,f'{i}.mhtml',mhtml(i,detail=i!=105))
    submit_file(task,'store.html',b'<html><title>shop</title></html>')
    submit_file(task,'other.mhtml',mhtml(112,shop='其他店',shop_id=20))
    drain(service)
    state=view(task)
    assert not state['can_finish'] and state['products'][0]['status']=='未上传'
    submit_file(task,'100.zip',zip_page(100));drain(service)
    row=row_for(service.store,item)
    assert row['run_status']=='completed',view(task)['files']
    result=collected_set(service.store,row);assert result['product_count']==6
    manifest=json.loads(Path(result['manifest']).read_bytes())
    assert len(manifest['product_archives'])==6
    for p in manifest['products']:
        snap=freeze_collection(p)
        assert snap['order_basis']=='saved_dom' and snap['occurrences'][0]['source_role']=='main'
        assert [a['size'] for a in snap['assets']]==[[32,48]]*len(snap['assets'])
    states={p['id']:p for p in view(task)['products']}
    assert states['112']['status']=='非同店，不计入' and states['105']['status']=='缺详情图'
    assert not (service.store.root.parent/'unused-profile').exists()


def test_intermediate_choice_duplicate_and_stale_list(task,monkeypatch):
    service,item=task
    data=mhtml(100);submit_file(task,'seed.mhtml',data);drain(service)
    assert submit_file(task,'seed.mhtml',data)['duplicate']
    old=view(task)['list_hash']
    for n in range(101,105):submit_file(task,f'{n}.mhtml',mhtml(n))
    drain(service)
    state=view(task)
    assert state['valid']==5 and state['missing']==1 and state['can_finish']
    with pytest.raises(AgentError,match='刷新'):post(task,'/finish',{'list_hash':old})
    assert post(task,'/finish',{'list_hash':state['list_hash']})['count']==5


def test_batch_over_target_and_chunks(task):
    service,item=task
    data=mhtml(100)+b'\n'*(45*1024**2)
    submit_file(task,'seed.mhtml',data,repeat=True)
    check=imports.folder(service.store,item)/'blobs'/sha256(data).hexdigest()
    assert check.read_bytes()==data
    for n in range(101,108):submit_file(task,f'{n}.mhtml',mhtml(n))
    drain(service)
    assert collected_set(service.store,row_for(service.store,item))['product_count']==8


def test_limits_invalid_file_and_retry_are_isolated(task,monkeypatch):
    service,item=task
    with pytest.raises(AgentError,match='60 MB'):
        post(task,'',dict(filename='big.zip',size=imports.MAX_FILE+1,sha256='a'*64))
    with pytest.raises(AgentError,match='路径'):
        post(task,'',dict(filename='x.html',relative_path='../x.html',size=1,sha256='a'*64))
    monkeypatch.setattr(imports,'MAX_TOTAL',8192)
    with pytest.raises(AgentError,match='1 GB'):
        post(task,'',dict(filename='big.zip',size=8193,sha256='a'*64))
    submit_file(task,'100.html',document(100)[0])
    submit_file(task,'101.mhtml',mhtml(101));drain(service)
    assert any(f['status']=='error' and '_files' in f['message'] and '单个文件' in f['message'] for f in view(task)['files'])
    assert [r for r in view(task)['products'] if r.get('main')]==[view(task)['products'][1]]


def test_chrome_saved_page_panel_to_distillation(task,tmp_path,monkeypatch):
    service,item=task
    config=tmp_path/'test-auto.json';config.write_text(json.dumps(distill_config()))
    monkeypatch.setenv('VSA_AUTO_DISTILL_CONFIG',str(config))
    server=APIServer(service.store.root,port=0);thread=threading.Thread(target=server.serve_forever,daemon=True)
    thread.start()
    try:
        with sync_playwright() as driver:
            chrome=driver.chromium.launch(channel='chrome',headless=True)
            page=chrome.new_page();errors=[]
            page.on('pageerror',lambda e:errors.append(str(e)))
            origin=f'http://127.0.0.1:{server.server_port}/'
            page.route('**/*',lambda route:route.continue_() if route.request.url.startswith(origin) else route.abort())
            page.goto(origin)
            panel=page.locator('.manual-pages').first
            expect(panel).to_contain_text('还差 6 个')
            page.get_by_label('仅看待处理').check()
            expect(page.locator('#collection-pending')).to_contain_text('待补齐商品（还差 6 个）')
            expect(panel.locator('[data-import=finish]')).to_have_count(0)
            files=[{'name':'100.zip','mimeType':'application/zip','buffer':zip_page(100)},
                {'name':'101.zip','mimeType':'application/zip','buffer':zip_page(101)}]+[
                {'name':f'{n}.mhtml','mimeType':'multipart/related','buffer':mhtml(n)} for n in range(102,106)]
            panel.locator('[data-files]').set_input_files(files[:5])
            expect(panel.get_by_role('button',name='现在就用这 5 个开始蒸馏（推荐）')).to_be_visible(timeout=15000)
            panel.locator('[data-files]').set_input_files(files[2])
            expect(panel).to_contain_text('已上传过')
            expect(panel).to_contain_text('已采集 5 个，还差 1 个')
            panel.locator('[data-files]').set_input_files(files[5:])
            page.wait_for_function("() => [...document.querySelectorAll('[data-transfers]')].some(el=>(el.textContent.match(/上传完成/g)||[]).length===6)")
            import time
            deadline=time.monotonic()+15
            while row_for(service.store,item)['run_status']!='completed' and time.monotonic()<deadline:page.wait_for_timeout(100)
            row=row_for(service.store,item)
            assert row['run_status']=='completed',view(task)['files']
            from visual_style_agent.collection_handoff import auto_tick
            result=auto_tick(service.store,service.scheduler,service.store.root)
            assert result['action']=='started',result
            page.reload()
            expect(page.locator('.manual-pages')).to_have_count(0)
            assert not errors
            chrome.close()
    finally:server.shutdown();server.server_close();thread.join()



def test_gbk_archive_and_last_invalid_file_still_hands_off(task):
    service,item=task
    class WindowsName(zipfile.ZipInfo):
        def _encodeFilenameFlags(self):
            return self.filename.encode('gbk'),self.flag_bits & ~0x800
    archive=BytesIO()
    html,images=document(100,local=True)
    with zipfile.ZipFile(archive,'w') as z:
        z.writestr(WindowsName('外套/100.html'),html)
        for i,data in enumerate(images.values()):z.writestr(WindowsName(f'外套/100_files/{i}.png'),data)
    submit_file(task,'店铺.zip',archive.getvalue())
    drain(service)
    assert view(task)['valid']==1 and any(f['name']=='外套/100.html' for f in view(task)['files'])
    for i in range(101,106):submit_file(task,f'{i}.mhtml',mhtml(i))
    submit_file(task,'最后一个.html',b'<html><title>Not a product</title></html>')
    drain(service)
    assert view(task)['valid']==6
    assert any(f['name']=='最后一个.html' and f['status']=='error' for f in view(task)['files'])
    assert collected_set(service.store,row_for(service.store,item))['product_count']==6


def test_chrome_drops_page_and_resource_directory(task,tmp_path):
    service,item=task
    html,images=document(100,local=True)
    page_file=tmp_path/'100.html';page_file.write_bytes(html)
    resources=tmp_path/'100_files';resources.mkdir()
    for i,data in enumerate(images.values()):(resources/f'{i}.png').write_bytes(data)
    server=APIServer(service.store.root,port=0)
    thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
    try:
        with sync_playwright() as driver:
            chrome=driver.chromium.launch(channel='chrome')
            page=chrome.new_page()
            page.goto(f'http://127.0.0.1:{server.server_port}/')
            panel=page.locator('.manual-pages').first
            drop=panel.locator('.page-drop');drop.scroll_into_view_if_needed()
            box=drop.bounding_box()
            drag={'items':[],'files':[str(page_file),str(resources)],'dragOperationsMask':1}
            cdp=page.context.new_cdp_session(page)
            for kind in ('dragEnter','dragOver','drop'):
                cdp.send('Input.dispatchDragEvent',{'type':kind,'x':box['x']+10,'y':box['y']+10,'data':drag})
            expect(panel).to_contain_text('已采集 1 个',timeout=15000)
            assert view(task)['products'][0]['lower_resolution']
            link=panel.get_by_role('link',name='打开商品页').first
            assert link.get_attribute('target')=='_blank' and link.get_attribute('href').endswith('id=100')
            chrome.close()
    finally:
        server.shutdown();server.server_close();thread.join()


def test_static_page_confirmation_removal_and_isolated_archive_error(task):
    service,item=task
    out=BytesIO()
    with zipfile.ZipFile(out,'w') as archive:archive.writestr('../outside.html',b'<html></html>')
    submit_file(task,'invalid.zip',out.getvalue())
    submit_file(task,'seed.mhtml',mhtml(100))
    # The saved HTML contains a script alongside the JSON data. Only the static DOM is evidence.
    html,images=document(101,local=True,shop=None,shop_id=None)
    html=html.replace(b'</body>',b"<script>document.body.textContent='changed'</script></body>")
    for i,blob in enumerate(images.values()):submit_file(task,f'101_files/{i}.png',blob)
    submit_file(task,'101.html',html)
    drain(service)
    state=view(task)
    assert state['valid']==1 and next(p for p in state['products'] if p['id']=='101')['status']=='店铺待确认'
    assert any(f['name']=='invalid.zip' and f['status']=='error' and '路径' in f['message'] for f in state['files'])
    assert not (imports.folder(service.store,item)/'outside.html').exists()
    post(task,'/confirm',{'product_id':'101'})
    assert view(task)['valid']==2
    status,_=service.delete_workbench_item('/v1/workbench/items/'+item+'/page-imports/101',{})
    assert status==200 and view(task)['valid']==1


def test_configured_pipeline_enqueues_once_from_manual_files(task,tmp_path,monkeypatch):
    service,_=task
    config=tmp_path/'auto.json';config.write_text(json.dumps(distill_config()))
    monkeypatch.setenv('VSA_AUTO_DISTILL_CONFIG',str(config))
    item=service.write('/v1/workbench/collections',{'url':'https://detail.tmall.com/item.htm?id=200'},'configured')[1]['items'][0]['id']
    with service.store.transaction():
        service.store.db.execute("UPDATE link_checks SET status='needs_input' WHERE item_id=?",(item,))
        service.store.db.execute("UPDATE batch_items SET status='needs_identity',reason='platform_restricted' WHERE id=?",(item,))
    for n in range(200,206):submit_file((service,item),f'{n}.mhtml',mhtml(n))
    drain(service);drain(service)
    row=row_for(service.store,item)
    assert row['run_status']=='completed',view((service,item))['handoff_error']
    children=service.store.db.execute("""SELECT id,status FROM runs WHERE json_extract(snapshot,'$.collection_run')=?
        AND json_extract(snapshot,'$.stage_owner')='distill'""",(row['run_id'],)).fetchall()
    assert len(children)==1 and children[0]['status']=='queued'
    assert not service.store.counters(children[0]['id'])
