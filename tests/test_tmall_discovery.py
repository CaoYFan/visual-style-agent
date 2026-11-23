import copy
import hashlib
import json
import socket
import time
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

from visual_style_agent import tmall_browser,tmall_discovery
from visual_style_agent.browser_session import ChromiumSession,session_status
from visual_style_agent.domain import AgentError,NeedsInput,ProductUnavailable
from visual_style_agent.storage import write_json
from visual_style_agent.tmall import TmallPlatform
from visual_style_agent.tmall_discovery import TmallDiscovery,candidate_link,merge_candidates,public_shop_url,shop_origin
from test_playwright_collection import fake_driver,options


def image_bytes(ident):
    value=int(ident);buffer=BytesIO();Image.new('RGB',(100,120),(value%255,value*3%255,value*7%255)).save(buffer,format='PNG');return buffer.getvalue()


def item(ident):
    return {'id':str(ident),'brand':'SNOW FLYING/雪中飞','category':'羽绒服','title':'Fixture 羽绒服 '+str(ident),
        'properties':{'货号':'ARTICLE-'+str(ident),'填充物':'鹅绒'},'category_source':'product_title_and_filling',
        'shop':'雪中飞官方旗舰店','shop_url':'https://shop61401266.taobao.com/category.htm',
        'source_url':'https://detail.tmall.com/item.htm?id='+str(ident),'image_url':'https://img.alicdn.com/'+str(ident)+'.png',
        'images':[{'url':'https://img.alicdn.com/'+str(ident)+'.png','role':'main'}],
        'media_scope':'main','missing_modules':[],'unrequested_modules':['gallery_images','detail_images']}


def install_discovery(tmp_path,monkeypatch,rows=None):
    rows=rows or {str(i):item(i) for i in range(100,106)}
    calls=[];catalog_calls=[];faults={}
    config={'account_id':'fixture','seed_url':item(100)['source_url'],'asset_directory':str(tmp_path/'assets'),
        'media_scope':'main','max_images':1,'discovery_count':5}
    def catalog(self,seed,*,session=None):
        catalog_calls.append(seed['source_url'])
        if session:session.events.append('catalog')
        return {'shop':item(100)['shop'],'shop_url':item(100)['shop_url'],
            'shop_aliases':['https://shop61401266.taobao.com','https://xuezhongfei.tmall.com'],
            'pages':[{'url':'https://xuezhongfei.tmall.com/category.htm','title':'雪中飞官方旗舰店'}],
            'candidates':[{'id':i,'source_url':r['source_url'],'title':r['title']} for i,r in rows.items() if i!='100']}
    class Browser:
        def __init__(self,options):pass
        def read(self,url,consume=None,*,session=None):
            ident=candidate_link(url)['product_id'];calls.append(ident)
            if session:session.events.append(ident)
            if ident in faults:raise faults[ident]
            info=copy.deepcopy(rows[ident]);evidence=json.dumps(info).encode()
            if consume:return consume(info,evidence,lambda source:image_bytes(info.get('image_ident',ident)))
            return info,evidence
    monkeypatch.setattr(tmall_discovery.TmallDiscovery,'catalog',catalog)
    monkeypatch.setattr(tmall_discovery,'TmallBrowser',Browser);monkeypatch.setattr(tmall_browser,'TmallBrowser',Browser)
    monkeypatch.setattr(socket,'getaddrinfo',lambda *a,**k:pytest.fail('Discovery fixtures must not use DNS'))
    return TmallPlatform(config),calls,catalog_calls,faults


def test_shared_reference_collection_uses_one_session_and_replays_without_launch(tmp_path,monkeypatch):
    from visual_style_agent import browser_session

    platform,calls,catalog_calls,_=install_discovery(tmp_path,monkeypatch)
    from visual_style_agent.domain import BrowserPacing

    platform.options['shared_collection_session']=True
    sessions=[]
    class Session:
        def __init__(self,options):
            self.events=[];self.closed=False;self.pacing=BrowserPacing();sessions.append(self)
        def __enter__(self):
            self.metrics.data['browser_launches']+=1
            return self
        def __exit__(self,*args):
            self.closed=True
    monkeypatch.setattr(browser_session,'ChromiumSession',Session)
    result=platform.collect_reference_set()
    assert len(result['products'])==6 and len(sessions)==1 and sessions[0].closed
    assert sessions[0].events==['100','catalog','101','102','103','104','105']
    metrics_path=Path(platform.options['asset_directory'])/'collection-metrics.json'
    metrics=json.loads(metrics_path.read_bytes())
    assert metrics['status']=='completed' and metrics['browser_launches']==metrics['attempts']==1
    assert metrics['pacing']==BrowserPacing().model_dump()
    assert platform.collect_reference_set()==result and len(sessions)==1
    assert json.loads(metrics_path.read_bytes())==metrics


