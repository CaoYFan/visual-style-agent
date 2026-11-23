import copy
import json
import socket
import time
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image
from playwright.sync_api import TimeoutError

from visual_style_agent import browser_session,tmall_browser
from visual_style_agent.browser_session import ChromiumSession,session_status
from visual_style_agent.domain import AgentError,NeedsInput,ProductUnavailable
from visual_style_agent.storage import write_json
from visual_style_agent.tmall import TmallPlatform
from visual_style_agent.tmall_browser import parse_snapshot,response_product,media_url,SNAPSHOT_JS


def snapshot(ident='100'):
    return {'url':'https://detail.tmall.com/item.htm?id='+ident+'&skuId=123','title':'雪中飞羽绒服-tmall.com天猫','product_title':'雪中飞长款羽绒服',
        'parameters':'参数信息\n\n品牌\nSNOW FLYING/雪中飞\n填充物\n鹅绒\n货号\nX250140856E','shop':'雪中飞官方旗舰店',
        'authenticated':True,'login_frame':False,'jsonld':[],
        'images':[{'role':'main','url':'https://img.alicdn.com/main.webp'},{'role':'gallery','url':'https://img.alicdn.com/second.webp'}]}


def install_browser(monkeypatch,tmp_path,value=None,fault=None):
    calls=[];value=value or snapshot()
    class Page:
        url=value['url']
        def on(self,*args):pass
        def remove_listener(self,*args):pass
        def get_by_text(self,*args,**kwargs):return SimpleNamespace(count=lambda:0)
        def wait_for_function(self,*args,**kwargs):
            calls.append('ready')
            if fault=='timeout':raise TimeoutError('fixture timeout')
        def evaluate(self,script):calls.append('read');return copy.deepcopy(value)
    class Session:
        def __init__(self,options):self.options=options;self.page=Page();self.directory=tmp_path/'profile';self.timeout=25;self.deadline=time.monotonic()+25
        def __enter__(self):calls.append('open');return self
        def __exit__(self,*args):calls.append('close')
        def navigate(self,url):calls.append('navigate')
        def charge(self,action):pass
        def check_risk(self):pass
        def save(self,authenticated):calls.append('save')
        def require_login(self,message):raise NeedsInput('login',message)
        def pause_account(self,reason,message):raise NeedsInput(reason,message)
    monkeypatch.setattr(tmall_browser,'ChromiumSession',Session)
    return calls


@pytest.fixture(autouse=True)
def no_dns(monkeypatch):
    monkeypatch.setattr(socket,'getaddrinfo',lambda *a,**k:pytest.fail('Fixture collection must not access DNS'))


@pytest.mark.parametrize('source',['structured','parameter_text','response'])
def test_tmall_style_number_alias_is_preserved_for_archive_and_deduplication(source):
    from visual_style_agent.tmall_browser import parse_snapshot, response_product

    url='https://detail.tmall.com/item.htm?id=100'
    data=snapshot()
    data.update(properties={'品牌':'Adidas/阿迪达斯','类目':'卫衣'},parameters='')
    responses=[]
    if source=='structured':
        data['properties']['款号']='2026Sep-HM638-HL'
    elif source=='parameter_text':
        data['parameters']='参数信息\n款号\n2026Sep-HM638-HL'
    else:
        payload={'data':{'item':{'itemId':'100'},'props':{
            'groupProps':[{'参数信息':[{'款号':'2026Sep-HM638-HL'}]}]}}}
        responses=[response_product(json.dumps(payload).encode(),'100')]
    info=parse_snapshot(url,data,responses,variant_catalogue_sources=[])
    assert info['properties']['货号']=='2026Sep-HM638-HL'


def test_workbench_accepts_explicit_sports_jacket_title_when_category_field_is_absent():
    url='https://detail.tmall.com/item.htm?id=1083390960514'
    data=snapshot('1083390960514')
    data.update(product_title='复古宽松经典休闲运动外套卫衣',
                properties={'品牌':'Adidas/阿迪达斯','款号':'2026Sep-HM638-HL'},parameters='')
    settings={'verify_category_id':True,'variant_catalogue_sources':[]}
    with pytest.raises(tmall_browser.ProductEvidenceMissing,match='category'):
        parse_snapshot(url,data,**settings)
    info=parse_snapshot(url,data,**settings,allow_explicit_title_category=True)
    assert info['category']=='运动外套'
    assert info['category_source']=='explicit_product_title_type'
    assert info['properties']['货号']=='2026Sep-HM638-HL'
    data['product_title']='复古宽松经典休闲'
    with pytest.raises(tmall_browser.ProductEvidenceMissing,match='category'):
        parse_snapshot(url,data,**settings,allow_explicit_title_category=True)


