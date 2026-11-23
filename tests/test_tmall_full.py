"""Frozen six-product full collection, offline fixtures only."""
import copy
import json
from pathlib import Path
from threading import Barrier, current_thread

import pytest

from visual_style_agent import tmall,tmall_browser
from visual_style_agent.collection_design import freeze_collection
from visual_style_agent.domain import AgentError,NeedsInput
from visual_style_agent.tmall import TmallPlatform
from test_tmall_discovery import install_discovery,item,image_bytes


def frozen_collection(tmp_path,monkeypatch):
    platform,_,_,_=install_discovery(tmp_path/'main',monkeypatch)
    source=platform.collect_reference_set();calls=[];downloads=[];faults={}
    class Browser:
        def __init__(self,options):self.options=options
        def read(self,url,consume=None):
            ident=url.split('id=')[1];calls.append(ident);info=copy.deepcopy(item(ident))
            info.update(media_scope='full',unrequested_modules=[],images=[{'url':f'https://img.alicdn.com/{ident}.png','role':'main'},
                {'url':f'https://img.alicdn.com/{ident}01.png','role':'gallery'},{'url':f'https://img.alicdn.com/{ident}02.png','role':'detail'}])
            def download(source):
                downloads.append(source)
                if source in faults:raise faults[source]
                return image_bytes(Path(source).stem)
            return consume(info,json.dumps(info).encode(),download)
    monkeypatch.setattr(tmall_browser,'TmallBrowser',Browser)
    config=platform.options|{'asset_directory':str(tmp_path/'full'),'media_scope':'full','max_images':60,
        'reference_manifest':str(Path(platform.options['asset_directory'])/'reference-set.json')}
    return TmallPlatform(config),calls,downloads,faults,source


def test_frozen_main_set_extends_to_full_and_restart_uses_complete_verified_files(tmp_path,monkeypatch):
    platform,calls,downloads,_,source=frozen_collection(tmp_path,monkeypatch)
    result=platform.collect_reference_set();assert result['canonical_ids']==source['canonical_ids']
    assert len(calls)==6 and len(downloads)==18 and result['distinct_primary_hashes']==6
    for row in result['products']:
        proof=json.loads(Path(row['asset']).with_suffix('.source.json').read_text())
        assert proof['collection_status']=='complete' and proof['media_scope']=='full' and len(proof['gallery'])==3
    again=TmallPlatform(platform.options).collect_reference_set()
    assert again==result and len(calls)==6 and len(downloads)==18
    assert result['model_calls']==result['image_generation_calls']==0


def test_frozen_partial_product_resumes_without_revisiting_completed_products_or_downloading_verified_images(tmp_path,monkeypatch):
    platform,calls,downloads,faults,_=frozen_collection(tmp_path,monkeypatch)
    url='https://img.alicdn.com/10202.png';faults[url]=NeedsInput('collection_paused','Local checkpoint fixture')
    with pytest.raises(NeedsInput):platform.collect_reference_set()
    root=Path(platform.options['asset_directory']);state=json.loads((root/'reference-set-progress.json').read_text())
    assert state['status']=='paused' and len(state['products'])==2
    assert len(json.loads((root/'102.source.json').read_text())['gallery'])==2
    faults.clear();count=len(downloads);result=TmallPlatform(platform.options).collect_reference_set()
    assert len(result['products'])==6 and calls.count('100')==calls.count('101')==1 and calls.count('102')==2
    assert downloads[count:][0]==url and len(downloads[count:])==10
    assert json.loads((root/'102.source.json').read_text())['cached_media']==2


def test_frozen_cache_is_rechecked_for_hash_and_store_identity(tmp_path,monkeypatch):
    platform,calls,_,_,_=frozen_collection(tmp_path,monkeypatch);result=platform.collect_reference_set()
    Path(result['products'][1]['asset']).write_bytes(b'corrupted')
    proof=Path(result['products'][0]['asset']).with_suffix('.source.json');value=json.loads(proof.read_text());value['shop_url']=None;proof.write_text(json.dumps(value))
    TmallPlatform(platform.options).collect_reference_set()
    assert calls.count('100')==calls.count('101')==2 and calls.count('102')==1


def test_partial_full_collection_does_not_publish_successful_six_set(tmp_path,monkeypatch):
    platform,_,_,_,_=frozen_collection(tmp_path,monkeypatch);platform.options['max_images']=2
    with pytest.raises(NeedsInput) as error:platform.collect_reference_set()
    root=Path(platform.options['asset_directory']);assert error.value.reason=='needs_evidence'
    assert not (root/'reference-set.json').exists() and json.loads((root/'100.source.json').read_text())['truncated_media']==1


def test_frozen_source_change_is_rejected_without_new_page_visits(tmp_path,monkeypatch):
    platform,calls,_,_,_=frozen_collection(tmp_path,monkeypatch);platform.collect_reference_set()
    path=Path(platform.options['reference_manifest']);value=json.loads(path.read_text());value['annotation']='changed source';path.write_text(json.dumps(value))
    with pytest.raises(NeedsInput):TmallPlatform(platform.options).collect_reference_set()
    assert len(calls)==6