def test_collection_wait_and_media_limits_do_not_restart_or_charge_navigation(tmp_path,monkeypatch):
    from visual_style_agent import browser_session
    from visual_style_agent.collection_metrics import CollectionMetrics

    clock=[1000.0];waits=[];guards=[]
    monkeypatch.setattr(browser_session.time,'time',lambda:clock[0])
    def sleep(seconds):
        waits.append(seconds);clock[0]+=seconds
    monkeypatch.setattr(browser_session.time,'sleep',sleep)
    session=ChromiumSession(options(tmp_path)|{'collection_guard':lambda:guards.append(clock[0])})
    session.check_risk=lambda:None
    write_json(session.account_directory/'activity.json',{'next_navigation_at':1900})
    with CollectionMetrics(tmp_path/'assets').attempt() as metrics:
        session.metrics=metrics
        session.before_navigation('seed')
        assert sum(waits)==900 and len(guards)>=900
        for _ in range(2):
            session.before_media_request()
            with metrics.media_request():pass
        activity=json.loads((session.account_directory/'activity.json').read_bytes())
        assert activity['navigation_times']==[1900] and not activity['other_operation_times']
        for _ in range(3):session.record_navigation_duration(9)
        assert json.loads((session.account_directory/'activity.json').read_bytes())['slow_until']>clock[0]
    assert metrics.data['cdn']['requests']==2 and metrics.data['cdn']['max_concurrency']==1


def test_six_distinct_products_collected_once_and_restart_reuses_discovery(tmp_path,monkeypatch):
    platform,calls,catalog_calls,_=install_discovery(tmp_path,monkeypatch)
    first=platform.collect_reference_set()
    assert first['status']=='collected' and len(set(first['canonical_ids']))==6 and first['distinct_primary_hashes']==6
    second=TmallPlatform(platform.options).collect_reference_set()
    assert second['canonical_ids']==first['canonical_ids'] and calls==['100','101','102','103','104','105']
    assert len(catalog_calls)==1 and first['model_calls']==first['image_generation_calls']==0
    records=json.loads(Path(first['discovery_manifest']).read_text())
    assert records['status']=='complete' and len(records['verified'])==5 and 'cookies' not in json.dumps(records)


def test_catalog_cooldown_resume_does_not_navigate_to_seed_again(tmp_path,monkeypatch):
    platform,calls,_,_=install_discovery(tmp_path,monkeypatch)
    original=TmallDiscovery.catalog;attempts=[]
    def catalog(self,seed):
        attempts.append(1)
        if len(attempts)==1:raise NeedsInput('platform_budget','Fixture quiet period',retry_at=100)
        return original(self,seed)
    monkeypatch.setattr(TmallDiscovery,'catalog',catalog)
    with pytest.raises(NeedsInput,match='quiet period'):platform.collect_reference_set()
    assert calls==['100']
    result=TmallPlatform(platform.options).collect_reference_set()
    assert len(result['products'])==6 and calls==['100','101','102','103','104','105']


@pytest.mark.parametrize('fault',['capture','identity'])
def test_seed_checkpoint_cannot_hide_changed_capture_or_identity(tmp_path,monkeypatch,fault):
    platform,calls,_,_=install_discovery(tmp_path,monkeypatch)
    result=platform.collect_reference_set()
    if fault=='capture':Path(result['products'][0]['asset']).with_suffix('.capture.json').write_text('{}')
    else:
        path=platform.directory/'.reference-set-seed.json';state=json.loads(path.read_text());state['product']['category']='altered';write_json(path,state)
    with pytest.raises(NeedsInput,match='capture changed|identity differs'):TmallPlatform(platform.options).collect_reference_set()
    assert calls==['100','101','102','103','104','105']


def test_sku_tracking_links_merge_by_canonical_product_and_limit_candidates():
    found={};seed=item(100)['source_url']
    merge_candidates(found,[{'url':seed,'title':'Seed'},{'url':'https://detail.tmall.com/item.htm?id=101&skuId=1&token=secret','title':''},
        {'url':'https://item.taobao.com/item.htm?id=101&skuId=2','title':'Full title'},
        {'url':'https://detail.tmall.com/item.htm?id=102','title':'Two'},
        {'url':'https://detail.tmall.com/item.htm?id=103','title':'Exceeds limit'}],seed,2)
    assert list(found)==['101','102'] and found['101']['title']=='Full title'
    assert 'secret' not in json.dumps(found) and 'skuId' not in json.dumps(found)


def test_catalog_titles_and_sales_come_from_card_text_not_image_placeholder():
    found={};seed=item(100)['source_url']
    merge_candidates(found,[
        {'url':'https://detail.tmall.com/item.htm?id=101','title':'商品图片','text':'','card_text':'商品图片\n¥599\n三条纹连帽运动外套\n已售 1.2万','sales_text':'已售 1.2万'},
        {'url':'https://detail.tmall.com/item.htm?id=102','title':'商品图片','text':'','card_text':'','sales_text':''},
        {'url':'https://detail.tmall.com/item.htm?id=102','title':'','text':'休闲长裤','card_text':'休闲长裤\n月销 30\n已售 99','sales_text':''}],seed,20)
    assert found['101']['title']=='三条纹连帽运动外套' and found['101']['sales']=={'count':12000,'basis':'已售 1.2万'}
    # 同一商品的图片链接先出现时，后续标题链接补齐标题；卡片内多个销量口径不猜测。
    assert found['102']['title']=='休闲长裤' and 'sales' not in found['102']


@pytest.mark.parametrize('value',['https://detail.tmall.com/item.htm?id=101&id=102','https://evil.example/item.htm?id=101',
    'https://user:secret@detail.tmall.com/item.htm?id=101','https://detail.tmall.com:8443/item.htm?id=101','javascript:alert(1)'])
def test_untrusted_or_ambiguous_catalog_links_never_become_candidates(value):assert candidate_link(value) is None