@pytest.mark.parametrize('title',['复古宽松经典休闲','雪中飞长款羽绒服'])
def test_same_store_dataset_marks_unverifiable_category_unclassified_but_keeps_brand_required(title):
    url='https://detail.tmall.com/item.htm?id=1083390960514'
    data=snapshot('1083390960514')
    data.update(product_title=title,properties={'品牌':'Adidas/阿迪达斯','货号':'A1','填充物':'鹅绒'},parameters='')
    settings={'verify_category_id':True,'variant_catalogue_sources':[],'allow_explicit_title_category':True}
    with pytest.raises(tmall_browser.ProductEvidenceMissing,match='category'):
        parse_snapshot(url,data,**settings)
    info=parse_snapshot(url,data,**settings,allow_unknown_category=True)
    # 标题推断（如“羽绒服+填充物”）不是数据集认可的品类来源，同店范围下记为未分类而不是拒绝。
    assert (info['category'],info['category_source'])==('unclassified','not_provided_by_page')
    data['properties']={'货号':'A1'}
    with pytest.raises(tmall_browser.ProductEvidenceMissing) as error:
        parse_snapshot(url,data,**settings,allow_unknown_category=True)
    assert error.value.fields==('brand',)
    data['properties']={'品牌':'Adidas/阿迪达斯','品类':'夹克','货号':'A1'}
    assert parse_snapshot(url,data,**settings,allow_unknown_category=True)['category']=='夹克'


def test_real_tmall_dom_without_jsonld_identifies_brand_category_and_gallery():
    result=parse_snapshot('https://detail.tmall.com/item.htm?id=100',snapshot())
    assert result['brand']=='SNOW FLYING/雪中飞' and result['category']=='羽绒服'
    assert result['category_source']=='product_title_and_filling' and result['identity_source']=='tmall_dom'
    assert len(result['images'])==2 and result['images'][0]['role']=='main'


def test_value_before_label_cards_use_structured_properties_not_following_card_value():
    value=snapshot();value['parameters']='鹅绒\n填充物\n274-330g\n充绒量(g)\n品牌\nSNOW FLYING/雪中飞'
    value['properties']={'填充物':'鹅绒','品牌':'SNOW FLYING/雪中飞'}
    result=parse_snapshot('https://detail.tmall.com/item.htm?id=100',value)
    assert result['category']=='羽绒服' and result['properties']['填充物']=='鹅绒'


def test_matching_legacy_jsonld_browser_input_still_passes_identity():
    value=snapshot();value.update(parameters='',product_title='',images=[])
    value['jsonld']=[json.dumps({'@type':'Product','productID':'100','brand':'Alpha','category':'shoes','image':'https://img.alicdn.com/a.png'})]
    assert parse_snapshot('https://detail.tmall.com/item.htm?id=100',value)['category']=='shoes'


def test_business_api_session_expiry_is_not_a_successful_public_product():
    body=json.dumps({'ret':['FAIL_SYS_SESSION_EXPIRED::fixture-secret'],'data':{}}).encode()
    with pytest.raises(NeedsInput) as error:response_product(body,'100')
    assert error.value.reason=='login' and 'fixture-secret' not in str(error.value)


@pytest.mark.parametrize('login_prompt,reason',[(False,'platform_timeout'),(True,'login')])
def test_missing_account_header_does_not_falsely_expire_saved_cookie_state(tmp_path,monkeypatch,login_prompt,reason):
    monkeypatch.setenv('VSA_TMALL_LIVE_ENABLED','1')
    value=snapshot();value.update(authenticated=False,login_prompt=login_prompt)
    calls=install_browser(monkeypatch,tmp_path,value)
    config=options(tmp_path);write_json(Path(config['profile_directory'])/'session-status.json',{'status':'authenticated'})
    adapter=TmallPlatform(config|{'seed_url':'https://detail.tmall.com/item.htm?id=100'})
    assert adapter.validate_url(config.get('seed_url','https://detail.tmall.com/item.htm?id=100'))['reason']==reason
    assert 'save' not in calls and calls[-1]=='close'


@pytest.mark.parametrize('fault',['wrong_id','brand','filling','title','images'])
def test_incomplete_or_wrong_page_does_not_invent_identity(fault):
    value=snapshot()
    if fault=='wrong_id':value['url']='https://detail.tmall.com/item.htm?id=101'
    elif fault=='brand':value['parameters']=value['parameters'].replace('品牌\nSNOW FLYING/雪中飞\n','')
    elif fault=='filling':value['parameters']=value['parameters'].replace('填充物\n鹅绒\n','')
    elif fault=='title':value['product_title']='Unclassified product'
    else:value['images']=[]
    with pytest.raises(NeedsInput):parse_snapshot('https://detail.tmall.com/item.htm?id=100',value)