def test_frozen_duplicate_ids_and_in_place_extension_are_rejected_before_visits(tmp_path,monkeypatch):
    platform,calls,_,_,_=frozen_collection(tmp_path,monkeypatch);path=Path(platform.options['reference_manifest'])
    with pytest.raises(AgentError):TmallPlatform(platform.options|{'asset_directory':str(path.parent)}).collect_reference_set()
    value=json.loads(path.read_text());value['products'][1]=copy.deepcopy(value['products'][0]);path.write_text(json.dumps(value))
    with pytest.raises(AgentError):platform.collect_reference_set()
    assert not calls


def test_fixed_page_pause_survives_restart_and_does_not_spend_budget_while_waiting(tmp_path,monkeypatch):
    from visual_style_agent import browser_session
    from visual_style_agent.browser_session import ChromiumSession,session_status
    from test_playwright_collection import fake_driver,options
    monkeypatch.setenv('VSA_TMALL_LIVE_ENABLED','1');calls=fake_driver(monkeypatch);clock=[1000.0]
    monkeypatch.setattr(browser_session.time,'time',lambda:clock[0]);config=options(tmp_path)
    for index in range(3):
        with ChromiumSession(config) as session:
            session.navigate('https://detail.tmall.com/item.htm?id=100')
        if index<2:clock[0]+=120
    status=session_status(config);assert 'navigation_pause_kind' not in status and status['next_navigation_at']==1420
    with pytest.raises(NeedsInput) as error:
        with ChromiumSession(config) as session:session.navigate('https://detail.tmall.com/item.htm?id=101')
    from visual_style_agent.browser_session import account_store
    state=json.loads((account_store(config)/'activity.json').read_text())
    assert error.value.reason=='platform_budget' and state['navigation_count']==3 and len(state['navigation_times'])==3
    assert sum(name=='goto' for name,_ in calls)==3
    assert sum(name=='launch' for name,_ in calls)==3


def test_old_session_status_requests_verification_but_does_not_infer_login_expiry_from_one_cookie(tmp_path,monkeypatch):
    import time
    from visual_style_agent.browser_session import ChromiumSession,session_status
    from visual_style_agent.storage import write_json
    from test_playwright_collection import fake_driver,options
    monkeypatch.setenv('VSA_TMALL_LIVE_ENABLED','1');fake_driver(monkeypatch);config=options(tmp_path)
    write_json(Path(config['profile_directory'])/'session-status.json',{'status':'authenticated','last_verified_at':time.time()-86400,'next_cookie_expiry':time.time()-1000})
    assert session_status(config)['verification_required'] is True and session_status(config)['status']=='authenticated'
    with ChromiumSession(config) as session:session.save(True)
    assert session_status(config)['verification_required'] is False


def test_browser_response_image_is_reused_without_another_cdn_request_or_operation_charge():
    from types import SimpleNamespace
    from visual_style_agent.tmall_browser import TmallBrowser
    source='https://img.alicdn.com/loaded.png';data=image_bytes(100)
    def unexpected(*a,**k):pytest.fail('Already loaded image must not cause another download')
    session=SimpleNamespace(media_cache={},media_cache_bytes=0,media_stats={'browser_cache_hits':0,'cdn_requests':0},check_risk=lambda:None,charge=unexpected,
        playwright=SimpleNamespace(request=SimpleNamespace(new_context=unexpected)))
    response=SimpleNamespace(url=source,status=200,request=SimpleNamespace(resource_type='image'),headers={'content-type':'image/png'},body=lambda:data)
    TmallBrowser.capture_media(session,response);assert TmallBrowser.download(session,source)==data
    assert session.media_stats=={'browser_cache_hits':1,'cdn_requests':0} and session.media_cache_bytes==len(data)
    session.check_risk=lambda:(_ for _ in ()).throw(NeedsInput('login','Fixture restriction'))
    with pytest.raises(NeedsInput):TmallBrowser.download(session,source)
    assert session.media_stats['browser_cache_hits']==1


@pytest.mark.parametrize('url,status,headers',[('https://private.example/a.png',200,{'content-type':'image/png'}),
    ('https://img.alicdn.com/a.png',403,{'content-type':'image/png'}),('https://img.alicdn.com/a.png',200,{'content-type':'text/html'}),
    ('https://img.alicdn.com/a.png',200,{'content-type':'image/png','content-length':'25000001'})])
def test_browser_media_cache_does_not_consume_untrusted_or_oversized_response_bodies(url,status,headers):
    from types import SimpleNamespace
    from visual_style_agent.tmall_browser import TmallBrowser
    session=SimpleNamespace(media_cache={},media_cache_bytes=0)
    response=SimpleNamespace(url=url,status=status,headers=headers,request=SimpleNamespace(resource_type='image'),body=lambda:pytest.fail('Unexpected response body read'))
    TmallBrowser.capture_media(session,response);assert not session.media_cache


@pytest.mark.parametrize('status',[401,403,429])
def test_explicit_cdn_restriction_stops_after_one_request_and_pauses_account(status,monkeypatch):
    from types import SimpleNamespace
    from visual_style_agent.tmall_browser import TmallBrowser
    calls=[];waits=[];monkeypatch.setattr(tmall_browser.time,'sleep',waits.append)
    response=SimpleNamespace(status=status,headers={},dispose=lambda:calls.append('response_closed'))
    client=SimpleNamespace(get=lambda *a,**k:calls.append('request') or response,dispose=lambda:calls.append('client_closed'))
    def pause(reason,message):calls.append('paused');raise NeedsInput(reason,message)
    from visual_style_agent.browser_session import ChromiumSession
    session=SimpleNamespace(metrics=None,media_cache={},media_stats={'cdn_requests':0},check_risk=lambda:None,charge=lambda a:calls.append(a),
        random=SimpleNamespace(uniform=lambda a,b:4),pause_account=pause,playwright=SimpleNamespace(request=SimpleNamespace(new_context=lambda:client)))
    session.before_media_request=lambda:ChromiumSession.before_media_request(session)
    with pytest.raises(NeedsInput) as error:TmallBrowser.download(session,'https://img.alicdn.com/a.png')
    assert error.value.reason==('login' if status==401 else 'platform_restricted') and calls.count('request')==1 and 'paused' in calls and 'client_closed' in calls and waits==[4]