def test_store_urls_are_bounded_and_tracking_is_not_persisted():
    assert shop_origin('https://shop61401266.taobao.com/category.htm?topIds=100')=='https://shop61401266.taobao.com'
    assert public_shop_url('https://xuezhongfei.tmall.com/search.htm?search=y&pageNo=2&token=secret&spm=tracking')=='https://xuezhongfei.tmall.com/search.htm?search=y&pageNo=2'
    for value in ['https://login.tmall.com/','https://xuezhongfei.tmall.com/member/logout','https://xuezhongfei.tmall.com.evil.example/category.htm']:
        with pytest.raises(AgentError):shop_origin(value)


def test_wrong_store_brand_category_article_and_image_duplicates_are_excluded(tmp_path,monkeypatch):
    rows={str(i):item(i) for i in range(100,111)}
    rows['101']['shop_url']='https://shop999.taobao.com/category.htm'
    rows['102']['brand']='Other';rows['103']['category']='shoes';rows['104']['properties']['货号']='ARTICLE-100';rows['105']['image_ident']='100'
    platform,_,_,_=install_discovery(tmp_path,monkeypatch,rows)
    result=platform.collect_reference_set()
    assert result['canonical_ids']==['100','106','107','108','109','110']
    state=json.loads(Path(result['discovery_manifest']).read_text())
    assert {r['id'] for r in state['rejected']}=={'101','102','103','104','105'}


def test_incomplete_candidates_record_which_evidence_was_missing(tmp_path,monkeypatch):
    rows={str(i):item(i) for i in range(100,109)}
    platform,_,_,faults=install_discovery(tmp_path,monkeypatch,rows)
    faults['101']=tmall_browser.ProductEvidenceMissing(('category',))
    unviewable=NeedsInput('page_unviewable','The product lacks verified evidence: shop_url')
    unviewable.fields=('shop_url',)
    faults['102']=unviewable
    faults['103']=NeedsInput('needs_evidence','Product brand sources disagree')
    result=platform.collect_reference_set()
    assert result['canonical_ids']==['100','104','105','106','107','108']
    state=json.loads(Path(result['discovery_manifest']).read_text())
    assert [(r['id'],r['reason'],r['missing']) for r in state['rejected']]==[
        ('101','identity_incomplete',['category']),('102','identity_incomplete',['shop_url']),
        ('103','identity_incomplete',[])]
    assert state['rejected'][2]['detail']=='Product brand sources disagree'


def test_missing_article_numbers_fall_back_to_shop_and_title_for_dedup(tmp_path,monkeypatch):
    rows={str(i):item(i) for i in range(100,109)}
    for ident in ('101','102','103'):del rows[ident]['properties']['货号']
    rows['102']['title']=rows['101']['title']
    rows['102']['shop_url']='https://xuezhongfei.tmall.com/category.htm'
    platform,_,_,_=install_discovery(tmp_path,monkeypatch,rows)
    result=platform.collect_reference_set()
    assert result['canonical_ids']==['100','101','103','104','105','106']
    state=json.loads(Path(result['discovery_manifest']).read_text())
    assert [(r['id'],r['reason']) for r in state['rejected']]==[('102','Candidate repeats a collected article number or shop listing')]
    accepted={r['id']:r for r in state['verified']}
    assert accepted['101']['article_number']=='' and accepted['101']['article_number_source']=='not_provided_by_page'
    assert accepted['101']['identity_key']=='listing:雪中飞官方旗舰店|https://shop61401266.taobao.com|fixture 羽绒服 101'
    assert accepted['104']['identity_key']=='article-104' and 'article_number_source' not in accepted['104']


def test_budget_pause_keeps_candidates_and_verified_products_then_resumes(tmp_path,monkeypatch):
    platform,calls,catalog_calls,faults=install_discovery(tmp_path,monkeypatch)
    faults['103']=NeedsInput('platform_budget','Fixture cooldown')
    with pytest.raises(NeedsInput) as error:platform.collect_reference_set()
    assert error.value.reason=='platform_budget'
    state=json.loads(tmall_discovery.discovery_path(platform.options).read_text())
    assert state['status']=='paused' and len(state['verified'])==2
    del faults['103'];result=TmallPlatform(platform.options).collect_reference_set()
    assert len(result['products'])==6 and calls.count('101')==calls.count('102')==1 and len(catalog_calls)==1


def test_insufficient_store_results_never_claim_six_products(tmp_path,monkeypatch):
    platform,_,_,_=install_discovery(tmp_path,monkeypatch,{str(i):item(i) for i in range(100,104)})
    with pytest.raises(NeedsInput) as error:platform.collect_reference_set()
    assert error.value.reason=='needs_evidence'
    state=json.loads(tmall_discovery.discovery_path(platform.options).read_text())
    assert state['status']=='insufficient' and len(state['verified'])==3
    assert not (Path(platform.options['asset_directory'])/'reference-set.json').exists()


def test_corrupt_cached_asset_is_recollected_and_unknown_id_does_not_navigate(tmp_path,monkeypatch):
    platform,calls,_,_=install_discovery(tmp_path,monkeypatch);result=platform.collect_reference_set()
    Path(result['products'][1]['asset']).write_bytes(b'corrupt')
    TmallPlatform(platform.options).collect_reference_set();assert calls.count('101')==2
    count=len(calls)
    with pytest.raises(ProductUnavailable):TmallPlatform(platform.options).collect('999')
    assert len(calls)==count


