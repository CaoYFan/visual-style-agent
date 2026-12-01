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
from visual_style_agent.storage import single_task_lock
from visual_style_agent.worker import Worker


@pytest.mark.parametrize('restricted,short,unclassified,auto',[(False,False,False,False),(True,False,False,False),(False,True,False,False),(False,False,True,False),(False,False,False,True),('manual',False,False,False),('resume',False,False,False),('switch',False,False,False)])
def test_homepage_collection_reuses_the_verified_tab_and_archived_images(tmp_path,monkeypatch,restricted,short,unclassified,auto):
    monkeypatch.setenv('VSA_TMALL_LIVE_ENABLED','1')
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
                        for ident,url in urls.items() if ident!=100 and (not short or ident in {101,102})]}
            if script in (tmall_browser.SNAPSHOT_JS,tmall_browser.DATASET_SNAPSHOT_JS):
                ident=int(self.url.split('=')[-1])
                value=snapshot(str(ident))
                value.update(url=self.url,shop=shop_name,shop_url=other_shop if ident==108 else shop,
                    properties={'品牌':'雪中飞','货号':str(ident)} if unclassified and ident==103 else {'品牌':'雪中飞','品类':'羽绒服','货号':str(ident)},
                    current_category_id=None if unclassified and ident==103 else '702' if ident==101 else '701',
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
        if url==cdn(2103 if restricted in ('manual','resume') else 2104) and blocked:
            session.pause_account('platform_restricted','Fixture restriction on the original product')
        return image_bytes(Path(url).stem)

    cookies=[{'name':'tracknick','value':'fixture-nick','domain':'.taobao.com'}]
    driver=fake_driver(monkeypatch,page_factory=Page,cookies=cookies)
    monkeypatch.setattr(browser_session.ChromiumSession,'follow_link',follow_link)
    monkeypatch.setattr(tmall_browser.TmallBrowser,'download',staticmethod(download))
    root=tmp_path/'workbench'
    service=Service(root);worker=Worker(root,policy=QueuePolicy(lease_seconds=600));legacy=LinkWorker(root)
    try:
        status,submission=service.write('/v1/workbench/collections',{'url':urls[100]},'offline-home')
        item=submission['items'][0]['id']
        assert submission['queue_position']==0
        assert status==202 and legacy.once() is None
        with single_task_lock(root):
            assert worker.once() is None and not navigated
        result=worker.once()
        ident=result['id']
        assets=root/'jobs'/ident/'assets'
        if restricted=='switch':
            old_account=result['config']['platform_options']['account_id']
            old_path=assets/'.reference-set-seed.json'
            old_seed=old_path.read_bytes()
            blocked=False
            cookies[0]['value']='new-account'
            path='/v1/workbench/items/'+item+'/recheck'
            assert service.write(path,{},'new-account')[0]==202
            new=worker.once()
            assert new['status']=='completed' and new['id']!=ident
            assert new['config']['platform_options']['account_id']!=old_account
            assert worker.scheduler.run(ident)['status']=='cancelled' and old_path.read_bytes()==old_seed
            assert navigated.count(urls[100])==2 and navigated.count(shop)==2
            return
        if restricted in ('manual','resume'):
            from test_saved_pages import drain, mhtml, submit_file, view
            from visual_style_agent.collection_handoff import collected_set
            from visual_style_agent.workbench_collection import row_for
            from visual_style_agent.service import ServiceError
            task=service,item
            assert result['reason']=='platform_restricted'
            initial=view(task)
            assert (initial['valid'],initial['missing'])==(3,3)
            visits=list(navigated)
            for i in ((103,104,105) if restricted=='manual' else (104,105)):
                page=mhtml(i,brand='雪中飞',category='羽绒服',shop=shop_name,shop_id=None,shop_url=shop)
                submit_file(task,f'{i}.mhtml',page)
            drain(service)
            assert visits==navigated
            if restricted=='resume':
                assert view(task)['valid']==5
                probe='/v1/workbench/items/'+item+'/probe'
                with pytest.raises(ServiceError,match='复查时间'):service.write(probe,{},'early')
                clock[0]+=7201
                blocked=False
                assert service.write(probe,{},'due')[0]==202
                assert worker.once()['status']=='completed'
                assert urls[104] not in navigated and urls[105] not in navigated
                assert navigated[len(visits):]==[urls[103]]
            row=row_for(service.store,item)
            dataset=collected_set(service.store,row)
            receipt=json.loads(Path(dataset['manifest']).read_bytes())
            assert set(receipt['canonical_ids'])=={f'tmall:{i}' for i in range(100,106)}
            manual=[p for p in receipt['product_archives'] if json.loads(Path(p['manifest']).read_bytes()).get('source_kind')=='manual_saved_page']
            assert len(manual)==(3 if restricted=='manual' else 2)
            return
        if restricted:
            assert result['status']=='waiting_input' and result['reason']=='platform_restricted'
            assert navigated==[urls[100],shop,urls[101],urls[108],urls[102],urls[103],urls[104]]
            assert worker.once() is None and legacy.once() is None
            assert downloads.count(cdn(1104))==1
            risk_file=browser_session.account_store(result['config']['platform_options'])/'risk.json'
            risk=json.loads(risk_file.read_bytes())
            assert risk['verification_url']==urls[104] and risk['status']=='paused'
            blocked=False
            response=service.write('/v1/workbench/items/'+item+'/recheck',{},'recheck')
            assert response[0]==202 and response[1]['stage']=='queued'
            result=worker.once()
            assert result['id']==ident
            assert navigated.count(urls[104])==2 and downloads.count(cdn(1104))==1
        assert result['status']=='completed' and not result['usage']
        assert navigated.count(urls[100])==1 and navigated.count(shop)==1
        assert all(navigated.count(urls[i])==1 for i in ((101,102) if short else (101,102,103)))
        assert urls[101] in scrolled and (urls[108] in navigated)==(not short) and urls[108] not in scrolled and urls[107] not in navigated
        assert sum(name=='launch' for name,_ in driver)==1+int(restricted)
        metrics=json.loads((assets/'collection-metrics.json').read_bytes())
        activity_path=browser_session.account_store(result['config']['platform_options'])/'activity.json'
        activity=json.loads(activity_path.read_bytes())
        assert metrics['reused_browser_session'] and metrics['browser_launches']==0
        assert metrics['pacing']['batch_rest_seconds']==result['config']['platform_options']['pacing']['batch_rest_seconds']==180
        assert len(activity['navigation_times'])==len(navigated)==len(metrics['navigations'])+1+int(restricted)
        assert cdn(1100) not in downloads and downloads.count(cdn(3000))==1
        receipt=json.loads((assets/'reference-set.json').read_bytes())
        assert receipt['canonical_ids']==['tmall:100','tmall:101','tmall:102','tmall:103','tmall:104','tmall:105'][:3 if short else 6]
        assert receipt['insufficient_products'] is short
        from visual_style_agent.workbench_data import WorkbenchView
        shortfall=WorkbenchView(service).overview()['jobs'][0].get('shortfall')
        assert shortfall==({'collected':3,'target':6,'candidates':2,'checked':2,'rejections':[]} if short else None)
        # 页面品类只能靠标题推断时，同店不限品类范围记为未分类，仍要求品牌、店铺与货号。
        if not short:
            assert json.loads((assets/'103.source.json').read_bytes())['category']==('unclassified' if unclassified else '羽绒服')
        assert receipt['model_calls']==receipt['image_generation_calls']==0
        assert len(receipt['product_archives'])==(3 if short else 6)
        variants=json.loads((assets/'100.source.json').read_bytes())['variants']
        first,second=variants['skus']
        assert first['images'][0]['source_url']==cdn(3000) and first['skc_id']=='1001'
        assert second['missing_image'] and second['skc_id'] is None
        assert variants['skcs'][0]['images']==first['images']
        assert service.store.db.execute('SELECT COUNT(*) FROM resource_pauses').fetchone()[0]==0
        if auto:
            auto_distill_from_collection(monkeypatch,tmp_path,service,worker,legacy,item,navigated,downloads)
        elif not (restricted or short):
            distill_from_collection(monkeypatch,service,worker,legacy,item,navigated,downloads)
    finally:
        legacy.close();worker.close();service.close()


# Per-call token estimates frozen from the adidas distillation config (2026-11-23).
UNIT_ESTIMATES={"analyze_target":{"input_tokens":2482,"output_tokens":239},"author":{"input_tokens":12823,"output_tokens":6144},"choose":{"input_tokens":855,"output_tokens":116},"compare":{"input_tokens":6570,"output_tokens":2048},"evaluate":{"input_tokens":12000,"output_tokens":4096},"evaluate_set":{"input_tokens":12000,"output_tokens":6144},"evaluate_style":{"input_tokens":6000,"output_tokens":2048},"initialize":{"input_tokens":2689,"output_tokens":2016},"observe":{"input_tokens":15189,"output_tokens":4566},"observe_collection":{"input_tokens":5000,"output_tokens":1000},"organize_collection":{"input_tokens":12000,"output_tokens":3000},"plan_set":{"input_tokens":32000,"output_tokens":6144},"revise":{"input_tokens":6935,"output_tokens":6144},"synthesize":{"input_tokens":19784,"output_tokens":6144}}


def distill_config(estimates=True):
    from test_production_learning import optimization
    from visual_style_agent.domain import AgentConfig
    relay=str(Path(__file__).resolve().parents[1]/'services/pi-runner/providers/relay-chat.mjs')
    cap={'input_tokens':2_000_000,'output_tokens':2_000_000,'amount':'60'}
    profile=lambda model:{'model_id':model,'provider_module':relay,'model_location':'remote','provider_options':{'max_tokens':8192}}
    return AgentConfig.model_validate({'execution':'custom','learning_only':True,'learning_images':True,'image_adapter':'disabled',
        'limits':{'image_calls':0,'model_requests':1000},'allow_remote_assets':True,'total_token_limit':2_000_000,
        'text_model':profile('glm-5.3'),'vision_model':profile('qwen3.5-omni-plus'),
        'model_budget':{'currency':'credit','per_request_input_tokens':300000,'per_request_output_tokens':8192,'run':cap,'task':cap,'batch':cap,
            'prices':{'glm-5.3':{'input_per_million':'1.18','output_per_million':'4.12'},'qwen3.5-omni-plus':{'input_per_million':'1.03','output_per_million':'5.88'}}},
        'learning_optimization':optimization(forecast={'unit_estimates':UNIT_ESTIMATES} if estimates else {})}).model_dump(mode='json')


def distill_from_collection(monkeypatch,service,worker,links,item,navigated,downloads):
    """An unversioned collection starts one standard worker on the verified album."""
    from visual_style_agent.pipeline_collection import load_collection
    from visual_style_agent.pi_runtime import PiRuntime
    from visual_style_agent.service import ServiceError
    from visual_style_agent.workbench_collection import row_for
    from visual_style_agent.workbench_data import WorkbenchView

    visited=(list(navigated),list(downloads))
    row=row_for(service.store,item)
    source=row['run_id']
    assert not {'visual_pipeline','deferred_visual_pipeline'} & json.loads(row['request'])['config']['platform_options'].keys()
    view=WorkbenchView(service)
    assert view.detail(source)['can_start_distill']
    receipt=service.store.get(source,'reference_sets','complete')
    manifest=json.loads(Path(receipt['manifest']).read_bytes())
    archive=Path(manifest['product_archives'][-1]['manifest'])
    original=archive.read_bytes()
    archive.write_bytes(original+b' ')
    path='/v1/workbench/items/'+item+'/distill'
    with pytest.raises(ServiceError,match='哈希'):
        service.write(path,{'config':distill_config()},'bad-start')
    assert view.job_summary(view.job(source))['distill'] is None
    archive.write_bytes(original)
    status,handoff=service.write(path,{'config':distill_config()},'distill-once')
    run=service.scheduler.run(handoff['run_id'])
    snap=run['snapshot']
    assert status==202 and run['status']=='queued' and snap['stage_owner']=='distill'
    assert snap['collection_run']==source and run['batch_id']==row['batch_id']
    assert service.write(path,{'config':distill_config()},'distill-twice')[1]['run_id']==run['id']
    album=load_collection(snap['collection'])
    assert album['manifest_sha256']==receipt['sha256'] and len(album['products'])==handoff['product_count']==6
    assert links.once() is None and view.detail(source)['distill']['run_id']==run['id']
    calls=[]
    def stop(self,key,task,payload):
        calls.append(task)
        raise NeedsInput('fixture_stop','Stop at first measured frame')
    monkeypatch.setattr(PiRuntime,'run',stop)
    result=worker.once()
    assert result['id']==run['id'] and result['reason']=='fixture_stop' and calls==['visual_measure']
    assert view.detail(source)['phases']['learn']['reason']=='fixture_stop'
    assert (navigated,downloads)==visited


def auto_distill_from_collection(monkeypatch,tmp_path,service,worker,links,item,navigated,downloads):
    """首个已完成采集自动进入蒸馏；token 达上限时暂停，用户填写追加额度并点【允许继续】后接着跑。"""
    from visual_style_agent.pi_runtime import PiRuntime
    from visual_style_agent.workbench_collection import row_for
    from visual_style_agent.workbench_data import WorkbenchView
    from visual_style_agent.service import ServiceError
    monkeypatch.setenv('VSA_RELAY_LIVE_ENABLED','1');monkeypatch.setenv('VSA_RELAY_API_KEY','offline-dummy')
    visited=(list(navigated),list(downloads))
    source=row_for(service.store,item)['run_id']
    view=WorkbenchView(service)
    assert worker.auto_distill() is None  # 没有 auto-distill.json 时不自动蒸馏
    config_path=tmp_path/'auto-distill.json'
    config_path.write_text(json.dumps(distill_config()))
    monkeypatch.setenv('VSA_AUTO_DISTILL_CONFIG',str(config_path))
    # Restore an already handed-off historical v2 batch. Its approved budget and
    # pause/resume contract still apply until the user starts a fresh attempt.
    from visual_style_agent.collection_handoff import auto_config, collected_set, distill_request
    collected=collected_set(service.store,row_for(service.store,item))
    request=distill_request(collected,auto_config(service.store.root))
    batch=service.ingress.submit(request,'historical-distill')
    service.store.put(item,'collection_control','distill',{'auto':True,'batch_id':batch,
        'source_run_id':source,'product_count':collected['product_count'],'manifest_sha256':collected['sha256']})
    linked=view.job_summary(view.job(source))['distill']
    assert linked['auto'] and linked['run_id'] is None
    assert worker.auto_distill()=={'action':'waiting_validation','item':item}  # 同一时间只有一个蒸馏
    assert links.once()['reason']=='frozen_collection_evidence'
    calls=[]
    def capped(self,key,task,payload):
        calls.append(task)
        if len(calls)==1:
            from visual_style_agent.model_budget import ModelLedger
            # 真实的上限暂停总发生在已有预留之后：先登记一次调用，账户随之建立。
            ModelLedger(self.store).reserve(self.job,'fixture-call',key,'glm-5.3',1000,100,self.config.model_budget,self.config.limits)
            raise NeedsInput('model_budget_exceeded','Run token ceiling reached')
        raise NeedsInput('fixture_stop','Stop after the grant resumed the run')
    monkeypatch.setattr(PiRuntime,'run',capped)
    result=worker.once()  # 自动确认启动后由同一个 worker 领取执行，无需人工点击启动
    run_id=result['id']
    assert worker.last_auto['action']=='confirmed_start' and worker.last_auto['run_id']==run_id
    assert result['reason']=='model_budget_exceeded' and len(calls)==1
    job=service.store.job(run_id)['config']
    assert job['total_token_limit']==2_000_000 and job['learning_optimization']['forecast'] is None
    assert all(cap['tokens']>=4_000_000 for name,cap in job['learning_optimization']['budgets'].items() if name!='render')
    summary=view.job_summary(view.job(source))
    gate=summary['token_gate']
    assert gate['run_id']==run_id and gate['ceiling']==2_000_000 and gate['max_add']==2_000_000
    assert view.detail(source)['phases']['learn']['label']=='已达 token 上限，待授权'
    assert worker.auto_distill()['action']=='active' and worker.once() is None  # 暂停期间不领取、不再自动启动
    path='/v1/workbench/items/'+item+'/tokens'
    for bad in (0,-1,'500000',1.5,2_000_001):
        with pytest.raises(ServiceError) as error:service.write(path,{'add_tokens':bad},'bad-'+str(bad))
        assert error.value.status==409
    with pytest.raises(ServiceError):service.write(path,{'add_tokens':1000,'extra':1},'extra')
    status,granted=service.write(path,{'add_tokens':500_000},'grant-once')
    assert status==202 and granted['run_id']==run_id and granted['grant']['after']==2_500_000
    assert granted['grant']['usage_and_reservations_retained']
    assert service.store.job(run_id)['config']['total_token_limit']==2_500_000
    assert view.job_summary(view.job(source))['token_gate'] is None or service.run(run_id)['status']=='queued'
    result=worker.once()
    assert result['id']==run_id and result['reason']=='fixture_stop' and len(calls)==2
    assert service.store.job(run_id)['config']['total_token_limit']==2_500_000
    assert json.loads(service.store.db.execute('SELECT config FROM runs WHERE id=?',(run_id,)).fetchone()[0])['total_token_limit']==2_500_000
    with pytest.raises(ServiceError):service.write(path,{'add_tokens':1000},'grant-twice')  # 已不在 token 暂停
    summary=view.job_summary(view.job(source))
    assert not summary['can_generate'] and summary['effect'] is None and summary['final_review'] is None
    with pytest.raises(ServiceError) as error:
        service.write('/v1/workbench/items/'+item+'/effects',{'history_image':'x.png','product_info':{'category':'Polo衫（长袖）','colors':['灰色'],'sizes':['S']}},'effect-early')
    assert error.value.status in {400,404,409}
    assert view.detail(source)['phases']['review']['label']!='已完成'
    # 中止后可用同一份已冻结的采集集重新蒸馏，不重新采集；进行中的蒸馏不能被替换。
    from visual_style_agent.workbench_collection import CONTROL
    redistill='/v1/workbench/items/'+item+'/redistill'
    assert not summary['can_redistill']
    with pytest.raises(ServiceError) as error:service.write(redistill,{},'redistill-early')
    assert error.value.status==409
    with pytest.raises(ServiceError) as error:service.write(redistill,{'x':1},'redistill-extra')
    assert error.value.status==400
    first=service.store.get(item,CONTROL,'distill')['batch_id']
    service.write('/v1/runs/'+run_id+'/cancel',{},'cancel-distill',service.run(run_id)['version'])
    if service.run(run_id)['status']!='cancelled':worker.once()
    assert service.run(run_id)['status']=='cancelled'
    summary=view.job_summary(view.job(source))
    assert summary['can_redistill'] and summary['token_gate'] is None
    receipt=service.store.get(source,'reference_sets','complete')
    previous=service.store.get(item,CONTROL,'distill')
    saved_history=service.store.get(item,CONTROL,'distill_history',[])
    service.store.put(source,'reference_sets','complete',receipt | {'sha256':'0'*64})
    with pytest.raises(ServiceError,match='采集回执'):
        service.write(redistill,{},'redistill-stale-album')
    assert service.store.get(item,CONTROL,'distill')==previous
    assert service.store.get(item,CONTROL,'distill_history',[])==saved_history
    service.store.put(source,'reference_sets','complete',receipt)
    status,again=service.write(redistill,{},'redistill-1')
    assert status==202 and again['batch_id']!=first and not again['auto']
    history=service.store.get(item,CONTROL,'distill_history')
    assert [(h['batch_id'],h['run_id'],h['status']) for h in history]==[(first,run_id,'cancelled')]
    assert service.write(redistill,{},'redistill-1')==(status,again)  # 幂等：同一次点击不会开第二个
    assert worker.auto_distill()=={'action':'active','item':item,'run_id':again['run_id']}
    assert links.once() is None
    assert service.scheduler.run(again['run_id'])['config']['learning_optimization']['forecast'] is not None
    result=worker.once()
    assert result['id']==again['run_id'] and result['id']!=run_id and result['reason']=='fixture_stop'
    assert result['stage_owner']=='distill' and calls[-1]=='visual_measure'
    summary=view.job_summary(view.job(source))
    assert summary['distill']['run_id']==result['id'] and not summary['can_redistill']
    assert (navigated,downloads)==visited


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


def test_login_wait_renews_detection_lease_and_reopens_after_timeout(tmp_path,monkeypatch):
    from playwright.sync_api import Error as BrowserError
    from visual_style_agent.workbench_data import WorkbenchView

    monkeypatch.setenv('VSA_TMALL_LIVE_ENABLED','1')
    monkeypatch.setenv('VSA_TMALL_PROFILE',str(tmp_path/'profile'))
    now=[1000.0]
    cookies=[]
    navigated=[]
    selector_reads=[]
    replaced_document=[]
    url='https://detail.tmall.com/item.htm?id=100'
    monkeypatch.setattr(browser_session.time,'time',lambda:now[0])
    monkeypatch.setattr(browser_session.time,'monotonic',lambda:now[0])

    class Page:
        url='about:blank'

        def set_default_timeout(self,value):pass
        def is_closed(self):return False
        def close(self):pass

        def goto(self,target,**options):
            self.url=('https://login.taobao.com/member/login.jhtml' if len(navigated)==1 and not cookies else target)
            navigated.append(target)
            return SimpleNamespace(status=200)

        def evaluate(self,script):
            if 'detail_restricted' in script:
                if now[0]>=1010 and not replaced_document:
                    replaced_document.append(now[0])
                    raise BrowserError('Execution context was destroyed')
                return {'url':self.url,'login':not cookies}
            if 'SiteNavLogin' in script:
                selector_reads.append(now[0])
                return ''
            raise AssertionError('Unexpected evaluation')

    driver=fake_driver(monkeypatch,cookies,Page)
    service=Service(tmp_path/'data')
    worker=Worker(service.store.root,collection_links=True)
    try:
        def advance(seconds):
            now[0]+=seconds

        monkeypatch.setattr(browser_session.time,'sleep',advance)
        response=service.write('/v1/workbench/collections',{'url':url},'login')
        item=response[1]['items'][0]['id']
        assert worker.once()['reason']=='login'
        assert now[0]>=1300 and navigated==[url] and driver.count(('close_context',None))==1
        pending=WorkbenchView(service).overview()['pending'][0]
        assert pending['stage']=='needs_login' and pending['can_login'] and pending['account_display'] is None
        assert service.store.db.execute('SELECT COUNT(*) FROM resource_pauses').fetchone()[0]==0

        checks=[]
        def validate(platform,target,*,session,preopened=False):
            assert preopened and session.identity==browser_session.account_identity('t用户zx')
            checks.append(target)
            return {'status':'invalid','reason':'product_unavailable','identity':{}}

        from visual_style_agent.tmall import TmallPlatform
        monkeypatch.setattr(TmallPlatform,'validate_url',validate)
        signed_at=now[0]+120
        def sign_in(seconds):
            advance(seconds)
            if now[0]>=signed_at and not cookies:
                stage=WorkbenchView(service).overview()['pending'][0]
                assert stage['stage']=='awaiting_login' and stage['deadline']>now[0]
                cookies.extend([{'name':'tracknick','domain':'.other.invalid','value':'wrong'},
                    {'name':'tracknick','domain':'.taobao.com','value':'t%5Cu7528%5Cu6237zx'}])

        monkeypatch.setattr(browser_session.time,'sleep',sign_in)
        assert service.write('/v1/workbench/items/'+item+'/verify',{},'verify')[0]==202
        assert worker.once()['reason']=='product_unavailable'
        assert checks==[url] and navigated==[url,url,url]
        public=WorkbenchView(service).overview()['pending'][0]
        assert public['account_display']=='t***x' and 't用户zx' not in json.dumps(public,ensure_ascii=False)
        assert replaced_document and selector_reads and driver.count(('close_context',None))==2
    finally:
        worker.close()
        service.close()


def test_restriction_stops_without_refresh_and_manual_recheck_is_deduplicated(tmp_path,monkeypatch):
    from visual_style_agent.tmall import TmallPlatform
    from visual_style_agent.workbench_data import WorkbenchView

    monkeypatch.setenv('VSA_TMALL_LIVE_ENABLED','1')
    monkeypatch.setenv('VSA_TMALL_PROFILE',str(tmp_path/'profile'))
    now=[1000.0]
    navigations=[]
    account='alice-private'
    cookies=[{'name':'_nk_','value':account,'domain':'.taobao.com'}]
    monkeypatch.setattr(browser_session.time,'time',lambda:now[0])
    monkeypatch.setattr(browser_session.time,'monotonic',lambda:now[0])
    monkeypatch.setattr(browser_session.time,'sleep',lambda interval:now.__setitem__(0,now[0]+interval))

    class Page:
        url='about:blank'
        def set_default_timeout(self,value):pass
        def is_closed(self):return False
        def close(self):pass
        def goto(self,url,**options):
            self.url=url
            navigations.append(('goto',now[0],url))
            return SimpleNamespace(status=429)
        def reload(self,**options):
            navigations.append(('reload',now[0],self.url))
            return SimpleNamespace(status=429)
        def evaluate(self,script):
            assert 'detail_restricted' in script
            return {'url':self.url,'blocked':True,'restriction_excerpt':'访问受限','restriction_time':'预计 2030-01-01 8 时'}

    fake_driver(monkeypatch,cookies,Page)
    service=Service(tmp_path/'data')
    worker=Worker(service.store.root,collection_links=True)
    try:
        def validate(platform,url,*,session,preopened=False):
            if not preopened:session.navigate(url)
            session.check_risk()
            raise AssertionError('Restriction was not enforced')

        monkeypatch.setattr(TmallPlatform,'validate_url',validate)
        url='https://detail.tmall.com/item.htm?id=100'
        follower='https://detail.tmall.com/item.htm?id=101'
        item=service.write('/v1/workbench/collections',{'url':url},'initial')[1]['items'][0]['id']
        assert worker.once()['reason']=='platform_restricted'
        assert [entry[0] for entry in navigations]==['goto']
        assert now[0]==navigations[0][1]
        allowed_at=WorkbenchView(service).overview()['pending'][0]['restricted_until']
        assert allowed_at>now[0]
        service.write('/v1/workbench/collections',{'url':follower},'follower')
        assert worker.once()['reason']=='platform_restricted'
        assert len(navigations)==1
        path='/v1/workbench/items/'+item
        assert service.write(path+'/recheck',{},'r1')[1]['stage']=='queued'
        assert service.write(path+'/recheck',{},'r2')[1]['stage']=='queued'
        assert worker.once()['reason']=='platform_restricted'
        assert worker.once() is None
        assert [entry[0] for entry in navigations]==['goto','goto']
        from visual_style_agent.service import ServiceError
        now[0]=allowed_at+1
        for index in range(3):
            assert service.write(path+'/probe',{},f'probe-{index}')[1]['stage']=='queued'
        assert worker.once()['reason']=='platform_restricted'
        assert len(navigations)==3 and worker.once() is None
        with pytest.raises(ServiceError,match='复查时间'):
            service.write(path+'/probe',{},'too-soon')
        assert service.delete_workbench_item(path,{})==(200,{'status':'removed'})
        assert service.delete_workbench_item(path,{})==(200,{'status':'removed'})
        assert service.store.db.execute('SELECT COUNT(*) FROM resource_pauses').fetchone()[0]==1
    finally:
        worker.close()
        service.close()


def test_delete_during_active_login_wait_uses_worker_teardown(tmp_path,monkeypatch):
    import threading
    from concurrent.futures import ThreadPoolExecutor
    from visual_style_agent.workbench_data import WorkbenchView

    monkeypatch.setenv('VSA_TMALL_LIVE_ENABLED','1')
    monkeypatch.setenv('VSA_TMALL_PROFILE',str(tmp_path/'profile'))
    entered=threading.Event()
    resume=threading.Event()

    class Page:
        url='about:blank'
        def set_default_timeout(self,value):pass
        def is_closed(self):return False
        def close(self):pass
        def goto(self,url,**options):
            self.url=url
            return SimpleNamespace(status=200)
        def evaluate(self,script):
            if 'detail_restricted' in script:
                entered.set()
                assert resume.wait(5)
                return {'login':True,'url':self.url}
            return ''

    driver=fake_driver(monkeypatch,page_factory=Page)
    service=Service(tmp_path/'data')
    item=service.write('/v1/workbench/collections',{'url':'https://detail.tmall.com/item.htm?id=204'},'stop')[1]['items'][0]['id']
    path='/v1/workbench/items/'+item

    def drive():
        worker=Worker(service.store.root,collection_links=True)
        try:return worker.once()
        finally:worker.close()

    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            result=pool.submit(drive)
            try:
                assert entered.wait(5)
                assert WorkbenchView(service).overview()['pending'][0]['stage']=='awaiting_login'
                assert service.delete_workbench_item(path,{})==(202,{'status':'stopping','stop_timeout':False})
                assert ('close_context',None) not in driver
                assert WorkbenchView(service).overview()['pending'][0]['stage']=='stopping'
            finally:resume.set()
            assert result.result(timeout=5) is None
        assert ('close_context',None) in driver
        assert service.delete_workbench_item(path,{})==(200,{'status':'removed'})
        assert not WorkbenchView(service).overview()['pending']
    finally:
        service.close()


def test_legacy_workbench_pending_item_uses_live_account_and_deduplicates(tmp_path,monkeypatch):
    from visual_style_agent.production import TMALL_REFERENCE_OPTIONS
    from visual_style_agent.storage import write_json
    from visual_style_agent.tmall import TmallPlatform

    monkeypatch.setenv('VSA_TMALL_LIVE_ENABLED','1')
    root=tmp_path/'data'
    options=TMALL_REFERENCE_OPTIONS | {'account_id':'tmall-main','profile_directory':str(tmp_path/'profile'),
        'session_directory':str(root/'platform-sessions'),'collection_dataset_version':1}
    old_account=browser_session.account_store(options)
    write_json(old_account/'risk.json',{'status':'paused','reason':'platform_restricted'})
    cookie={'name':'tracknick','value':'new-local-account','domain':'.taobao.com'}
    fake_driver(monkeypatch,[cookie])
    service=Service(root)
    worker=Worker(root,collection_links=True)
    try:
        url='https://detail.tmall.com/item.htm?id=1083390960514'
        config={'execution':'custom','collection_only':True,'collect_full_reference_set':True,
            'platform_adapter':'visual_style_agent.tmall:TmallPlatform','image_adapter':'disabled',
            'reference_count':5,'platform_options':options,'limits':{'image_calls':0}}
        batch=service.ingress.submit({'items':[url],'config':config},'collection-legacy')
        item=service.batch(batch)['items'][0]['id']
        with service.store.transaction():
            service.store.db.execute("UPDATE batch_items SET status='needs_identity',reason='platform_restricted' WHERE id=?",(item,))
            service.store.db.execute("UPDATE link_checks SET status='needs_input' WHERE item_id=?",(item,))
            service.store.db.execute("INSERT INTO resource_pauses VALUES('account:tmall-main','platform_restricted')")

        status,duplicate=service.write('/v1/workbench/collections',{'url':url+'&tracking=fixture'},'duplicate')
        assert status==202 and duplicate['duplicate'] and duplicate['items'][0]['id']==item

        def validate(platform,target,*,session,preopened=False):
            assert target==url and session.identity['account_id']==browser_session.account_identity(cookie['value'])['account_id']
            return {'status':'invalid','reason':'product_unavailable','identity':{}}

        monkeypatch.setattr(TmallPlatform,'validate_url',validate)
        assert worker.once()['reason']=='product_unavailable'
        assert service.store.get(item,'collection_identity','current')['nick_display']=='n***t'
        assert service.store.db.execute("SELECT * FROM resource_pauses WHERE resource='account:tmall-main'").fetchone()
        assert json.loads((old_account/'risk.json').read_bytes())['status']=='paused'
    finally:
        worker.close()
        service.close()


def test_delete_running_capture_preserves_files_and_releases_fifo(tmp_path,monkeypatch):
    import threading
    from concurrent.futures import ThreadPoolExecutor
    from visual_style_agent.tmall import TmallPlatform
    from visual_style_agent.workbench_data import WorkbenchView

    monkeypatch.setenv('VSA_TMALL_LIVE_ENABLED','1')
    monkeypatch.setenv('VSA_TMALL_PROFILE',str(tmp_path/'profile'))
    entered=threading.Event()
    release=threading.Event()
    files=[]
    checked=[]

    class Page:
        url='about:blank'
        def set_default_timeout(self,value):pass
        def is_closed(self):return False
        def close(self):pass
        def evaluate(self,script):return {'url':self.url}

    driver=fake_driver(monkeypatch,[{'name':'tracknick','value':'test-account','domain':'.taobao.com'}],Page)

    def validate(platform,url,*,session,preopened=False):
        checked.append(url)
        return {'status':'valid','reason':'fixture','identity':{
            'brand':{'namespace':'tmall','name':'Test'},'category':'Outerwear','product_id':'777'}} if url.endswith('777') else {
            'status':'invalid','reason':'product_unavailable','identity':{}}

    def collect(platform,*,session):
        with platform.measured_session(session):
            path=platform.directory/'downloaded-material.png'
            path.write_bytes(image_bytes(42))
            files.append(path)
            entered.set()
            assert release.wait(5)
            session.check_owner()
            raise AssertionError('The cancelled run continued collecting')

    monkeypatch.setattr(TmallPlatform,'validate_url',validate)
    monkeypatch.setattr(TmallPlatform,'collect_reference_set',collect)
    service=Service(tmp_path/'data')
    first='https://detail.tmall.com/item.htm?id=777'
    next_url='https://detail.tmall.com/item.htm?id=778'
    first_item=service.write('/v1/workbench/collections',{'url':first},'stop-running')[1]['items'][0]['id']
    path='/v1/workbench/items/'+first_item

    def drive():
        worker=Worker(service.store.root,collection_links=True)
        try:return worker.once()
        finally:worker.close()

    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            result=pool.submit(drive)
            try:
                assert entered.wait(5)
                view=WorkbenchView(service)
                assert view.overview()['jobs'][0]['stage']=='collecting'
                second=service.write('/v1/workbench/collections',{'url':next_url},'next')[1]
                assert second['queue_position']==1
                assert service.delete_workbench_item(path,{})[0]==202
                assert view.overview()['jobs'][0]['stage']=='stopping'
                assert ('close_context',None) not in driver
            finally:release.set()
            stopped=result.result(timeout=5)
        assert stopped['status']=='cancelled' and files[0].is_file()
        assert not WorkbenchView(service).overview()['jobs']
        assert ('close_context',None) in driver
        assert drive()['reason']=='product_unavailable'
        assert checked==[first,next_url]
    finally:
        service.close()


def test_cancelled_legacy_item_is_shown_as_cancelled_without_login_action(tmp_path,monkeypatch):
    from visual_style_agent.workbench_data import WorkbenchView

    monkeypatch.setenv('VSA_TMALL_LIVE_ENABLED','1')
    monkeypatch.setenv('VSA_TMALL_PROFILE',str(tmp_path/'profile'))
    service=Service(tmp_path/'data')
    try:
        item=service.write('/v1/workbench/collections',{'url':'https://detail.tmall.com/item.htm?id=205'},'cancelled')[1]['items'][0]['id']
        with service.store.transaction():
            service.store.db.execute("UPDATE batch_items SET status='cancelled',reason='user_cancelled' WHERE id=?",(item,))
            service.store.db.execute("""UPDATE link_checks SET status='cancelled',
                result='{"identity":{},"reason":"login","status":"needs_input"}' WHERE item_id=?""",(item,))
        public=WorkbenchView(service).overview()['pending'][0]
        assert (public['stage'],public['can_login'],public['can_delete'])==('cancelled',False,True)
        assert service.delete_workbench_item('/v1/workbench/items/'+item,{})==(200,{'status':'removed'})
        assert not WorkbenchView(service).overview()['pending']
    finally:
        service.close()


@pytest.mark.parametrize('status,updates,expected', [
    ('running',{},'collecting'), ('failed',{},'collect_failed'), ('completed',{},'waiting_distill'),
    ('completed',{'distill':{'status':'queued','reason':None}},'distilling'),
    ('completed',{'distill':{'status':'waiting_input','reason':'model_budget_unknown'}},'distill_paused'),
    ('completed',{'distill':{'status':'waiting_input','reason':'learning_review'},'skill_review':{'status':'pending'}},'skill_review'),
    ('completed',{'distill':{'status':'queued','reason':None},'skill_review':{'status':'queued_changes'}},'skill_revising'),
    ('completed',{'distill':{'status':'failed','reason':'error'},'can_redistill':True},'distill_ended'),
    ('completed',{'distill':{'status':'completed','reason':None},'can_generate':True},'ready_to_generate'),
    ('completed',{'effect':{'status':'queued','verdict':None}},'generating'),
    ('completed',{'effect':{'status':'waiting_input','verdict':None},'final_review':{'id':'r1'}},'effect_review'),
    ('completed',{'effect':{'status':'waiting_input','verdict':None},'final_review':{'id':'r1','batch':{'name':'gallery'}}},'effect_batch_review'),
    ('completed',{'effect':{'status':'completed','verdict':'approve'}},'completed'),
    ('completed',{'effect':{'status':'completed','verdict':'reject'}},'effect_rejected'),
])
def test_collection_chain_state(status,updates,expected):
    from visual_style_agent.workbench_data import chain_state
    assert chain_state({'status':status}|updates)==expected


@pytest.mark.parametrize('action,next_state', [('approve','skill_review'),('discard','distill_ended'),('second','skill_review')])
def test_workbench_skill_review_queue_archive_and_decision(tmp_path,monkeypatch,action,next_state):
    from test_queue import submit
    from test_v4_learning import collection,policy
    from visual_style_agent.adapters import ScopedPlatform
    from visual_style_agent.service import ServiceError
    from visual_style_agent.skills import load_skill
    from visual_style_agent.storage import canonical
    from visual_style_agent.workbench_data import WorkbenchView

    original_collect=ScopedPlatform.collect
    def collect(platform,ident):
        product=original_collect(platform,ident)
        collection(product)
        return product
    monkeypatch.setattr(ScopedPlatform,'collect',collect)
    service=Service(tmp_path/'data');worker=Worker(service.store.root,collection_links=False)
    store=service.store
    source,collection_batch,item='run-source','collection-test','collection-test-item-1'
    try:
        submit(service.scheduler,['mock://catalog/A/shoes/a'],config={'learning_only':True,'learning_images':True,
               'model_budget':policy().model_dump(),'limits':{'image_calls':0}})
        learned=worker.once()
        assert learned['reason']=='learning_review',learned
        job=learned['id']
        run=service.scheduler.run(job)
        with store.transaction():
            config={'collection_only':True,'execution':'mock'}
            store.db.execute('INSERT INTO batches VALUES(?,?,?,?)',(collection_batch,'source',canonical({'config':config}),1))
            store.db.execute("""INSERT INTO runs(id,task_id,scope_id,batch_id,config,mode,brief,status,created_at)
                VALUES(?,?,?,?,?,'product_art','','completed',1)""",(source,run['task_id'],run['scope_id'],collection_batch,canonical(config)))
            store.db.execute("""INSERT INTO batch_items(id,batch_id,position,source,data,status,evidence,run_id)
                VALUES(?,?,0,'null','{}','grouped','[]',?)""",(item,collection_batch,source))
        store.put(item,'collection_control','distill',{'batch_id':run['batch_id']})
        view=WorkbenchView(service)
        assert [row['id'] for row in view.overview()['jobs']]==[source]
        assert view.job_summary(view.job(source))['chain_state']=='skill_review'
        rendered=view.reviewed_skill(item)
        review=store.records(job,'learning_reviews')[0]
        original=review['snapshot']['artifact']
        package=load_skill(original)
        assert rendered['artifact']['sha256']==original['sha256']
        assert rendered['rules']==package['style']['rules'] and rendered['recipes']==package['recipes']
        assert len(rendered['templates'])==len(package['presentation']['templates'])
        assert rendered['usage'][0]['calls'] and rendered['artifact']['models']==['mock-style-v1']
        archive=Path(original['archive']);contents=archive.read_bytes()
        archive.write_bytes(contents+b'tampered')
        with pytest.raises(ServiceError) as invalid:view.reviewed_skill(item)
        assert invalid.value.status==409
        archive.write_bytes(contents)
        base='/v1/workbench/items/'+item
        frozen=store.records(job,'skill_reviews')[0]
        assert frozen['snapshot']['actions']==['redistill','discard']
        body={'action':action,'review_id':frozen['id'],'hash':frozen['hash']}
        with pytest.raises(ServiceError) as stale:service.write(base+'/skill-review',body | {'hash':'stale'},'stale')
        assert stale.value.status==409
        if action=='discard':
            first=service.write(base+'/skill-review',body,'decision-1')
            assert first==service.write(base+'/skill-review',body,'decision-2')
            assert worker.once()['status']=='cancelled'
        else:
            with pytest.raises(ServiceError) as invalid:service.write(base+'/skill-review',body,'mock-denied')
            assert invalid.value.status==400 and worker.once() is None
        public=view.job_summary(view.job(source))
        assert public['chain_state']==next_state
        assert not public['can_generate'] and not store.records(job,'accepted_learning')
    finally:worker.close();service.close()


@pytest.mark.parametrize('status,verdict,repairing,state',[
    ('failed',None,False,'effect_failed'),('cancelled',None,False,'effect_cancelled'),
    ('cancelled','reject',False,'effect_rejected'),('queued',None,True,'effect_changes'),
    ('waiting_input',None,False,'effect_paused'),
])
def test_collection_effect_states_are_distinct(status,verdict,repairing,state):
    from visual_style_agent.workbench_data import chain_state
    task={'status':'completed','effect':{'status':status,'verdict':verdict,'repairing':repairing,
                                        'reason':'model_budget_exceeded' if status=='waiting_input' else None}}
    assert chain_state(task)==state