@pytest.mark.parametrize('recovers',[True,False])
def test_workbench_retries_only_one_cdn_reset_at_the_normal_pace(recovers):
    from types import SimpleNamespace
    from playwright.sync_api import Error as BrowserError
    from visual_style_agent.tmall_browser import TmallBrowser

    events=[]
    response=SimpleNamespace(status=200,headers={},body=lambda:b'fixture',dispose=lambda:events.append('response_closed'))

    def get(*args,**kwargs):
        events.append('request')
        if not recovers or events.count('request')==1:
            raise BrowserError('connection reset (ECONNRESET)')
        return response

    client=SimpleNamespace(get=get,dispose=lambda:events.append('client_closed'))
    session=SimpleNamespace(options={'workbench_live':True},metrics=None,media_cache={},
        media_stats={'cdn_requests':0},check_risk=lambda:None,before_media_request=lambda:events.append('pace'),
        playwright=SimpleNamespace(request=SimpleNamespace(new_context=lambda:client)))
    url='https://img.alicdn.com/test.png'
    if recovers:
        assert TmallBrowser.download(session,url)==b'fixture'
    else:
        with pytest.raises(NeedsInput,match='CDN connection was reset') as error:
            TmallBrowser.download(session,url)
        assert error.value.reason=='platform_connection'
    assert events[:4]==['pace','request','pace','request']
    assert events[-1]=='client_closed' and session.media_stats['cdn_requests']==2


@pytest.mark.parametrize('reason,expected_saves',[('collection_paused',2),('login',1)])
def test_normal_local_interruption_updates_cookie_snapshot_but_risk_does_not_overwrite_pause(tmp_path,monkeypatch,reason,expected_saves):
    from test_playwright_collection import install_browser,options,snapshot
    from visual_style_agent.tmall_browser import TmallBrowser
    value=snapshot();value['images'].append({'role':'detail','url':'https://img.alicdn.com/detail.jpg'})
    calls=install_browser(monkeypatch,tmp_path,value)
    def stop(*a):raise NeedsInput(reason,'Fixture interruption')
    with pytest.raises(NeedsInput):TmallBrowser(options(tmp_path)).read(item(100)['source_url'],stop)
    assert calls.count('save')==expected_saves


@pytest.mark.parametrize('count,expected',[(tmall_browser.DOM_IMAGE_LIMIT,['dom_image_limit']),(120,[]),(80,[])])
def test_dom_collection_limit_is_reported_as_incomplete_instead_of_full_success(tmp_path,monkeypatch,count,expected):
    from test_playwright_collection import snapshot,install_browser,options
    from visual_style_agent.tmall import MAX_IMAGES
    from visual_style_agent.tmall_browser import TmallBrowser
    assert tmall_browser.DOM_IMAGE_LIMIT>MAX_IMAGES and 'slice(0,80)' not in tmall_browser.SNAPSHOT_JS
    value=snapshot();value['images']=[{'role':'main' if i==0 else 'detail','url':f'https://img.alicdn.com/{i}.png'} for i in range(count)]
    install_browser(monkeypatch,tmp_path,value)
    info=TmallBrowser(options(tmp_path)).read(item(100)['source_url'],lambda info,*a:info)
    assert info['missing_modules']==expected


def test_reference_cannot_widen_seed_store_aliases_using_its_own_source_receipt(tmp_path,monkeypatch):
    platform,calls,_,_,_=frozen_collection(tmp_path,monkeypatch)
    document=json.loads(Path(platform.options['reference_manifest']).read_text());proof=Path(document['products'][1]['asset']).with_suffix('.source.json')
    value=json.loads(proof.read_text());value['shop_url']='https://shop999.taobao.com/category.htm';proof.write_text(json.dumps(value))
    with pytest.raises(AgentError):platform.collect_reference_set()
    assert not calls


def test_resuming_damaged_complete_set_removes_stale_final_receipt_before_waiting(tmp_path,monkeypatch):
    platform,_,_,_,_=frozen_collection(tmp_path,monkeypatch);result=platform.collect_reference_set();root=Path(platform.options['asset_directory'])
    Path(result['products'][1]['asset']).write_bytes(b'corrupted')
    def pause(*a):raise NeedsInput('platform_budget','Fixture cooldown')
    monkeypatch.setattr(platform,'collect',pause)
    with pytest.raises(NeedsInput):platform.collect_reference_set()
    assert not (root/'reference-set.json').exists() and json.loads((root/'reference-set-progress.json').read_text())['status']=='paused'