def test_production_discover_uses_persisted_verified_urls_after_adapter_restart(tmp_path,monkeypatch):
    platform,calls,catalog_calls,_=install_discovery(tmp_path,monkeypatch);seed=platform.collect('seed')
    found=platform.discover(seed);again=TmallPlatform(platform.options).discover(seed)
    assert len(found)==5 and again==found and len(catalog_calls)==1
    product=TmallPlatform(platform.options).collect(found[0]['id'])
    assert product['id']==found[0]['id'] and candidate_link(product['source_url'])['product_id']==found[0]['id']


def test_production_discover_replaces_duplicate_primary_image_and_reuses_verified_assets(tmp_path,monkeypatch):
    rows={str(i):item(i) for i in range(100,107)};rows['101']['image_ident']='100'
    platform,calls,catalog_calls,_=install_discovery(tmp_path,monkeypatch,rows);seed=platform.collect('seed')
    found=platform.discover(seed)
    assert [row['id'] for row in found]==['102','103','104','105','106']
    visits=len(calls)
    assert TmallPlatform(platform.options).discover(seed)==found and len(calls)==visits and len(catalog_calls)==1
    state=json.loads(tmall_discovery.discovery_path(platform.options).read_text())
    assert state['rejected'][0]['id']=='101'
    assert len({seed['sha256']}|{row['product']['sha256'] for row in state['verified']})==6


def test_account_pause_is_shared_across_profiles_and_precedes_browser_launch(tmp_path,monkeypatch):
    monkeypatch.setenv('VSA_TMALL_LIVE_ENABLED','1');calls=fake_driver(monkeypatch);config=options(tmp_path)
    with ChromiumSession(config) as session:
        with pytest.raises(NeedsInput):session.require_login('Fixture challenge')
    prior=sum(k=='launch' for k,_ in calls)
    with pytest.raises(NeedsInput):
        with ChromiumSession(config|{'profile_directory':str(tmp_path/'other-profile')}):pass
    assert sum(k=='launch' for k,_ in calls)==prior
    assert session_status(config|{'profile_directory':str(tmp_path/'other-profile')})['status']=='login_required'


def test_fixed_quiet_period_survives_session_restart(tmp_path,monkeypatch):
    monkeypatch.setenv('VSA_TMALL_LIVE_ENABLED','1');fake_driver(monkeypatch);config=options(tmp_path)
    clock=[1000.0];waits=[]
    monkeypatch.setattr('visual_style_agent.browser_session.time.time',lambda:clock[0])
    def sleep(seconds):waits.append(seconds);clock[0]+=seconds
    monkeypatch.setattr('visual_style_agent.browser_session.time.sleep',sleep)
    with ChromiumSession(config) as session:
        session.navigate(item(100)['source_url'])
    clock[0]+=50
    with ChromiumSession(config) as session:session.navigate(item(101)['source_url'])
    assert waits==[10] and clock[0]==1060


def test_click_is_eligible_only_for_the_observed_target_and_checked_point(tmp_path,monkeypatch):
    monkeypatch.setenv('VSA_TMALL_LIVE_ENABLED','1');fake_driver(monkeypatch);record=[]
    with ChromiumSession(options(tmp_path)) as session:
        target='https://shop61401266.taobao.com/category.htm'
        session.page.wait_for_load_state=lambda *a,**k:None
        class Link:
            def get_attribute(self,key):return target if key=='href' else '_self'
            def scroll_into_view_if_needed(self,**kw):pass
            def evaluate(self,*args,**kw):return {'x':50,'y':20,'x_ratio':.5,'y_ratio':.5}
            def click(self,**kw):record.append(kw)
        session.follow_link(Link(),target)
        with pytest.raises(AgentError):session.follow_link(Link(),'https://shop999.taobao.com/category.htm')
    assert len(record)==1 and record[0]['position']=={'x':50,'y':20} and 'delay' not in record[0]


@pytest.mark.parametrize('status,body',[(401,b''),(403,b''),(429,b''),(200,b'{"ret":["FAIL_SYS_SESSION_EXPIRED"]}'),
    (200,b'{"ret":["USER_VALIDATE"]}'),(200,b'{"ret":["RGV587"]}')])
def test_cdn_errors_do_not_pause_account_but_platform_429_and_expiry_do(tmp_path,monkeypatch,status,body):
    monkeypatch.setenv('VSA_TMALL_LIVE_ENABLED','1');fake_driver(monkeypatch)
    with ChromiumSession(options(tmp_path)) as session:
        def response(url,status,kind='xhr',body=b''):
            return SimpleNamespace(url=url,status=status,request=SimpleNamespace(frame=SimpleNamespace(page=session.page),resource_type=kind),body=lambda:body)
        session.observe_response(response('https://img.alicdn.com/a.png',403,'image'))
        assert not session.response_risk
        other=SimpleNamespace(opener=lambda:None)
        session.observe_response(SimpleNamespace(url='https://h5api.m.taobao.com/h5/mtop.shop.search',status=429,request=SimpleNamespace(frame=SimpleNamespace(page=other),resource_type='xhr')))
        assert not session.response_risk
        session.observe_response(response('https://h5api.m.taobao.com/h5/mtop.shop.search',status,body=body))
        with pytest.raises(NeedsInput) as error:session.check_risk()
        expected='login' if status==401 or b'SESSION_EXPIRED' in body else 'platform_restricted'
        assert error.value.reason==expected


