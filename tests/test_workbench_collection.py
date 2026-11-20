import copy
import json
import socket
from pathlib import Path
from types import SimpleNamespace

import pytest

from test_playwright_collection import fake_driver, snapshot
from test_tmall_discovery import image_bytes
from visual_style_agent import browser_session, tmall_browser, tmall_discovery
from visual_style_agent.domain import NeedsInput, QueuePolicy
from visual_style_agent.links import LinkWorker
from visual_style_agent.service import Service
from visual_style_agent.storage import single_task_lock, write_json
from visual_style_agent.worker import Worker


@pytest.mark.parametrize('restricted',[False,True])
def test_homepage_collection_reuses_the_verified_tab_and_archived_images(tmp_path,monkeypatch,restricted):
    monkeypatch.setenv('VSA_TMALL_LIVE_ENABLED','1')
    monkeypatch.setenv('VSA_TMALL_ACCOUNT','offline-workbench')
    monkeypatch.setenv('VSA_TMALL_PROFILE',str(tmp_path/'profile'))
    monkeypatch.setattr(socket,'getaddrinfo',lambda *args,**kwargs:pytest.fail('Offline fixture attempted DNS'))
    clock=[1000.0]
    monkeypatch.setattr(browser_session.time,'time',lambda:clock[0])
    monkeypatch.setattr(browser_session.time,'monotonic',lambda:clock[0])
    def advance(seconds):
        previous=clock[0]
        clock[0]+=seconds
        # Real workers renew from a wall-clock thread. Drive it with the accelerated fixture clock.
        if int(previous//30)!=int(clock[0]//30):
            run=worker.scheduler.store.db.execute("SELECT id,token FROM runs WHERE status='running' AND owner=?",(worker.owner,)).fetchone()
            if run:worker.scheduler.heartbeat(run['id'],worker.owner,run['token'])
    monkeypatch.setattr(browser_session.time,'sleep',advance)

    urls={i:f'https://detail.tmall.com/item.htm?id={i}' for i in range(100,109)}
    shop='https://shop61401266.taobao.com/category.htm?search=y&tracking=fixture'
    other_shop='https://shop61401277.taobao.com/'
    shop_name='雪中飞官方旗舰店'
    navigated=[];scrolled=[];downloads=[]
    def cdn(number):return f'https://img.alicdn.com/{number}.png'

    class Page:
        url='about:blank'
        def __init__(self):self.listeners=[];self.expanded=False
        def set_default_timeout(self,*args):pass
        def wait_for_function(self,*args,**kwargs):pass
        def get_by_title(self,*args,**kwargs):return SimpleNamespace(first=SimpleNamespace(locator=lambda _:None))
        def get_by_text(self,*args,**kwargs):return SimpleNamespace(count=lambda:1,last=self)
        def scroll_into_view_if_needed(self,**kwargs):
            self.expanded=True
            scrolled.append(self.url)
        def on(self,event,callback):self.listeners.append(callback)
        def remove_listener(self,event,callback):self.listeners.remove(callback)
        def is_closed(self):return False
        def close(self):pass
        def goto(self,url,**kwargs):
            self.url=url;self.expanded=False;navigated.append(url)
            if url==urls[100]:
                for callback in self.listeners:
                    callback(SimpleNamespace(url=cdn(1100),status=200,request=SimpleNamespace(resource_type='image'),
                        headers={'content-type':'image/png'},body=lambda:image_bytes(1100)))
            return SimpleNamespace(status=200)
        def evaluate(self,script):
            if script==tmall_discovery.LISTING_JS:
                return {'url':shop,'title':shop_name,'authenticated':True,'next':[],
                    'links':[{'url':url,'title':f'榜单第 {1 if ident==108 else ident-100} 名'}
                        for ident,url in urls.items() if ident!=100]}
            if script in (tmall_browser.SNAPSHOT_JS,tmall_browser.DATASET_SNAPSHOT_JS):
                ident=int(self.url.split('=')[-1])
                value=snapshot(str(ident))
                value.update(url=self.url,shop=shop_name,shop_url=other_shop if ident==108 else shop,
                    properties={'品牌':'雪中飞','品类':'羽绒服','货号':str(ident)},
                    current_category_id='702' if ident==101 else '701',
                    images=[{'url':cdn(1000+ident),'role':'main'}])
                if self.expanded:value['images'].append({'url':cdn(2000+ident),'role':'detail'})
                if script==tmall_browser.DATASET_SNAPSHOT_JS:
                    value['sku_base']={'props':[{'pid':'10','values':[{'vid':'20','image':cdn(3000)}]}],
                        'skus':[{'skuId':'10001','skcId':'1001','propPath':'10:20;11:30'},
                            {'skuId':'10002','propPath':'10:21;11:30'}]}
                return value
            if 'detail_restricted' in script:return {'url':self.url}
            if 'localStorage' in script:return {'origin':'https://detail.tmall.com','localStorage':[]}
            pytest.fail('Unexpected browser read')

    def follow_link(session,locator,url):
        session.before_navigation('click')
        session.expected_url=url
        session.page.goto(url)
        session.finish_navigation_batch()

    blocked=restricted
    original_download=tmall_browser.TmallBrowser.download
    def download(session,url):
        if url in session.media_cache:return original_download(session,url)
        downloads.append(url)
        if url==cdn(2104) and blocked:
            session.pause_account('platform_restricted','Fixture restriction on the original product')
        return image_bytes(Path(url).stem)

    driver=fake_driver(monkeypatch,page_factory=Page)
    monkeypatch.setattr(browser_session.ChromiumSession,'follow_link',follow_link)
    monkeypatch.setattr(tmall_browser.TmallBrowser,'download',staticmethod(download))
    root=tmp_path/'workbench'
    service=Service(root);worker=Worker(root,policy=QueuePolicy(lease_seconds=600));legacy=LinkWorker(root)
    try:
        status,_=service.write('/v1/workbench/collections',{'url':urls[100]},'offline-home')
        assert status==202 and legacy.once() is None
        with single_task_lock(root):
            assert worker.once() is None and not navigated
        result=worker.once()
        ident=result['id']
        assets=root/'jobs'/ident/'assets'
        if restricted:
            assert result['status']=='waiting_input' and result['reason']=='platform_restricted'
            assert navigated==[urls[100],shop,urls[101],urls[108],urls[102],urls[103],urls[104]]
            assert worker.once() is None and legacy.once() is None
            assert downloads.count(cdn(1104))==1
            risk_file=browser_session.account_store(result['config']['platform_options'])/'risk.json'
            risk=json.loads(risk_file.read_bytes())
            assert risk['verification_url']==urls[104] and risk['status']=='paused'
            blocked=False
            # Feed the offline equivalent of a successful, original-product verification.
            write_json(tmp_path/'profile'/'session-status.json',{'status':'authenticated','last_verified_at':clock[0]})
            write_json(risk_file,{'status':'active','access_verified':True,'verified_at':clock[0],'verification_url':urls[104]})
            result=worker.once()
            assert result['id']==ident
            assert navigated.count(urls[104])==2 and downloads.count(cdn(1104))==1
        assert result['status']=='completed' and not result['usage']
        assert navigated.count(urls[100])==1 and navigated.count(shop)==1
        assert all(navigated.count(urls[i])==1 for i in (101,102,103,105,106))
        assert all(urls[i] in navigated and urls[i] not in scrolled for i in (101,108)) and urls[107] not in navigated
        assert sum(name=='launch' for name,_ in driver)==1+int(restricted)
        metrics=json.loads((assets/'collection-metrics.json').read_bytes())
        activity_path=browser_session.account_store(result['config']['platform_options'])/'activity.json'
        activity=json.loads(activity_path.read_bytes())
        assert metrics['reused_browser_session'] and metrics['browser_launches']==int(restricted)
        assert metrics['pacing']['batch_rest_seconds']==result['config']['platform_options']['pacing']['batch_rest_seconds']==180
        assert len(activity['navigation_times'])==len(navigated)==len(metrics['navigations'])+1
        assert cdn(1100) not in downloads and downloads.count(cdn(3000))==1
        receipt=json.loads((assets/'reference-set.json').read_bytes())
        assert receipt['canonical_ids']==['100','102','103','104','105','106']
        assert receipt['model_calls']==receipt['image_generation_calls']==0
        assert len(receipt['product_archives'])==6
        variants=json.loads((assets/'100.source.json').read_bytes())['variants']
        first,second=variants['skus']
        assert first['images'][0]['source_url']==cdn(3000) and first['skc_id']=='1001'
        assert second['missing_image'] and second['skc_id'] is None
        assert variants['skcs'][0]['images']==first['images']
        assert service.store.db.execute('SELECT COUNT(*) FROM resource_pauses').fetchone()[0]==0
    finally:
        legacy.close();worker.close();service.close()


def test_variant_bindings_use_matched_response_and_respect_unproven_skc_and_media():
    from visual_style_agent.tmall_variants import archive

    value=snapshot()
    value['current_category_id']='700'
    sources=[]
    payload={'data':{'item':{'itemId':'100','categoryId':'700'},'skuBase':{'skus':[
        {'skuId':'123','image':'https://img.alicdn.com/blue.png'},
        {'skuId':'124','image':'https://external.invalid/figure.png'},
    ]}}}
    assert tmall_browser.response_product(json.dumps(payload).encode(),'101',variant_sources=sources) is None and not sources
    found=tmall_browser.response_product(json.dumps(payload).encode(),'100',variant_sources=sources)
    info=tmall_browser.parse_snapshot('https://detail.tmall.com/item.htm?id=100',copy.deepcopy(value),[found],
        verify_category_id=True,variant_catalogue_sources=sources)
    variants=archive(info['variants'],gallery=[],duplicates=[])
    assert variants['source_observed'] and variants['selected_sku_id']=='123' and variants['skcs']==[]
    assert variants['skus'][0]['unarchived_image_urls']==['https://img.alicdn.com/blue.png']
    assert variants['skus'][1]['missing_image']


def test_archived_main_image_can_also_have_an_observed_detail_role():
    source='https://img.alicdn.com/existing.png'
    gallery=[{'source_url':source,'role':'main','sha256':'a'}]
    assert tmall_browser.has_archived_detail(gallery,[{'source_url':source,'role':'detail'}],[])
    assert not tmall_browser.has_archived_detail(gallery,[{'source_url':source,'role':'gallery'}],[])


def test_homepage_seed_preflight_keeps_collection_navigation_budget(tmp_path):
    options={'account_id':'quota','profile_directory':str(tmp_path/'profile'),'session_directory':str(tmp_path/'sessions'),
        'collection_dataset_version':1,'pacing':{'navigation_per_ten_minutes':1}}
    session=browser_session.ChromiumSession(options)
    session.charge('navigate')
    with pytest.raises(NeedsInput) as stopped:session.charge('navigate')
    assert stopped.value.reason=='platform_budget' and stopped.value.retry_at is not None
    session.record_navigation_duration(9)
    assert session.slow_navigation_count==1