@pytest.mark.parametrize('where',['prepare','graph'])
def test_timed_platform_rest_releases_queue_and_resumes_after_restart_without_manual_input(tmp_path,monkeypatch,where):
    import time
    from visual_style_agent.adapters import MockPlatform
    from visual_style_agent.scheduler import Scheduler
    from visual_style_agent.worker import Worker
    from test_queue import submit
    root=tmp_path/'queue';queue=Scheduler(root);worker=Worker(root);due=time.time()+180
    a=submit(queue,['mock://catalog/A/shoes/one'],config={'platform_options':{'account_id':'cooling'}})['runs'][0]['id']
    b=submit(queue,['mock://catalog/B/shoes/one'],config={'platform_options':{'account_id':'other'}})['runs'][0]['id']
    original=Worker.materialize if where=='prepare' else MockPlatform.collect
    if where=='prepare':
        def rest(self,agent,run):
            value=original(self,agent,run)
            if run['id']==a:raise NeedsInput('platform_budget','Fixture batch rest',retry_at=due)
            return value
        monkeypatch.setattr(Worker,'materialize',rest)
    else:
        def rest(self,ident):
            if self.options.get('account_id')=='cooling':raise NeedsInput('platform_budget','Fixture batch rest',retry_at=due)
            return original(self,ident)
        monkeypatch.setattr(MockPlatform,'collect',rest)
    try:
        first=worker.once();assert first['id']==a and first['status']=='queued' and first['next_run_at']==due and first['retries']==0 and first['usage']=={}
        assert queue.store.db.execute('SELECT COUNT(*) FROM leases').fetchone()[0]==0
        assert queue.store.get(a,'waiting','current')['retry_at']==due
        worker.close();queue.close();queue=Scheduler(root);worker=Worker(root)
        assert worker.once()['id']==b and worker.once() is None
        if where=='prepare':monkeypatch.setattr(Worker,'materialize',original)
        else:monkeypatch.setattr(MockPlatform,'collect',original)
        with queue.store.transaction():queue.store.db.execute('UPDATE runs SET next_run_at=0 WHERE id=?',(a,))
        final=worker.once();assert final['id']==a and final['reason']=='target_input' and len(queue.store.rounds(a))==5
    finally:worker.close();queue.close()


def test_login_with_a_retry_timestamp_still_requires_explicit_resolution(tmp_path,monkeypatch):
    import time
    from visual_style_agent.scheduler import Scheduler
    from visual_style_agent.worker import Worker
    from test_queue import submit
    queue=Scheduler(tmp_path/'queue');worker=Worker(queue.store.root)
    a=submit(queue,['mock://catalog/A/shoes/one'],config={'platform_options':{'account_id':'shared'}})['runs'][0]['id'];original=Worker.materialize
    def pause(self,agent,run):original(self,agent,run);raise NeedsInput('login','Fixture risk',retry_at=time.time()+180)
    monkeypatch.setattr(Worker,'materialize',pause)
    try:
        result=worker.once();assert result['status']=='waiting_input' and result['reason']=='login' and result['next_run_at']==0
        assert queue.store.db.execute('SELECT COUNT(*) FROM resource_pauses').fetchone()[0]==1 and worker.once() is None
    finally:worker.close();queue.close()


@pytest.mark.parametrize('reason',['platform_budget','resource_busy'])
def test_link_validation_rest_is_persistent_and_does_not_block_other_links(tmp_path,reason):
    import time
    from visual_style_agent.links import Ingress,LinkWorker
    from visual_style_agent.scheduler import Scheduler
    from visual_style_agent.storage import canonical
    root=tmp_path/'queue';queue=Scheduler(root);calls=[];due=time.time()+180
    batch=Ingress(queue.store).submit({'items':['https://store.example/one','https://other.example/two']})
    def validate(url):
        calls.append(url)
        if 'store.example' in url:return {'status':'needs_input','reason':reason,'retry_at':due,'identity':{}}
        return {'status':'valid','reason':'fixture','identity':{'brand':{'namespace':'fixture','name':'Other'},'category':'shoes','product_id':'two'}}
    worker=LinkWorker(root,validate)
    try:
        first=worker.once();item=first['item_id'];assert first['reason']==reason
        state=queue.store.db.execute('SELECT * FROM link_checks WHERE item_id=?',(item,)).fetchone()
        assert state['status']=='pending' and state['owner'] is None and state['lease_until'] is None
        assert queue.batch(batch)['items'][0]['status']=='validating'
        worker.close();worker=LinkWorker(root,validate)
        assert worker.once()['status']=='valid' and worker.once() is None and len(calls)==2
        with queue.store.transaction():
            stored=json.loads(state['result']);stored['retry_at']=0
            queue.store.db.execute('UPDATE link_checks SET result=? WHERE item_id=?',(canonical(stored),item))
        worker.validator=lambda url:{'status':'valid','reason':'fixture','identity':{'brand':{'namespace':'fixture','name':'Original'},'category':'shoes','product_id':'one'}}
        assert worker.once()['status']=='valid' and len(queue.batch(batch)['runs'])==2
    finally:worker.close();queue.close()


def test_platform_validation_passes_only_local_cooldown_deadline_to_link_verdict(tmp_path,monkeypatch):
    platform,_,_,_,_=frozen_collection(tmp_path,monkeypatch)
    def paused(url):raise NeedsInput('platform_budget','Fixture local rest',retry_at=123456.0)
    monkeypatch.setattr(platform,'_page',paused)
    result=platform.validate_url(item(100)['source_url'])
    assert result=={'status':'needs_input','reason':'platform_budget','identity':{},'retry_at':123456.0}