def exercise_queue_isolation(products,root):
    """Queue uses verified collection receipts; only the other-brand mock workflow executes."""
    from visual_style_agent.links import Ingress,LinkWorker,probe_url
    from visual_style_agent.scheduler import Scheduler
    from visual_style_agent.worker import Worker
    from visual_style_agent.storage import file_hash
    root=Path(root);root.mkdir(parents=True,exist_ok=True)
    receipts={candidate_link(p['source_url'])['product_id']:p for p in products}
    def validate(url):
        if url.startswith('mock:'):return probe_url(url)
        link=candidate_link(url);p=receipts.get(link['product_id']) if link else None
        if not p or file_hash(Path(p['asset']))!=p['sha256']:return {'status':'invalid','reason':'invalid_collection_receipt','identity':{}}
        return {'status':'valid','reason':'verified_real_collection_receipt','final_url':link['canonical_url'],
            'identity':{'brand':{'namespace':'tmall','name':p['brand']},'category':p['category'],'product_id':link['product_id']}}
    disabled=root/'disabled-provider.mjs';disabled.write_text("export function createStream(){throw Error('Model execution disabled in collection-only verification')}\n")
    config={'execution':'custom','platform_adapter':'visual_style_agent.tmall:TmallPlatform','platform_options':{'account_id':'collection-account'},
        'provider_module':str(disabled.resolve()),'model_id':'disabled-collection-only','image_adapter':'builtins:dict','allow_remote_assets':False}
    queue=Scheduler(root/'data');worker=Worker(queue.store.root);patch=pytest.MonkeyPatch()
    try:
        batch=Ingress(queue.store).submit({'items':[p['source_url'] for p in products]+[products[0]['source_url']+'&skuId=123'],'config':config})
        link=LinkWorker(queue.store.root,validate)
        try:link.drain()
        finally:link.close()
        state=queue.batch(batch);assert len(state['runs'])==1
        assert sum(i['status']=='duplicate' for i in state['items'])==1
        a=state['runs'][0]['id']
        c_batch=Ingress(queue.store).submit({'items':['mock://catalog/C/shoes/one'],'config':{'platform_options':{'account_id':'collection-account'}}})
        b_batch=Ingress(queue.store).submit({'items':['mock://catalog/B/shoes/one'],'mode':'concept_design','brief':'Queue isolation fixture'})
        link=LinkWorker(queue.store.root,validate)
        try:link.drain()
        finally:link.close()
        c=queue.batch(c_batch)['runs'][0]['id'];b=queue.batch(b_batch)['runs'][0]['id']
        original=Worker.materialize
        def pause(self,agent,run):
            result=original(self,agent,run)
            if run['id']==a:raise NeedsInput('login','Injected account-safety pause; no real platform challenge was triggered')
            return result
        patch.setattr(Worker,'materialize',pause)
        first=worker.once();assert first['id']==a and first['reason']=='login' and first['usage']=={}
        assert queue.store.db.execute('SELECT COUNT(*) FROM leases').fetchone()[0]==0
        second=worker.once();assert second['id']==b and second['status']=='waiting_confirmation'
        assert worker.once() is None and queue.run(c)['status']=='queued'
        return {'validation_source':'verified_collection_receipts','canonical_product_count':len(receipts),'duplicate_item_count':1,'one_brand_run_count':len(state['runs']),
            'injected_account_pause':True,'real_platform_challenge_triggered_by_test':False,
            'paused_brand':{'run_id':a,'status':first['status'],'reason':first['reason'],'usage':first['usage']},
            'same_account_other_brand':{'run_id':c,'status':queue.run(c)['status']},
            'different_account_other_brand':{'run_id':b,'status':second['status'],'mock_only':True},'active_leases':queue.store.db.execute('SELECT COUNT(*) FROM leases').fetchone()[0],
            'external_vision_calls':0,'external_image_generation_calls':0,'automatic_approval':False}
    finally:patch.undo();worker.close();queue.close()


def test_six_product_receipts_deduplicate_and_safety_pause_only_blocks_same_account(tmp_path,monkeypatch):
    platform,_,_,_=install_discovery(tmp_path/'collection',monkeypatch)
    result=platform.collect_reference_set();report=exercise_queue_isolation(result['products'],tmp_path/'queue')
    assert report['one_brand_run_count']==1 and report['duplicate_item_count']==1 and report['active_leases']==0
    assert report['different_account_other_brand']['status']=='waiting_confirmation'


@pytest.mark.parametrize('values',[{'discovery_count':0},{'discovery_count':21},{'discovery_pages':4},{'discovery_pages':True},{'candidate_limit':'20'}])
def test_invalid_discovery_limits_fail_before_any_page_visit(tmp_path,values):
    config={'seed_url':item(100)['source_url'],'asset_directory':str(tmp_path/'assets'),'account_id':'fixture'}|values
    with pytest.raises(AgentError):TmallDiscovery(config)


def test_discovery_dataset_lock_rejects_parallel_rewrite_without_new_visits(tmp_path,monkeypatch):
    from visual_style_agent.storage import single_task_lock
    platform,calls,catalog_calls,_=install_discovery(tmp_path,monkeypatch);seed=platform.collect('seed');discovery=TmallDiscovery(platform.options)
    before=len(calls)
    with single_task_lock(discovery.path.parent):
        with pytest.raises(NeedsInput) as error:discovery.find(seed)
        assert error.value.reason=='resource_busy'
    assert len(calls)==before and not catalog_calls