def test_response_parser_only_accepts_requested_item_and_selected_properties():
    data={'data':{'item':{'itemId':'100','title':'羽绒服','images':['//img.alicdn.com/a.jpg'],'categoryId':'cat'},
        'props':{'groupProps':[{'基本信息':[{'品牌':'Alpha'},{'填充物':'鹅绒'},{'private':'do not persist'}]}]},'account':{'token':'fixture-secret'}}}
    body=('callback('+json.dumps(data)+');').encode()
    result=response_product(body,'100')
    assert result['brand']=='Alpha' and 'fixture-secret' not in json.dumps(result) and 'private' not in result['properties']
    assert response_product(body,'101') is None
    with pytest.raises(NeedsInput):parse_snapshot('https://detail.tmall.com/item.htm?id=100',snapshot(),[result])


@pytest.mark.parametrize('url',['https://localhost/a.png','https://img.alicdn.com.evil.example/a.png','https://user:secret@img.alicdn.com/a.png','http://img.alicdn.com/a.png'])
def test_media_allows_only_credential_free_https_alibaba_cdn(url):
    with pytest.raises(AgentError):media_url(url)


def test_playwright_collect_saves_original_gallery_and_provenance_without_cookies(tmp_path,monkeypatch):
    value=snapshot();value['images'][1]['role']='detail'
    install_browser(monkeypatch,tmp_path,value)
    def download(session,url):
        out=BytesIO();Image.new('RGB',(120,160),'red' if 'main' in url else 'blue').save(out,format='WEBP');return out.getvalue()
    monkeypatch.setattr(tmall_browser.TmallBrowser,'download',staticmethod(download))
    adapter=TmallPlatform({'seed_url':'https://detail.tmall.com/item.htm?id=100','account_id':'fixture','session_directory':str(tmp_path/'sessions'),'asset_directory':str(tmp_path/'assets')})
    product=adapter.collect('seed');proof=json.loads(Path(product['asset']).with_suffix('.source.json').read_text())
    assert len(proof['gallery'])==2 and all(Path(p['original_path']).exists() for p in proof['gallery'])
    assert proof['identity_source']=='tmall_dom' and proof['missing_media']==[] and proof['truncated_media']==0
    assert 'cookies' not in json.dumps(proof)


def test_verified_product_page_collects_without_second_navigation(tmp_path,monkeypatch):
    url='https://detail.tmall.com/item.htm?id=100'
    value=snapshot()
    value['images'][1]['role']='detail'
    calls=install_browser(monkeypatch,tmp_path,value)
    config=options(tmp_path)|{'collection_auth_check':True}
    session=tmall_browser.ChromiumSession(config)
    verified=parse_snapshot(url,value,verify_category_id=True)
    session.verified_collection_page=(session.page,verified,())
    result=tmall_browser.TmallBrowser(config).read(url,lambda info,evidence,download:info,session=session)
    assert [row['role'] for row in result['images']]==['main','detail']
    assert session.verified_collection_page is None
    assert not {'navigate','open','close'} & set(calls)


def test_workbench_live_accepts_missing_article_number_but_requires_shop_link(tmp_path,monkeypatch):
    value=snapshot();value['parameters']='参数信息\n\n品牌\nSNOW FLYING/雪中飞\n填充物\n鹅绒'
    value['shop_url']='https://shop61401266.taobao.com/category.htm'
    install_browser(monkeypatch,tmp_path,value)
    config=options(tmp_path)|{'workbench_live':True,'media_scope':'main'}
    info=tmall_browser.TmallBrowser(config).read(value['url'],lambda info,evidence,download:info)
    assert info['properties'].get('货号') is None and info['shop']=='雪中飞官方旗舰店'
    del value['shop_url']
    with pytest.raises(NeedsInput) as error:
        tmall_browser.TmallBrowser(config).read(value['url'],lambda *args:pytest.fail('Do not consume unverified store'))
    assert error.value.reason=='page_unviewable' and error.value.fields==('shop_url',)


def test_gallery_shell_missing_identity_still_pauses_full_collection(tmp_path,monkeypatch):
    value=snapshot();value.update(product_title='',parameters='')
    value['images'].append({'role':'detail','url':'data:image/png;base64,placeholder'})
    install_browser(monkeypatch,tmp_path,value)
    with pytest.raises(NeedsInput) as error:
        tmall_browser.TmallBrowser(options(tmp_path)).read(value['url'],lambda *args:pytest.fail('Do not consume incomplete page'))
    assert error.value.reason=='platform_detail_missing'