def test_shared_platform_price_notice_does_not_count_as_product_description(tmp_path,monkeypatch):
    from test_playwright_collection import snapshot,install_browser,options
    from visual_style_agent.tmall_browser import TmallBrowser,PLATFORM_NOTICE_IMAGE
    value=snapshot();value['images'].append({'role':'detail','url':'https://img.alicdn.com/imgextra/'+PLATFORM_NOTICE_IMAGE+'.png'})
    install_browser(monkeypatch,tmp_path,value)
    with pytest.raises(NeedsInput) as error:
        TmallBrowser(options(tmp_path)).read(item(100)['source_url'],lambda *args:pytest.fail('Do not download without detail evidence'))
    assert error.value.reason=='platform_detail_missing'
    info=TmallBrowser(options(tmp_path)).read(item(100)['source_url'])[0]
    assert info['images'][-1]['role']=='notice'


@pytest.mark.parametrize('historical',[False,True])
def test_round_six_stops_after_third_candidate_loses_detail_and_resumes_checkpoint(tmp_path,monkeypatch,historical):
    from types import SimpleNamespace
    from test_playwright_collection import fake_driver,options,snapshot
    from visual_style_agent import browser_session,tmall_discovery
    from visual_style_agent.tmall_browser import SNAPSHOT_JS,TmallBrowser

    seed,first,second,affected,*remaining=['997257191853','1009227688222','1072229466216','811443604009','104001','104002']
    gallery_ids=[seed,first,second,affected,*remaining]
    urls={ident:item(ident)['source_url'] for ident in gallery_ids}
    shop=item(seed)['shop_url'];shop_name=item(seed)['shop']
    snapshots={}
    sources={}
    for index,ident in enumerate(gallery_ids):
        value=snapshot(ident)
        value.update(shop_url=shop,properties={'货号':ident,'品牌':'SNOW FLYING/雪中飞','填充物':'鹅绒'})
        value['images']=[{'role':'main','url':f'https://img.alicdn.com/{index*2+1}.png'}]
        sources[ident]={'role':'detail','url':f'https://img.alicdn.com/{index*2+2}.png'}
        if ident!=affected:value['images'].append(sources[ident])
        snapshots[urls[ident]]=value
    snapshots[urls[affected]]['images'].extend({'role':'gallery','url':f'https://img.alicdn.com/affected-{index}.png'} for index in range(5))
    listing={'url':shop,'title':shop_name,'authenticated':True,'next':[],
        'links':[{'url':urls[ident],'title':f'榜单第 {index} 名' if index<=3 else '同店候选'}
            for index,ident in enumerate(gallery_ids[1:],1)]}
    navigations=[];downloads=[];clock=[1000.0]

    class Page:
        url='about:blank'
        def set_default_timeout(self,*args):pass
        def wait_for_function(self,*args,**kwargs):pass
        def get_by_text(self,*args,**kwargs):return SimpleNamespace(count=lambda:0)
        def get_by_title(self,*args,**kwargs):return SimpleNamespace(first=SimpleNamespace(locator=lambda _:None))
        def on(self,*args):pass
        def remove_listener(self,*args):pass
        def is_closed(self):return False
        def close(self):pass
        def goto(self,url,**kwargs):
            self.url=url;navigations.append(url);return SimpleNamespace(status=200)
        def evaluate(self,script):
            if script==SNAPSHOT_JS:return copy.deepcopy(snapshots[self.url])
            if script==tmall_discovery.LISTING_JS:return copy.deepcopy(listing)
            if 'detail_restricted' in script:return {'url':self.url}
            if 'localStorage' in script:return {'origin':'https://detail.tmall.com','localStorage':[]}
            if 'my_itaobao' in script:return True
            pytest.fail('Unexpected browser read')

    def follow_link(session,locator,url):
        session.before_navigation('click');session.expected_url=url;session.page.goto(url)

    def download(session,url):
        downloads.append(url)
        return image_bytes(int(Path(url).stem))

    monkeypatch.setenv('VSA_TMALL_LIVE_ENABLED','1')
    monkeypatch.setattr(browser_session.time,'time',lambda:clock[0])
    monkeypatch.setattr(browser_session.time,'monotonic',lambda:clock[0])
    monkeypatch.setattr(browser_session.time,'sleep',lambda seconds:clock.__setitem__(0,clock[0]+seconds))
    monkeypatch.setattr(browser_session.ChromiumSession,'follow_link',follow_link)
    monkeypatch.setattr(TmallBrowser,'download',staticmethod(download))
    driver_calls=fake_driver(monkeypatch,page_factory=Page)
    history=tmp_path/'history';root=history/'data'/'assets'
    config=options(tmp_path)|{'seed_url':urls[seed],'asset_directory':str(root),'shared_collection_session':True,
        'discovery_rank':'verified_sales','discovery_entry':'seed_click','media_limit_policy':'verified_cap',
        'pacing':{'navigation_min_seconds':45,'navigation_seconds':45}}
    path=tmall_discovery.discovery_path(config)
    with pytest.raises(NeedsInput) as error:TmallPlatform(config).collect_reference_set()
    assert error.value.reason=='platform_detail_missing' and error.value.retry_at is None
    assert navigations==[urls[seed],shop,urls[first],urls[second],urls[affected]]
    assert len(downloads)==6 and not (root/(affected+'.source.json')).exists()
    metrics=json.loads((root/'collection-metrics.json').read_text())
    assert len(metrics['navigations'])==5 and metrics['risk_events'][-1]['kind']=='platform_detail_missing'
    checkpoint=json.loads(path.read_text())
    assert checkpoint['status']=='paused' and checkpoint['reason']=='platform_detail_missing'
    assert [row['id'] for row in checkpoint['verified']]==[first,second] and checkpoint['rejected']==[]
    assert (root/'.reference-set-seed.json').exists()
    manifests={ident:(root/(ident+'.source.json')).read_bytes() for ident in [seed,first,second]}
    other=config|{'profile_directory':str(tmp_path/'other-profile'),'asset_directory':str(tmp_path/'other-assets')}
    launched=len(driver_calls)
    status=browser_session.session_status(other)
    assert status['reason']=='platform_detail_missing' and status['verification_url']==urls[affected]
    assert TmallPlatform(other).validate_url(urls[seed])['reason']=='platform_detail_missing'
    assert len(driver_calls)==launched and len(navigations)==5
    if historical:
        from visual_style_agent.collection_recovery import import_collection
        from visual_style_agent.domain import AgentConfig,QueuePolicy
        from visual_style_agent.scheduler import Scheduler
        from visual_style_agent.storage import write_json
        from visual_style_agent.worker import Worker
        original='e2e-round-six'
        write_json(history/'report.json',{'job_id':original,'stage':'references','reason':'platform_detail_missing','passed':False})
        runner=Worker(tmp_path/'queue',policy=QueuePolicy(lease_seconds=600))
        queue=runner.scheduler
        registration=AgentConfig(execution='custom',platform_adapter='visual_style_agent.tmall:TmallPlatform',
            image_adapter='disabled',provider_module='/offline-fixture.mjs',platform_options=config)
        assert not queue.store.db.execute('SELECT 1 FROM runs').fetchone()
        assert import_collection(queue,history,registration)['id']==original
        assert import_collection(queue,history,registration)['id']==original and queue.claim() is None
        with pytest.raises(AgentError,match='verify'):queue.recover_collection(original,'retry')

    with pytest.raises(NeedsInput) as error:browser_session.login(config,urls[affected])
    assert error.value.reason=='platform_verification_evidence' and len(navigations)==6 and len(downloads)==6
    snapshots[urls[affected]]['images']=[snapshots[urls[affected]]['images'][0],sources[affected]]
    status=browser_session.login(config,urls[affected])
    assert status['status']=='authenticated' and len(downloads)==6
    if historical:
        try:
            assert queue.claim() is None
            queue.recover_collection(original,'retry')
            completed=runner.once()
            assert completed['status']=='completed' and completed['id']==original and not completed['usage']
            receipt=queue.store.get(original,'reference_sets','complete')
            result=json.loads(Path(receipt['manifest']).read_bytes())
        finally:runner.close()
    else:result=TmallPlatform(config).collect_reference_set()
    assert result['canonical_ids'][:4]==[seed,first,second,affected] and len(result['canonical_ids'])==6
    assert navigations[7]==urls[affected] and set(navigations[8:])=={urls[ident] for ident in remaining}
    assert len(navigations)==10 and len(downloads)==12
    assert all((root/(ident+'.source.json')).read_bytes()==proof for ident,proof in manifests.items())
    complete=json.loads(path.read_text())
    assert complete['status']=='complete' and 'reason' not in complete