def test_profile_account_binding_cannot_be_changed_to_reset_account_guards(tmp_path,monkeypatch):
    monkeypatch.setenv('VSA_TMALL_LIVE_ENABLED','1');calls=fake_driver(monkeypatch);config=options(tmp_path)
    with ChromiumSession(config):pass
    launches=sum(name=='launch' for name,_ in calls)
    with pytest.raises(NeedsInput) as error:
        with ChromiumSession(config|{'account_id':'another-reference'}):pass
    assert error.value.reason=='platform_configuration' and sum(name=='launch' for name,_ in calls)==launches


def test_old_cookie_snapshot_does_not_overwrite_newer_browser_cookie(tmp_path,monkeypatch):
    monkeypatch.setenv('VSA_TMALL_LIVE_ENABLED','1');config=options(tmp_path);directory=Path(config['profile_directory'])
    old={'name':'session','domain':'.taobao.com','path':'/','value':'old-private','expires':time.time()+1000,'secure':True,'httpOnly':True,'sameSite':'Lax'}
    write_json(directory/'session-state.json',{'cookies':[old],'origins':[]})
    fresh=old|{'value':'new-private','expires':time.time()+5000};calls=fake_driver(monkeypatch,[fresh])
    with ChromiumSession(config) as session:session.save(True)
    assert not any(name=='restore_cookies' for name,_ in calls)
    assert json.loads((directory/'session-state.json').read_text())['cookies']==[fresh]
    assert 'new-private' not in json.dumps(session_status(config))


@pytest.mark.parametrize('page_limit,next_origin,expected_pages,cached,interrupt',[
    (3,'xuezhongfei.tmall.com',2,False,None),(1,'xuezhongfei.tmall.com',1,False,None),(3,'other.tmall.com',1,False,None),
    (3,'xuezhongfei.tmall.com',2,True,None),(1,'xuezhongfei.tmall.com',1,True,None),(3,'other.tmall.com',1,True,None),
    (3,'xuezhongfei.tmall.com',2,False,'entry'),(3,'xuezhongfei.tmall.com',2,False,'next'),(3,'xuezhongfei.tmall.com',2,True,'next')])
def test_real_catalog_loop_obeys_observed_next_link_and_page_store_boundaries(tmp_path,monkeypatch,page_limit,next_origin,expected_pages,cached,interrupt):
    from test_playwright_collection import snapshot
    original=TmallDiscovery.catalog
    platform,_,_,_=install_discovery(tmp_path,monkeypatch);seed=platform.collect('seed');calls=[];interrupted=[]
    if cached:
        from visual_style_agent.storage import canonical
        info=item(100)
        seed=platform._save_product('seed',info,canonical({'product':info,'authenticated':True}).encode(),lambda source:image_bytes(100))
    value=snapshot();value.update(shop=item(100)['shop'],shop_url=item(100)['shop_url'])
    listings=[{'url':'https://xuezhongfei.tmall.com/category.htm','title':'默认分类-雪中飞官方旗舰店',
        'authenticated':True,
        'links':[{'url':item(i)['source_url'],'title':item(i)['title']} for i in [101,102]],
        'next':[{'url':f'https://{next_origin}/category.htm?pageNo=2','raw_href':f'https://{next_origin}/category.htm?pageNo=2','text':'下一页'}]},
        {'url':'https://xuezhongfei.tmall.com/category.htm?pageNo=2','title':'默认分类-雪中飞官方旗舰店',
        'authenticated':True,
        'links':[{'url':item(i)['source_url'],'title':item(i)['title']} for i in [103,104,105,106]],'next':[]}]
    class Link:
        @property
        def first(self):return self
        def locator(self,*a):return self
    class Page:
        url=item(100)['source_url'];index=0
        def wait_for_function(self,*a,**k):pass
        def evaluate(self,script):return copy.deepcopy(value if script==tmall_browser.SNAPSHOT_JS else listings[self.index])
        def get_by_title(self,*a,**k):return Link()
        def locator(self,*a,**k):return Link()
    class Session:
        def __init__(self,config):self.page=Page()
        def __enter__(self):return self
        def __exit__(self,*a):pass
        def navigate(self,url):
            calls.append(url)
            if url!=seed['source_url']:
                self.page.index=1 if 'pageNo=2' in url else 0
                self.page.url=listings[self.page.index]['url']
        def check_risk(self):pass
        def charge(self,*a):pass
        def save(self,*a):pass
        def follow_link(self,link,url):
            if interrupt and not interrupted and (('pageNo=2' in url) is (interrupt=='next')):
                interrupted.append(url);raise NeedsInput('platform_budget','Fixture quiet period',retry_at=time.time()+120)
            calls.append(url)
            self.page.index=1 if 'pageNo=2' in url else 0
            self.page.url=listings[self.page.index]['url']
    monkeypatch.setattr(tmall_discovery,'ChromiumSession',Session)
    config=platform.options|{'discovery_pages':page_limit}
    discovery=TmallDiscovery(config)
    discovery.random=SimpleNamespace(shuffle=lambda rows:rows.reverse())
    if interrupt:
        with pytest.raises(NeedsInput) as error:original(discovery,seed)
        assert error.value.reason=='platform_budget'
        progress=json.loads(discovery.path.with_suffix('.catalog.json').read_text())
        assert progress['next_url']==interrupted[0] and len(progress['pages'])==(1 if interrupt=='next' else 0)
        discovery=TmallDiscovery(config);discovery.random=SimpleNamespace(shuffle=lambda rows:rows.reverse())
    result=original(discovery,seed)
    assert len(result['pages'])==expected_pages
    assert len(calls)==expected_pages+(0 if cached else 1) and all('other.tmall.com' not in url for url in calls)
    assert (seed['source_url'] in calls) is not cached
    assert result['seed_store_source']==('frozen_capture' if cached else 'live_seed_page')
    assert len(result['candidates'])==(6 if expected_pages==2 else 2)
    assert result['candidate_order']=='randomized_frozen'
    assert [r['id'] for r in result['candidates']]==(['106','105','104','103','102','101'] if expected_pages==2 else ['102','101'])
    count=len(calls)
    discovery=TmallDiscovery(config);discovery.random=SimpleNamespace(shuffle=lambda rows:pytest.fail('Frozen order must not be reshuffled'))
    assert original(discovery,seed)==result and len(calls)==count