def fake_driver(monkeypatch,cookies=None,page_factory=None):
    calls=[]
    class Page:
        url='https://detail.tmall.com/item.htm?id=100'
        def set_default_timeout(self,value):calls.append(('timeout',value))
        def evaluate(self,script):return {'origin':'https://detail.tmall.com','localStorage':[{'name':'fixture-session','value':'private-local-storage'}]}
        def is_closed(self):return False
        def close(self):calls.append(('close_page',None))
        def goto(self,*args,**kwargs):calls.append(('goto',None));return SimpleNamespace(status=200)
    class Context:
        def __init__(self):self.pages=[]
        def on(self,*args):pass
        def new_page(self):
            page=(page_factory or Page)();self.pages.append(page);return page
        def add_cookies(self,value):calls.append(('restore_cookies',copy.deepcopy(value)))
        def add_init_script(self,value):calls.append(('restore_storage',value))
        def cookies(self,urls):calls.append(('cookie_scope',urls));return copy.deepcopy(cookies or [])
        def close(self):calls.append(('close_context',None))
    class Chromium:
        def launch_persistent_context(self,path,**options):calls.append(('launch',path));return Context()
        def connect_over_cdp(self,url,**options):calls.append(('cdp',url));return SimpleNamespace(contexts=[Context()])
    class Driver:
        chromium=Chromium()
        def stop(self):calls.append(('stop',None))
    import playwright.sync_api
    monkeypatch.setattr(playwright.sync_api,'sync_playwright',lambda:SimpleNamespace(start=lambda:Driver()))
    return calls


def options(tmp_path):return {'account_id':'fixture','profile_directory':str(tmp_path/'private-profile'),'session_directory':str(tmp_path/'sessions')}


def test_private_session_snapshot_survives_restart_and_excludes_expired_foreign_cookies(tmp_path,monkeypatch):
    monkeypatch.setenv('VSA_TMALL_LIVE_ENABLED','1')
    cookie={'name':'fixture-session','value':'private-cookie','domain':'.taobao.com','path':'/','expires':time.time()+5000,'httpOnly':True,'secure':True,'sameSite':'Lax'}
    foreign=cookie|{'domain':'.other.example'}
    calls=fake_driver(monkeypatch,[cookie,foreign]);config=options(tmp_path)
    with ChromiumSession(config) as session:session.save(True)
    path=Path(config['profile_directory'])/'session-state.json'
    assert path.stat().st_mode&0o777==0o600 and path.parent.stat().st_mode&0o777==0o700
    state=json.loads(path.read_text());assert len(state['cookies'])==1
    state['cookies'].append(cookie|{'name':'expired','expires':time.time()-10});write_json(path,state)
    calls=fake_driver(monkeypatch,[])
    with ChromiumSession(config):pass
    restored=[value for name,value in calls if name=='restore_cookies'][-1]
    assert restored==[cookie] and any(name=='restore_storage' for name,_ in calls)
    public=json.dumps(session_status(config));assert 'private-cookie' not in public and 'private-local-storage' not in public


def test_cdp_detaches_only_own_page_and_does_not_close_external_context(tmp_path,monkeypatch):
    monkeypatch.setenv('VSA_TMALL_LIVE_ENABLED','1');calls=fake_driver(monkeypatch)
    with ChromiumSession(options(tmp_path)|{'cdp_url':'http://127.0.0.1:9222'}):pass
    names=[name for name,_ in calls]
    assert 'cdp' in names and 'close_page' in names and 'stop' in names and 'close_context' not in names


@pytest.mark.parametrize('endpoint',['https://remote.example','http://192.168.1.1:9222','http://user:secret@127.0.0.1:9222','http://127.0.0.1:9222/?token=secret'])
def test_cdp_rejects_remote_or_credentialed_endpoints(tmp_path,endpoint):
    with pytest.raises(AgentError):ChromiumSession(options(tmp_path)|{'cdp_url':endpoint})


def test_explicit_login_pause_prevents_automatic_refresh_and_preserves_saved_state(tmp_path,monkeypatch):
    monkeypatch.setenv('VSA_TMALL_LIVE_ENABLED','1');calls=fake_driver(monkeypatch);config=options(tmp_path)
    with ChromiumSession(config) as session:
        write_json(session.directory/'session-state.json',{'cookies':[],'origins':[]})
        with pytest.raises(NeedsInput):session.require_login('Login expired')
        with pytest.raises(NeedsInput,match='paused'):session.navigate('https://detail.tmall.com/item.htm?id=100')
        assert (session.directory/'session-state.json').exists()
    assert not any(name=='goto' for name,_ in calls)


@pytest.mark.parametrize('visible,reason',[(True,'captcha'),(False,'platform_restricted')])
def test_collection_preflight_distinguishes_visible_captcha_from_access_block(tmp_path,monkeypatch,visible,reason):
    monkeypatch.setenv('VSA_TMALL_LIVE_ENABLED','1')
    fake_driver(monkeypatch)
    config=options(tmp_path)|{'collection_auth_check':True}
    url='https://detail.tmall.com/item.htm?id=100'
    with ChromiumSession(config) as session:
        session.expected_url=url
        session.response_risk='captcha'
        monkeypatch.setattr(session,'risk_signal',lambda:{'challenge':visible,'url':url})
        with pytest.raises(NeedsInput) as failure:session.check_risk()
    assert failure.value.reason==reason
    saved=session_status(config)
    assert saved['reason']==reason and saved['verification_url']==url