def test_historical_complete_receipt_with_only_price_notice_requires_recollection(tmp_path,monkeypatch):
    from visual_style_agent.tmall_browser import PLATFORM_NOTICE_IMAGE
    from visual_style_agent.tmall_discovery import TmallDiscovery
    platform,calls,_,_,_=frozen_collection(tmp_path,monkeypatch);result=platform.collect_reference_set()
    proof=Path(result['products'][1]['asset']).with_suffix('.source.json');value=json.loads(proof.read_text())
    value['gallery']=value['gallery'][:2]
    value['gallery'][1].update(role='detail',source_url='https://img.alicdn.com/imgextra/'+PLATFORM_NOTICE_IMAGE+'.png')
    proof.write_text(json.dumps(value))
    assert not TmallDiscovery(platform.options).valid_cached_product(result['products'][1])
    platform.collect_reference_set();assert calls.count('101')==2


@pytest.mark.parametrize('source_kind,reason',[
    ('placeholder','known_placeholder'),('empty','missing_source'),
    ('inline','inline_or_blob_source'),('external','unsupported_source')])
def test_unresolved_richtext_loading_images_cannot_produce_complete_gallery(tmp_path,monkeypatch,source_kind,reason):
    from test_playwright_collection import snapshot,install_browser,options
    from visual_style_agent.tmall_browser import PLATFORM_PLACEHOLDER_IMAGE,TmallBrowser
    source={'placeholder':'https://img.alicdn.com/'+PLATFORM_PLACEHOLDER_IMAGE+'.png','empty':'',
        'inline':'data:image/png;base64,fixture-nonpublic-data','external':'https://private.example/unverified.png'}[source_kind]
    missing={'role':'detail','url':source}
    if source_kind=='external':missing['alternate_urls']=['https://img.alicdn.com/not-a-confirmed-replacement.jpg']
    value=snapshot();value['images'] += [{'role':'detail','url':'https://img.alicdn.com/real-detail.jpg'},missing]
    install_browser(monkeypatch,tmp_path,value)
    platform=TmallPlatform(options(tmp_path)|{'asset_directory':str(tmp_path),'max_images':60,'media_limit_policy':'verified_cap'})
    def consume(info,evidence,download):
        assert info['missing_modules']==['lazy_detail_images'] and info['unresolved_detail_images']==1
        assert json.loads(evidence)['product']['unresolved_detail_evidence']==[{'snapshot_index':4,'reason':reason}]
        assert 'fixture-nonpublic-data' not in evidence.decode() and 'private.example' not in evidence.decode()
        assert info['images'][-1]['url']=='https://img.alicdn.com/real-detail.jpg'
        return platform._save_product('seed',info,evidence,lambda url:image_bytes({'main.webp':101,'second.webp':102,'real-detail.jpg':103}[Path(url).name]))
    product=TmallBrowser(options(tmp_path)).read(item(100)['source_url'],consume)
    proof=json.loads(Path(product['asset']).with_suffix('.source.json').read_bytes())
    assert proof['collection_status']=='partial' and len(proof['gallery'])==3
    assert proof['unresolved_detail_evidence']==[{'snapshot_index':4,'reason':reason}]