@pytest.mark.parametrize('corrupt',['capture','asset','store'])
def test_frozen_store_reuse_rejects_changed_evidence_before_opening_browser(tmp_path,monkeypatch,corrupt):
    from visual_style_agent.storage import canonical
    platform,_,_,_=install_discovery(tmp_path,monkeypatch);info=item(100)
    seed=platform._save_product('seed',info,canonical({'product':info,'authenticated':True}).encode(),lambda source:image_bytes(100))
    asset=Path(seed['asset'])
    if corrupt=='capture':asset.with_suffix('.capture.json').write_text('{}')
    elif corrupt=='asset':asset.write_bytes(b'corrupt')
    else:
        path=asset.with_suffix('.source.json');receipt=json.loads(path.read_text());receipt['shop']='Other store';write_json(path,receipt)
    def forbidden(*a,**k):pytest.fail('Changed evidence must not trigger platform access')
    monkeypatch.setattr(tmall_discovery,'ChromiumSession',forbidden)
    with pytest.raises(NeedsInput) as error:TmallDiscovery(platform.options)._catalog(seed)
    assert error.value.reason=='needs_evidence'


@pytest.mark.parametrize('fault',['scope','next_url'])
def test_catalog_checkpoint_rejects_changed_scope_or_unobserved_store_before_browser_launch(tmp_path,monkeypatch,fault):
    from visual_style_agent.storage import canonical
    platform,_,_,_=install_discovery(tmp_path,monkeypatch);info=item(100)
    seed=platform._save_product('seed',info,canonical({'product':info,'authenticated':True}).encode(),lambda source:image_bytes(100))
    discovery=TmallDiscovery(platform.options)
    binding={k:seed[k] for k in ('source_url','brand','category','sha256')}
    binding.update(count=discovery.count,limit=discovery.limit,pages=discovery.pages)
    if fault=='scope':binding['sha256']='different-seed'
    write_json(discovery.path.with_suffix('.catalog.json'),{'binding':binding,'seed_store':info,
        'aliases':[shop_origin(info['shop_url'])],'pages':[],'candidates':[],
        'next_url':'https://other.tmall.com/category.htm' if fault=='next_url' else info['shop_url']})
    def forbidden(*a,**k):pytest.fail('Invalid saved navigation must not launch a browser')
    monkeypatch.setattr(tmall_discovery,'ChromiumSession',forbidden)
    with pytest.raises(NeedsInput) as error:discovery._catalog(seed)
    assert error.value.reason=='needs_evidence'


@pytest.mark.parametrize('entry,scope,shared',[('frozen_store','brand_category',False),('seed_click','brand_category',False),('seed_click','same_store',True)])
def test_seed_click_entry_reaches_store_through_seed_page_even_with_frozen_store(tmp_path,monkeypatch,entry,scope,shared):
    from test_playwright_collection import snapshot
    from visual_style_agent.storage import canonical
    original=TmallDiscovery.catalog
    platform,_,_,_=install_discovery(tmp_path,monkeypatch);calls=[];clicks=[]
    info=item(100)
    value=snapshot();value.update(shop=item(100)['shop'],shop_url=item(100)['shop_url'])
    if scope=='same_store':
        # 同店范围的种子可以没有可证实的品类（真实 UNVESNO 夹克即如此），种子页解析不能因此停住。
        info.update(category='unclassified',category_source='not_provided_by_page')
        value.update(product_title='Fixture 夹克 100',properties={'品牌':'SNOW FLYING/雪中飞'},parameters='')
    seed=platform._save_product('seed',info,canonical({'product':info,'authenticated':True}).encode(),lambda source:image_bytes(100))
    listing={'url':'https://xuezhongfei.tmall.com/category.htm','title':'默认分类-雪中飞官方旗舰店','authenticated':True,
        'links':[{'url':item(i)['source_url'],'title':item(i)['title']} for i in [101,102]],'next':[]}
    class Link:
        @property
        def first(self):return self
        def locator(self,*a):return self
    class Page:
        url=item(100)['source_url']
        def wait_for_function(self,*a,**k):pass
        def evaluate(self,script):return copy.deepcopy(value if script==tmall_browser.SNAPSHOT_JS else listing)
        def get_by_title(self,*a,**k):return Link()
    class Session:
        def __init__(self,config):self.page=Page()
        def __enter__(self):return self
        def __exit__(self,*a):pass
        def navigate(self,url):
            calls.append(url)
            if url!=seed['source_url']:self.page.url=listing['url']
        def check_risk(self):pass
        def charge(self,*a):pass
        def save(self,*a):pass
        def follow_link(self,link,url):clicks.append(url);self.page.url=listing['url']
    monkeypatch.setattr(tmall_discovery,'ChromiumSession',Session)
    discovery=TmallDiscovery(platform.options|{'discovery_pages':1,'discovery_entry':entry,'discovery_scope':scope})
    assert discovery.frozen_seed_store(seed)
    result=original(discovery,seed,session=Session(platform.options) if shared else None)
    if entry=='seed_click':
        assert calls==([] if shared else [seed['source_url']])
        assert len(clicks)==1 and result['seed_store_source']=='live_seed_page'
        binding=json.loads(discovery.path.with_suffix('.catalog.json').read_text())['binding']
        assert binding['discovery_entry']=='seed_click'
    else:
        assert seed['source_url'] not in calls and not clicks and result['seed_store_source']=='frozen_capture'
    with pytest.raises(AgentError,match='discovery entry'):TmallDiscovery(platform.options|{'discovery_entry':'other'})