def test_collection_login_pause_remembers_the_product_currently_being_collected(tmp_path,monkeypatch):
    monkeypatch.setenv('VSA_TMALL_LIVE_ENABLED','1')
    fake_driver(monkeypatch)
    config=options(tmp_path)|{'collection_auth_check':True}
    current='https://detail.tmall.com/item.htm?id=103'
    with ChromiumSession(config) as session:
        session.expected_url=current
        with pytest.raises(NeedsInput,match='Login expired'):session.require_login('Login expired')
    assert session_status(config)['verification_url']==current


def test_waiting_for_user_login_still_stops_on_explicit_restriction(tmp_path,monkeypatch):
    monkeypatch.setenv('VSA_TMALL_LIVE_ENABLED','1')
    fake_driver(monkeypatch)
    config=options(tmp_path)|{'collection_auth_check':True}
    with ChromiumSession(config,allow_login=True) as session:
        session.enforce_access({'login':True},awaiting_login=True)
        with pytest.raises(NeedsInput) as failure:
            session.enforce_access({'login':True,'blocked':True},awaiting_login=True)
    assert failure.value.reason=='platform_restricted'


@pytest.mark.parametrize('measured,limit',[(False,60),(True,30)])
def test_account_budget_is_shared_across_browser_restarts(tmp_path,monkeypatch,measured,limit):
    from contextlib import ExitStack
    from visual_style_agent.collection_metrics import CollectionMetrics

    monkeypatch.setenv('VSA_TMALL_LIVE_ENABLED','1');fake_driver(monkeypatch);config=options(tmp_path)
    with ExitStack() as stack:
        metrics=stack.enter_context(CollectionMetrics(tmp_path/'measurements').attempt()) if measured else None
        def open_session(value):
            session=ChromiumSession(value);session.metrics=metrics
            return session
        action='navigate' if measured else 'read'
        with open_session(config) as session:
            for _ in range(limit):session.charge(action)
        with open_session(config) as session:
            with pytest.raises(NeedsInput) as error:session.charge(action)
            assert error.value.reason=='platform_budget'
            activity=json.loads((session.account_directory/'activity.json').read_text())
            timestamps=activity['navigation_times' if measured else 'other_operation_times']
            assert error.value.retry_at==timestamps[0]+600
            assert len(timestamps)==limit
        with open_session(config|{'profile_directory':str(tmp_path/'second-profile')}) as session:
            with pytest.raises(NeedsInput) as error:session.charge(action)
            assert error.value.reason=='platform_budget'
            assert error.value.retry_at==timestamps[0]+600


def test_cdn_redirect_is_revalidated_and_platform_cookies_are_not_passed(monkeypatch):
    monkeypatch.setattr(tmall_browser.time,'sleep',lambda seconds:None)
    calls=[]
    class Response:
        status=302;headers={'location':'https://private.example/image.png'}
        def dispose(self):calls.append('dispose_response')
    class Client:
        def get(self,url,**kwargs):calls.append((url,kwargs));return Response()
        def dispose(self):calls.append('dispose_client')
    class Request:
        def new_context(self,**kwargs):assert kwargs=={};return Client()
    session=SimpleNamespace(metrics=None,charge=lambda action:None,check_risk=lambda:None,media_cache={},media_stats={'cdn_requests':0},
        random=SimpleNamespace(uniform=lambda a,b:2),playwright=SimpleNamespace(request=Request()))
    session.before_media_request=lambda:ChromiumSession.before_media_request(session)
    with pytest.raises(AgentError):tmall_browser.TmallBrowser.download(session,'https://img.alicdn.com/image.png')
    assert len([c for c in calls if isinstance(c,tuple)])==1 and 'dispose_client' in calls


def test_media_pause_keeps_checkpoint_and_resume_reuses_verified_downloads(tmp_path):
    adapter=TmallPlatform({'capture_manifest':None,'account_id':'fixture','asset_directory':str(tmp_path/'assets')})
    info=parse_snapshot('https://detail.tmall.com/item.htm?id=100',snapshot());calls=[]
    def first(url):
        calls.append(url)
        if 'second' in url:raise NeedsInput('platform_budget','Account budget reached')
        out=BytesIO();Image.new('RGB',(80,100),'red').save(out,format='PNG');return out.getvalue()
    with pytest.raises(NeedsInput):adapter._save_product('seed',info,b'fixture',first)
    proof=json.loads((tmp_path/'assets/100.source.json').read_text())
    assert proof['collection_status']=='paused' and len(proof['gallery'])==1
    def second(url):
        assert 'second' in url
        out=BytesIO();Image.new('RGB',(80,100),'blue').save(out,format='PNG');return out.getvalue()
    adapter._save_product('seed',info,b'fixture',second)
    proof=json.loads((tmp_path/'assets/100.source.json').read_text())
    assert proof['collection_status']=='complete' and proof['cached_media']==1 and len(proof['gallery'])==2