def test_link_login_deadline_never_schedules_automatic_revalidation(tmp_path):
    import time
    from visual_style_agent.links import Ingress,LinkWorker
    from visual_style_agent.scheduler import Scheduler
    queue=Scheduler(tmp_path/'queue');batch=Ingress(queue.store).submit({'items':['https://store.example/one'],'config':{'platform_options':{'account_id':'shared'}}})
    worker=LinkWorker(queue.store.root,lambda url:{'status':'needs_input','reason':'login','retry_at':time.time()+180,'identity':{}})
    try:
        result=worker.once();check=queue.store.db.execute('SELECT * FROM link_checks WHERE item_id=?',(result['item_id'],)).fetchone()
        assert check['status']=='needs_input' and queue.batch(batch)['items'][0]['status']=='needs_identity' and worker.once() is None
        assert queue.store.db.execute('SELECT COUNT(*) FROM resource_pauses').fetchone()[0]==1
    finally:worker.close();queue.close()


def test_timed_rest_keeps_unapplied_target_input_command_for_automatic_resume(tmp_path,monkeypatch):
    import time
    from visual_style_agent.adapters import MockPlatform
    from visual_style_agent.scheduler import Scheduler
    from visual_style_agent.worker import Worker
    from test_queue import submit
    queue=Scheduler(tmp_path/'queue');worker=Worker(queue.store.root)
    a=submit(queue,['mock://catalog/A/shoes/one'])['runs'][0]['id']
    try:
        assert worker.once()['reason']=='target_input'
        target=MockPlatform(tmp_path/'targets').collect('target')['asset'];queue.enqueue(a,'input',{'target':target})
        expected=queue.run(a)['command'];original=Worker.materialize
        def rest(self,agent,run):original(self,agent,run);raise NeedsInput('platform_budget','Fixture page rest',retry_at=time.time()+180)
        monkeypatch.setattr(Worker,'materialize',rest);waiting=worker.once()
        assert waiting['status']=='queued' and waiting['command']==expected
        monkeypatch.setattr(Worker,'materialize',original)
        with queue.store.transaction():queue.store.db.execute('UPDATE runs SET next_run_at=0 WHERE id=?',(a,))
        assert worker.once()['status']=='waiting_confirmation'
    finally:worker.close();queue.close()


def test_automatic_full_set_cannot_publish_partial_products(tmp_path,monkeypatch):
    rows={str(i):item(i) for i in range(100,106)}
    for row in rows.values():row.update(media_scope='full',missing_modules=['detail_images'])
    platform,_,_,_=install_discovery(tmp_path,monkeypatch,rows);platform.options['media_scope']='full'
    with pytest.raises(NeedsInput) as error:platform.collect_reference_set()
    assert error.value.reason=='needs_evidence' and not (Path(platform.options['asset_directory'])/'reference-set.json').exists()


def test_legacy_batch_rest_migration_preserves_cooldown_and_budget(tmp_path,monkeypatch):
    from visual_style_agent import browser_session
    from visual_style_agent.browser_session import ChromiumSession,account_store
    from test_playwright_collection import fake_driver,options
    from visual_style_agent.storage import write_json
    monkeypatch.setenv('VSA_TMALL_LIVE_ENABLED','1');calls=fake_driver(monkeypatch);config=options(tmp_path);clock=[1000.0]
    monkeypatch.setattr(browser_session.time,'time',lambda:clock[0])
    path=account_store(config)/'activity.json'
    write_json(path,{'navigation_pause_kind':'batch_rest','next_batch_rest_navigation':5,'last_navigation':960,
        'next_navigation_at':1800,'verification_cooldown_until':1100,'ten_minutes':{'start':960,'count':2}})
    with pytest.raises(NeedsInput) as error:
        with ChromiumSession(config):pytest.fail('Cooldown must defer before browser launch')
    assert error.value.reason=='platform_budget' and error.value.retry_at==1100
    migrated=json.loads(path.read_bytes())
    assert 'next_batch_rest_navigation' not in migrated and 'navigation_pause_kind' not in migrated
    assert migrated['ten_minutes']['count']==2 and not calls
    clock[0]=1100
    with ChromiumSession(config) as session:session.navigate('https://detail.tmall.com/item.htm?id=100')
    state=json.loads(path.read_bytes())
    assert state['next_navigation_at']==1160 and 'navigation_pause_kind' not in state