class ReverseShuffle:
    def shuffle(self,rows):rows.reverse()


@pytest.mark.parametrize('ranking,expected_calls,expected_bases',[
    ('comparable',['105','103','107','106','102','108'],['sales']*5),
    ('mixed',['109','104','102','108','107'],['store_rank']*3+['random']*2),
    ('short',['105','103','107','109','104','102'],['sales']*2+['store_rank']*3),
    ('none',['109','108','107','106','105','104'],['random']*5)])
def test_verified_sales_falls_back_to_store_rank_then_random_without_repeats(tmp_path,monkeypatch,ranking,expected_calls,expected_bases):
    rows={str(index):item(index) for index in range(100,110)}
    rows['105']['missing_modules']=['detail_images']
    platform,calls,_,_=install_discovery(tmp_path,monkeypatch,rows)
    platform.options.update(discovery_rank='verified_sales',discovery_scope='same_store',media_limit_policy='verified_cap')
    base_catalog=TmallDiscovery.catalog
    def catalog(self,seed,*,session=None):
        result=base_catalog(self,seed,session=session)
        for row,count in zip(result['candidates'],[0,30,60,10,90,40,50,20,0]):
            if count and ranking!='none' and (ranking!='short' or count>=50):
                row['sales']={'count':count,'basis':f'{"已售" if ranking=="mixed" and count==20 else "月销"}{count}'}
            if ranking in ('mixed','short'):
                rank={'109':1,'104':2,'102':3}.get(row['id'])
                if rank:row['store_rank']={'rank':rank,'basis':f'榜单第{rank}名'}
        result['candidates'],result['candidate_order']=tmall_discovery.tiered_catalog(result['candidates'],ReverseShuffle())
        return result
    monkeypatch.setattr(TmallDiscovery,'catalog',catalog)
    result=platform.collect_reference_set()
    assert calls==['100',*expected_calls] and len(set(calls))==len(calls)
    selected=[ident for ident in expected_calls if ident!='105']
    assert result['canonical_ids']==['100',*selected]
    state=json.loads(tmall_discovery.discovery_path(platform.options).read_text())
    assert [row['rank_basis'] for row in state['verified'] if row['id'] in selected]==expected_bases
    calls.clear()
    assert platform.collect_reference_set()==result and calls==[]


def test_store_rank_labels_are_read_from_catalog_links_and_tiers_never_repeat():
    found={}
    tmall_discovery.merge_candidates(found,[
        {'url':'https://detail.tmall.com/item.htm?id=101','title':'榜单第2名商品','text':''},
        {'url':'https://detail.tmall.com/item.htm?id=102','title':'','text':'TOP 1\n羊毛大衣'},
        {'url':'https://detail.tmall.com/item.htm?id=103','title':'衬衫','text':'春季 TOP 9 新款'},
        {'url':'https://detail.tmall.com/item.htm?id=104','title':'长裤','text':'月销 30'},
        {'url':'https://detail.tmall.com/item.htm?id=105','title':'榜单第0名商品','text':''},
        {'url':'https://detail.tmall.com/item.htm?id=101','title':'榜单第2名商品','text':''}],
        'https://detail.tmall.com/item.htm?id=100',20)
    assert {ident:row.get('store_rank',{}).get('rank') for ident,row in found.items()}=={
        '101':2,'102':1,'103':None,'104':None,'105':None}
    assert found['102']['title']=='羊毛大衣'
    for _ in range(20):
        ordered,order=tmall_discovery.tiered_catalog(list(found.values()),tmall_discovery.random.SystemRandom())
        assert order==tmall_discovery.TIERED_ORDER
        assert [row['id'] for row in ordered[:3]]==['104','102','101']
        assert sorted(row['id'] for row in ordered)==sorted(found)
        assert [row['rank_basis'] for row in ordered]==['sales','store_rank','store_rank','random','random']


def test_verified_sales_rejects_catalog_frozen_under_older_ordering_rule(tmp_path,monkeypatch):
    platform,calls,_,_=install_discovery(tmp_path,monkeypatch)
    platform.options.update(discovery_rank='verified_sales',discovery_scope='same_store',media_limit_policy='verified_cap')
    base_catalog=TmallDiscovery.catalog
    monkeypatch.setattr(TmallDiscovery,'catalog',lambda self,seed,*,session=None:base_catalog(self,seed,session=session)|{
        'candidate_order':'store_order_unverified'})
    with pytest.raises(NeedsInput,match='older ordering rule'):platform.collect_reference_set()
    assert calls==['100']