def test_missing_secondary_image_is_reported_as_partial_not_successful_full_gallery(tmp_path):
    adapter=TmallPlatform({'asset_directory':str(tmp_path/'assets')})
    info=parse_snapshot('https://detail.tmall.com/item.htm?id=100',snapshot())
    def download(url):
        if 'second' in url:raise AgentError('fixture CDN unavailable')
        out=BytesIO();Image.new('RGB',(80,100),'red').save(out,format='PNG');return out.getvalue()
    adapter._save_product('seed',info,b'fixture',download)
    proof=json.loads((tmp_path/'assets/100.source.json').read_text())
    assert proof['collection_status']=='partial' and len(proof['gallery'])==1 and len(proof['missing_media'])==1


@pytest.mark.parametrize('reason',['platform_budget','platform_timeout','platform_connection'])
def test_platform_wait_releases_slot_allows_other_brand_and_can_resume(tmp_path,monkeypatch,reason):
    from visual_style_agent.scheduler import Scheduler
    from visual_style_agent.worker import Worker
    from test_queue import submit
    queue=Scheduler(tmp_path/'data');worker=Worker(queue.store.root)
    batch=submit(queue,['mock://catalog/A/shoes/a','mock://catalog/B/shoes/b'])
    a,b=[row['id'] for row in batch['runs']]
    original=Worker.materialize
    def pause(self,agent,run):
        result=original(self,agent,run)
        if run['id']==a:raise NeedsInput(reason,'Fixture platform pause')
        return result
    monkeypatch.setattr(Worker,'materialize',pause)
    try:
        first=worker.once()
        assert first['id']==a and first['usage']=={}
        assert queue.store.db.execute('SELECT COUNT(*) FROM leases').fetchone()[0]==0
        assert worker.once()['id']==b
        monkeypatch.setattr(Worker,'materialize',original)
        if reason=='platform_budget':queue.enqueue(a,'resume')
        else:
            with queue.store.transaction():queue.store.db.execute('UPDATE runs SET next_run_at=0 WHERE id=?',(a,))
        result=worker.once()
        assert result['id']==a and result['reason']=='target_input' and len(queue.store.rounds(a))==5
    finally:worker.close();queue.close()


@pytest.mark.parametrize('structured',[True,False])
def test_shell_jacket_category_comes_from_explicit_subcategory_not_down_liner_title(structured):
    value=snapshot()
    value['product_title']='影视飓风羽绒内胆三合一冲锋衣STORMCREW通勤户外外套男'
    value['parameters']='参数信息\n\n品牌\n影视飓风\n细分款式\n冲锋衣\n货号\nB6-YR31'
    value['properties']={'品牌':'影视飓风','细分款式':'冲锋衣','货号':'B6-YR31'} if structured else {}
    result=parse_snapshot('https://detail.tmall.com/item.htm?id=100',value)
    assert result['category']=='冲锋衣' and result['category_source']=='product_subcategory_property'
    assert result['properties']['货号']=='B6-YR31'
    value['parameters']='参数信息\n\n品牌\n影视飓风';value['properties']={'品牌':'影视飓风','细分款式':'时尚潮流'}
    with pytest.raises(NeedsInput,match='category'):parse_snapshot('https://detail.tmall.com/item.htm?id=100',value)


@pytest.mark.parametrize('fault',['none','no_details','wrong_product','restricted','anonymous'])
def test_manual_recovery_requires_current_product_details_not_only_login_header(tmp_path,fault):
    config=options(tmp_path);session=ChromiumSession(config)
    value=snapshot('999' if fault=='wrong_product' else '100')
    value['authenticated']=fault!='anonymous'
    if fault!='no_details':value['images'].append({'role':'detail','url':'https://img.alicdn.com/detail.jpg'})
    class Page:
        url=value['url']
        def evaluate(self,script):
            if script==SNAPSHOT_JS:return copy.deepcopy(value)
            if 'detail_restricted' in script:return {'detail_restricted':fault=='restricted'}
            return {'origin':'https://detail.tmall.com','localStorage':[]}
    session.page=Page();session.context=SimpleNamespace(cookies=lambda urls:[])
    write_json(session.directory/'session-state.json',{'cookies':[{'value':'preserved-private-fixture'}],'origins':[]})
    original=(session.directory/'session-state.json').read_bytes()
    write_json(session.account_directory/'risk.json',{'status':'paused','reason':'platform_restricted','verification_url':'https://detail.tmall.com/item.htm?id=100'})
    if fault=='none':
        session.verify_product_access('https://detail.tmall.com/item.htm?id=100')
        risk=json.loads((session.account_directory/'risk.json').read_text())
        assert risk['status']=='active' and risk['access_verified'] is True
        assert risk['verification_url']=='https://detail.tmall.com/item.htm?id=100'
        assert session_status(config)['status']=='authenticated'
    else:
        with pytest.raises(NeedsInput) as error:session.verify_product_access('https://detail.tmall.com/item.htm?id=100')
        assert error.value.reason==('platform_verification_evidence' if fault=='no_details' else 'platform_restricted')
        assert session_status(config)['status']=='access_restricted'
        assert (session.directory/'session-state.json').read_bytes()==original
        assert session_status(config)['verification_url']=='https://detail.tmall.com/item.htm?id=100'