@pytest.mark.parametrize('limit,accepted',[(1,True),(120,True),(0,False),(121,False),(60.0,False)])
def test_image_limit_allows_long_detail_pages_up_to_one_hundred_twenty(tmp_path,limit,accepted):
    options={'source_mode':'browser','asset_directory':str(tmp_path),'max_images':limit}
    if accepted:
        assert TmallPlatform(options).options['max_images']==limit
    else:
        with pytest.raises(AgentError,match='between one and 120'):TmallPlatform(options)


def test_seventy_six_detected_images_complete_within_raised_limit(tmp_path,monkeypatch):
    platform,_,_,_,_=frozen_collection(tmp_path,monkeypatch)
    platform.options['max_images']=120
    info=copy.deepcopy(item('11'))
    info.update(media_scope='full',unrequested_modules=[],images=[{'url':f'https://img.alicdn.com/11{index:02d}.png',
        'role':'main' if index==0 else 'detail'} for index in range(76)])
    product=platform._save_product('11',info,json.dumps(info).encode(),lambda source:image_bytes(Path(source).stem))
    proof=json.loads((Path(platform.options['asset_directory'])/'11.source.json').read_bytes())
    assert proof['collection_status']=='complete' and proof['truncated_media']==0 and len(proof['gallery'])==76
    assert product['sha256']==proof['asset_sha256']


@pytest.mark.parametrize('scan_limited',[False,True])
def test_verified_cap_stops_at_sixty_unique_images_and_can_freeze_album(tmp_path,scan_limited):
    root=tmp_path/'assets'
    platform=TmallPlatform({'asset_directory':str(root),'max_images':60,'media_limit_policy':'verified_cap'})
    info=item(100);info.update(media_scope='full',images=[
        {'url':f'https://img.alicdn.com/{index}.png','role':'main' if index==1 else 'notice' if index==3 else 'detail'}
        for index in range(1,77)])
    if scan_limited:info['missing_modules']=['dom_image_limit']
    requested=[]
    def download(source):
        number=int(Path(source).stem);requested.append(number)
        return image_bytes(1 if number==2 else number)
    product=platform._save_product('seed',info,json.dumps(info).encode(),download)
    proof=json.loads((root/'100.source.json').read_bytes())
    assert requested==[index for index in range(1,63) if index!=3]
    assert proof['collection_status']=='complete' and proof['truncated_media']==0
    assert proof['image_cap']==len(proof['gallery'])==60 and proof['excluded_by_image_cap']==14
    assert proof['excluded_platform_notices']==1 and len(proof['duplicate_sources'])==1
    assert proof['missing_modules']==[] and proof['dom_image_limit_reached'] is scan_limited
    album=freeze_collection(product)
    assert len(album['assets'])==60 and len(album['occurrences'])==61
    assert album['occurrences'][1]['asset_id']==album['occurrences'][0]['asset_id']
    assert any('intentionally capped' in issue for issue in album['uncertain'])


def test_capped_image_workers_overlap_and_keep_source_order(tmp_path,monkeypatch):
    platform=TmallPlatform({'asset_directory':str(tmp_path),'max_images':3,'media_limit_policy':'verified_cap'})
    info=item(100);info.update(media_scope='full',images=[
        {'url':f'https://img.alicdn.com/{index}.png','role':'main' if index==1 else 'detail'}
        for index in range(1,5)])
    original_normalize=tmall.normalize_product_image
    pair=Barrier(2);collector=current_thread();requested=[]
    def normalize(original):
        assert current_thread() is not collector
        if original!=image_bytes(1):pair.wait(timeout=5)
        return original_normalize(original)
    def download(source):
        assert current_thread() is collector
        requested.append(source)
        return image_bytes(Path(source).stem)
    monkeypatch.setattr(tmall,'normalize_product_image',normalize)
    platform._save_product('seed',info,b'{}',download)
    proof=json.loads((tmp_path/'100.source.json').read_bytes())
    assert [row['source_url'] for row in proof['gallery']]==requested==[row['url'] for row in info['images'][:3]]


@pytest.mark.parametrize('failure',['missing_detail','bad_image','login'])
def test_verified_cap_does_not_hide_real_evidence_failure(tmp_path,failure):
    platform=TmallPlatform({'asset_directory':str(tmp_path),'max_images':3,'media_limit_policy':'verified_cap'})
    info=item(100);info.update(media_scope='full',images=[
        {'url':f'https://img.alicdn.com/{index}.png','role':'gallery' if failure=='missing_detail' else 'detail'}
        for index in range(1,6)])
    calls=[]
    def download(source):
        number=int(Path(source).stem);calls.append(number)
        if number==3 and failure=='login':raise NeedsInput('login','manual login needed')
        return b'bad image' if number==2 and failure=='bad_image' else image_bytes(number)
    if failure=='login':
        with pytest.raises(NeedsInput,match='manual login needed'):platform._save_product('seed',info,b'{}',download)
    else:platform._save_product('seed',info,b'{}',download)
    proof=json.loads((tmp_path/'100.source.json').read_bytes())
    if failure=='login':
        assert calls==[1,2,3] and proof['collection_status']=='paused' and len(proof['gallery'])==2
    else:
        assert proof['collection_status']=='partial' and len(proof['gallery'])==3
        assert bool(proof['missing_media'])==(failure=='bad_image')
        assert ('detail_images' in proof['missing_modules'])==(failure=='missing_detail')