def test_recovery_waits_read_only_for_structured_category_and_detail(tmp_path,monkeypatch):
    config=options(tmp_path);session=ChromiumSession(config)
    url='https://detail.tmall.com/item.htm?id=100'
    value=snapshot()
    value.update(product_title='Fixture 穆勒拖鞋',properties={'品牌':'Fixture'},parameters='')
    snapshots=iter([value,value|{'current_category_id':'501','images':value['images']+[
        {'role':'detail','url':'https://img.alicdn.com/detail.jpg'}]}])
    actions=[];clock=[100.0]
    monkeypatch.setattr(browser_session.time,'monotonic',lambda:clock[0])
    monkeypatch.setattr(browser_session.time,'sleep',lambda delay:clock.__setitem__(0,clock[0]+delay))
    def evaluate(script):
        assert script==SNAPSHOT_JS
        actions.append('snapshot')
        return next(snapshots)
    session.page=SimpleNamespace(url=url,evaluate=evaluate,goto=lambda *args,**kwargs:pytest.fail('No extra navigation'))
    session.check_risk=lambda:actions.append('risk')
    session.save=lambda authenticated:actions.append('save')
    write_json(session.account_directory/'risk.json',{'status':'paused','reason':'platform_restricted','verification_url':url})
    session.verify_product_access(url,deadline=102)
    assert actions==['risk','snapshot','risk','snapshot','risk','save']
    assert json.loads((session.account_directory/'risk.json').read_bytes())['access_verified'] is True


@pytest.mark.parametrize('source',['explicit_label','jsonld','unrelated_jsonld'])
def test_recovery_merges_only_bound_category_without_losing_dom_detail(source):
    url='https://detail.tmall.com/item.htm?id=100'
    value=snapshot()
    value.update(product_title='Fixture 穆勒拖鞋',properties={'品牌':'Fixture'},parameters='')
    value['images'].append({'role':'detail','url':'https://img.alicdn.com/detail.jpg'})
    if source=='explicit_label':
        value['parameters']='参数信息\n\n商品类目\n穆勒拖鞋'
    else:
        value['jsonld']=[json.dumps({'@graph':[{'@type':'Product','productID':'999','category':'其他商品'},
            {'@type':'Product','productID':'100' if source=='jsonld' else '998','category':{'name':'穆勒拖鞋'}}]})]
    if source=='unrelated_jsonld':
        with pytest.raises(NeedsInput,match='category'):
            parse_snapshot(url,value,verify_category_id=True)
    else:
        result=parse_snapshot(url,value,verify_category_id=True)
        assert result['category']=='穆勒拖鞋' and result['images'][-1]['role']=='detail'


@pytest.mark.parametrize('source',['same_product','different_item','different_frame','conflict','restricted'])
def test_recovery_uses_only_observed_same_page_and_product_category(tmp_path,source):
    from visual_style_agent.tmall import product_link

    config=options(tmp_path);session=ChromiumSession(config,allow_login=True)
    url='https://detail.tmall.com/item.htm?id=100'
    value=snapshot()
    value.update(product_title='Fixture 穆勒拖鞋',properties={'品牌':'Fixture'},parameters='')
    value['images'].append({'role':'detail','url':'https://img.alicdn.com/detail.jpg'})
    if source=='conflict':value['current_category_id']='444'
    def evaluate(script):
        if script==SNAPSHOT_JS:return value
        assert 'detail_restricted' in script
        return {}
    session.page=SimpleNamespace(url=url,evaluate=evaluate,goto=lambda *args,**kwargs:pytest.fail('No navigation during proof'))
    session.page.main_frame=SimpleNamespace(page=session.page)
    session.owned_pages=[session.page]
    session.recovery_response_page=session.page
    session.recovery_target=product_link(url)
    frames=SimpleNamespace(page=session.page) if source=='different_frame' else session.page.main_frame
    body=json.dumps({'data':{'item':{'itemId':'999' if source=='different_item' else '100','categoryId':'501'}}}).encode()
    response=SimpleNamespace(url='https://h5api.m.taobao.com/h5/mtop.taobao.pcdetail.data.get/1.0/',
        status=403 if source=='restricted' else 200,request=SimpleNamespace(frame=frames,resource_type='xhr'),body=lambda:body)
    session.observe_response(response)
    session.save=lambda authenticated:None
    risk=session.account_directory/'risk.json'
    write_json(risk,{'status':'paused','reason':'platform_restricted','verification_url':url})
    if source=='same_product':
        session.verify_product_access(url)
        assert json.loads(risk.read_bytes())['access_verified'] is True
        return
    with pytest.raises(NeedsInput) as failure:session.verify_product_access(url)
    assert failure.value.reason==('platform_restricted' if source=='restricted' else 'platform_verification_evidence')
    assert json.loads(risk.read_bytes())['status']=='paused'


@pytest.mark.parametrize('reason',['platform_restricted','platform_detail_missing'])
def test_detail_restriction_survives_restart_and_rejects_homepage_recovery_before_browser_launch(tmp_path,monkeypatch,reason):
    monkeypatch.setenv('VSA_TMALL_LIVE_ENABLED','1');calls=fake_driver(monkeypatch);config=options(tmp_path)
    with ChromiumSession(config) as session:
        session.save(True)
        with pytest.raises(NeedsInput):session.pause_account(reason,'Fixture detail restriction')
        with pytest.raises(NeedsInput):session.require_login('Later login failure must not erase restriction')
        with pytest.raises(NeedsInput):session.navigate(snapshot()['url'])
    launches=sum(name=='launch' for name,_ in calls)
    with pytest.raises(NeedsInput) as error:
        with ChromiumSession(config):pytest.fail('Paused account must not open a browser')
    assert error.value.reason==reason
    with pytest.raises(NeedsInput) as error:browser_session.login(config,'https://www.taobao.com')
    assert error.value.reason==reason
    assert sum(name=='launch' for name,_ in calls)==launches
    assert not any(name=='goto' for name,_ in calls)


@pytest.mark.parametrize('original_unavailable',[False,True])
def test_album_original_download_keeps_occurrences_and_sku_asset_references(tmp_path,original_unavailable):
    from visual_style_agent.collection_design import freeze_collection

    thumbnail='https://img.alicdn.com/coat.jpg_q50.jpg_.webp'
    alias='https://gw.alicdn.com/coat.jpg_.webp'
    original='https://img.alicdn.com/coat.jpg'
    detail='https://img.alicdn.com/description.jpg'
    assets=[{'url':thumbnail,'role':'main'},{'url':alias,'role':'gallery'},{'url':detail,'role':'detail'}]
    info=parse_snapshot('https://detail.tmall.com/item.htm?id=100',snapshot()|{'images':assets})
    info.update(images=tmall_browser.album_downloads(info['images']),media_scope='full',
        variants={'selected_sku_id':'123','source_observed':True,'source_truncated':False,'skcs':[],
            'skus':[{'sku_id':'123','image_urls':[alias]}]})
    adapter=TmallPlatform({'asset_directory':str(tmp_path),'collection_dataset_version':1})
    calls=[]
    def download(url):
        calls.append(url)
        if url==original and original_unavailable:raise ProductUnavailable('Fixture original missing')
        image=BytesIO()
        Image.new('RGB',(90,120) if url==thumbnail else (180,240),'blue' if url==detail else 'red').save(image,format='PNG')
        return image.getvalue()
    product=adapter._save_product('seed',info,b'fixture',download)
    assert calls==([original,thumbnail,detail] if original_unavailable else [original,detail])
    manifest=json.loads((tmp_path/'100.source.json').read_text())
    assert [row['source_url'] for row in manifest['media_occurrences']]==[thumbnail,alias,detail]
    row=manifest['gallery'][0]
    assert row['width']==(90 if original_unavailable else 180)
    assert row['source_url']==thumbnail and row.get('download_url',thumbnail)==(thumbnail if original_unavailable else original)
    assert manifest['variants']['skus'][0]['images'][0]['sha256']==row['sha256']
    assert manifest['duplicate_sources'][0]['source_url']==alias
    assert freeze_collection(product)['occurrences'][1]['asset_id']=='seed@1'
    adapter._save_product('seed',info,b'fixture',lambda url:pytest.fail('Verified product pixels should be reused'))
    assert tmall_browser.original_media_url('https://img.alicdn.com/noextension_.webp').endswith('/noextension_.webp')
    assert tmall_browser.original_media_url(thumbnail+'?signature=fixture')==thumbnail+'?signature=fixture'
