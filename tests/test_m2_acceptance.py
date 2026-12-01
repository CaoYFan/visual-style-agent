from concurrent.futures import ThreadPoolExecutor
import copy
import json
from threading import Barrier, Event
from types import SimpleNamespace

import pytest

from test_playwright_collection import options,snapshot
from visual_style_agent import browser_session,notify_desktop
from visual_style_agent.browser_session import ChromiumSession,session_status
from visual_style_agent.collection_metrics import CollectionMetrics,m2_report
from visual_style_agent.domain import NeedsInput
from visual_style_agent.storage import write_json
from visual_style_agent.tmall_browser import SNAPSHOT_JS,TmallBrowser


TARGET='https://detail.tmall.com/item.htm?id=100'


def test_offline_custom_run_does_not_write_desktop_alert(tmp_path,monkeypatch):
    monkeypatch.setenv('VSA_DESKTOP_NOTIFY_DIR',str(tmp_path))
    run={'id':'offline-run','status':'waiting_input','reason':'learning_review','config':{'execution':'custom'}}
    from visual_style_agent.storage import Store
    store=Store(tmp_path/'data')
    monkeypatch.setenv('VSA_DESKTOP_NOTIFY_ENABLED','1')
    try:notify_desktop.notify_run(store,run)
    finally:store.close()
    assert not list(tmp_path.glob("VSA-*.html"))


@pytest.mark.parametrize('reason,event',[
    ('learning_review','learning_review'),('model_budget_unknown','model_budget_unknown'),
    ('model_output_truncated','model_output_truncated'),('stage_retry_exhausted','stage_retry_exhausted'),
    ('stage_forecast_exceeded','stage_forecast_exceeded'),('stage_budget_exceeded','stage_budget_exceeded'),
    ('stage_cost_deviation','stage_cost_deviation'),
])
def test_distillation_notice_names_the_actual_wait_reason(monkeypatch,reason,event):
    alerts=[]
    monkeypatch.setattr(notify_desktop,'desktop_notice',lambda ident,kind,**kwargs:alerts.append(kind))
    run={'id':'live-run','status':'waiting_input','reason':reason,'config':{'execution':'custom'}}
    notify_desktop.notify_run(None,run,None)
    assert alerts==[event]


def test_notice_distinguishes_single_call_from_accumulated_budget(monkeypatch):
    alerts=[]
    monkeypatch.setattr(notify_desktop,'desktop_notice',lambda ident,kind,**kwargs:alerts.append(kind))
    run={'id':'live-run','status':'waiting_input','reason':'model_budget_exceeded','config':{'execution':'custom'}}
    budget={'total_tokens':{'overrun':False},'accounts':[{'used':6,'reserved':0,'ceiling':10}],
            'calls':[{'status':'overrun','receipt':{'completion_tokens':6},
                      'reservation':{'reserved':{'input_tokens':0,'output_tokens':4}}}]}
    notify_desktop.notify_run(None,run,None,budget)
    budget['accounts'][0]['ceiling']=5
    notify_desktop.notify_run(None,run,None,budget)
    assert alerts==['model_call_overrun','budget_exhausted']


@pytest.mark.parametrize('scenario',['recovered','wrong_product','hard_limit','reappears','closed','headless','api_only'])
def test_m2_manual_verification_is_read_only_and_fails_closed(tmp_path,monkeypatch,scenario):
    clock=[1000];actions=[];guards=[]
    monkeypatch.setattr(browser_session.time,'time',lambda:clock[0])
    def advance(due):
        guards.append(due)
        clock[0]=max(due,clock[0])
    def notice(job,event,**kwargs):
        actions.append((event,clock[0]))
        return True
    monkeypatch.setattr(notify_desktop,'desktop_notice',notice)
    session=ChromiumSession(options(tmp_path)|{'collection_job':'fixture-run','headless':scenario=='headless',
        'pacing':{'verification_timeout_seconds':30}})
    session.expected_url=TARGET
    session.wait_until=advance
    class Page:
        def bring_to_front(self):actions.append(('fronted',clock[0]))
        def is_closed(self):return scenario=='closed' and clock[0]>1000
        @property
        def url(self):
            return TARGET if scenario!='wrong_product' or clock[0]<1003 else TARGET.replace('100','101')
        def evaluate(self,script):
            actions.append(('read',clock[0]))
            if script==SNAPSHOT_JS:
                return snapshot()
            return {'url':self.url,'challenge':scenario!='api_only' and (
                clock[0]<1003 or scenario=='reappears' and clock[0]>=1009),'blocked':scenario=='hard_limit'}
    session.page=Page()
    session.save=lambda authenticated:actions.append(('save',clock[0]))
    if scenario=='api_only':session.response_risk='captcha'
    with CollectionMetrics(tmp_path/'assets').attempt() as metrics:
        session.metrics=metrics
        if scenario=='recovered':
            session.check_risk()
            assert session.verification_recoveries==1 and session.metrics.data['verifications'][0]['status']=='recovered'
            entry=metrics.data['verifications'][0]
            assert entry['confirmed_at']==1006 and entry['resume_after']==1126 and entry['resumed_at']==1126
            assert [name for name,_ in actions if name!='read']==['captcha','fronted','save',None]
            assert entry['read_only_checks']>=2 and guards
            assert session_status(session.options)['next_navigation_at']==1126
            assert json.loads((session.account_directory/'risk.json').read_bytes())['access_verified'] is True
            session.risk_signal=lambda:{'challenge':True,'url':TARGET}
            with pytest.raises(NeedsInput,match='Repeated manual verification') as failure:session.check_risk()
            assert failure.value.reason=='platform_restricted'
            assert sum(name=='captcha' for name,_ in actions)==1
        else:
            with pytest.raises(NeedsInput) as failure:session.check_risk()
            assert failure.value.reason=='platform_restricted' and session.verification_recoveries==0
            assert all(name not in {'save',None} for name,_ in actions)
            if scenario in {'hard_limit','headless','api_only'}:
                assert 'fronted' not in [name for name,_ in actions]
            else:
                assert [name for name,_ in actions].count('fronted')==1
                assert metrics.data['verifications'][0]['status'] in {'timeout','stopped'}
        assert session_status(session.options)['reason']=='platform_restricted'


def test_m2_captcha_keeps_page_and_persists_pause_if_cancelled(tmp_path,monkeypatch):
    from visual_style_agent.domain import Cancelled
    session=ChromiumSession(options(tmp_path))
    session.expected_url=TARGET
    calls=[]
    session.page=SimpleNamespace(bring_to_front=lambda:calls.append('fronted'))
    session.check_owner=lambda:(_ for _ in ()).throw(Cancelled('cancelled locally'))
    monkeypatch.setattr(notify_desktop,'desktop_notice',lambda *args,**kwargs:True)
    with pytest.raises(Cancelled):
        with CollectionMetrics(tmp_path/'assets').attempt() as metrics:
            session.metrics=metrics
            session.wait_for_manual_verification()
    assert calls==['fronted'] and session_status(session.options)['reason']=='captcha'
    assert metrics.data['status']=='interrupted'


def test_m2_shared_migration_clears_old_batch_delay_and_keeps_verification_cooldown(tmp_path,monkeypatch):
    monkeypatch.setattr(browser_session.time,'time',lambda:1000)
    session=ChromiumSession(options(tmp_path))
    path=session.account_directory/'activity.json'
    write_json(path,{'last_navigation':990,'next_navigation_at':1800,'navigation_pause_kind':'batch_rest',
        'next_batch_rest_navigation':4,'verification_cooldown_until':1060,'ten_minutes':{'start':990,'count':2}})
    with CollectionMetrics(tmp_path/'assets').attempt() as metrics:
        session.metrics=metrics
        state=session.navigation_activity()
        assert state['next_navigation_at']==1060 and state['ten_minutes']['count']==2
        assert 'navigation_pause_kind' not in state and 'next_batch_rest_navigation' not in state
        assert metrics.data['legacy_batch_rest_cleared']
        assert session.navigation_activity()==state


def test_m2_shared_limits_enforce_both_windows_without_charging_page_reads(tmp_path,monkeypatch):
    clock=[1000]
    monkeypatch.setattr(browser_session.time,'time',lambda:clock[0])
    session=ChromiumSession(options(tmp_path))
    with CollectionMetrics(tmp_path/'assets').attempt() as metrics:
        session.metrics=metrics
        for _ in range(30):
            session.charge('read_product')
            session.charge('navigate')
        with pytest.raises(NeedsInput) as short:session.charge('navigate')
        assert short.value.retry_at==1600
        clock[0]=1600
        for _ in range(30):session.charge('navigate')
        clock[0]=2200
        with pytest.raises(NeedsInput) as hour:session.charge('navigate')
        assert hour.value.retry_at==4600
        activity=json.loads((session.account_directory/'activity.json').read_bytes())
        assert activity['navigation_times']==[1000]*30+[1600]*30 and not activity['other_operation_times']


def test_m2_cdn_counts_actual_inflight_peak_success_and_failure(tmp_path):
    entered=Barrier(3)
    release=Event()
    third=Event()
    def request(metrics, fail=False):
        with metrics.media_request():
            entered.wait(timeout=5)
            assert release.wait(5)
            if fail:raise OSError('fixture media failure')
    def final_request(metrics):
        with metrics.media_request():third.set()
    with CollectionMetrics(tmp_path,cdn_limit=2).attempt() as metrics, ThreadPoolExecutor(3) as pool:
        first=pool.submit(request,metrics);second=pool.submit(request,metrics,True)
        entered.wait(timeout=5)
        last=pool.submit(final_request,metrics)
        assert not third.wait(.1)
        assert metrics.data['cdn']['in_flight']==metrics.data['cdn']['max_concurrency']==2
        release.set()
        first.result(timeout=5)
        with pytest.raises(OSError):second.result(timeout=5)
        last.result(timeout=5)
        metrics.cache_hit()
    cdn=json.loads(metrics.path.read_bytes())['cdn']
    assert cdn['requests']==cdn['measured_requests']==cdn['finished']==3
    assert cdn['in_flight']==0 and cdn['max_concurrency']==2 and cdn['cache_hits']==1


def test_m2_actual_download_occupies_slot_through_response_disposal(tmp_path):
    with CollectionMetrics(tmp_path).attempt() as metrics:
        seen=[]
        def observe(moment):
            assert metrics.data['cdn']['in_flight']==1
            seen.append(moment)
        response=SimpleNamespace(status=200,headers={},body=lambda:observe('body') or b'fixture',dispose=lambda:observe('disposal'))
        client=SimpleNamespace(get=lambda *args,**kwargs:observe('request') or response,dispose=lambda:None)
        session=SimpleNamespace(check_risk=lambda:None,before_media_request=lambda:None,media_cache={},
            media_stats={'cdn_requests':0,'browser_cache_hits':0},metrics=metrics,
            playwright=SimpleNamespace(request=SimpleNamespace(new_context=lambda:client)))
        assert TmallBrowser.download(session,'https://img.alicdn.com/test.png')==b'fixture'
        assert seen==['request','body','disposal'] and metrics.data['cdn']['in_flight']==0
        session.media_cache['https://img.alicdn.com/test.png']=b'cached'
        assert TmallBrowser.download(session,'https://img.alicdn.com/test.png')==b'cached'
    assert metrics.data['cdn']['requests']==1 and metrics.data['cdn']['cache_hits']==1


def test_m12_m2_accepts_complete_evidence_at_configured_pace_without_conflating_gaps(tmp_path):
    from scripts.verify_e2e import read_m2

    with CollectionMetrics(tmp_path).attempt() as metrics:
        metrics.data['browser_launches']=1
        metrics.navigation('navigate',1000,slow=False,interval=20,min_interval=20)
        metrics.navigation('click',1020.2,slow=False,interval=20,min_interval=20)
        metrics.click(metrics.started,'clicked',{'x_ratio':.5,'y_ratio':.5},dispatched=True)
        with metrics.media_request():pass
    _,verdict=read_m2(metrics.path,mock=False)
    assert verdict['status']=='passed' and verdict['outside_profile']
    assert verdict['checks']['manual_window_and_notification'] is None
    assert 'manual_window_and_notification' in verdict['not_applicable']
    for name in ('navigation_pacing','click_evidence','cdn_concurrency'):assert verdict['checks'][name] is True
    def paced(intervals,gaps,*,stage='normal',floor=20):
        broken=copy.deepcopy(metrics.data)
        for row,interval,gap in zip(broken['navigations'],intervals,gaps):
            row.update(interval_seconds=interval,min_interval_seconds=floor,gap_seconds=gap,stage=stage)
        return m2_report(broken,mock=False)
    assert paced([20,20],[None,19.6])['status']=='passed'
    assert paced([60,60],[None,60],stage='soft_slow',floor=60)['status']=='passed'
    # 随机间隔：每次的实际间隔须不短于上一次抽到的值，抽样下限不得低于 3 秒。
    assert paced([3,17.5],[None,3],floor=3)['status']=='passed'
    assert paced([7.2,7.8],[None,7.2],floor=3)['status']=='passed'
    for intervals,gaps,options in (([.1,.1],[None,.1],{'floor':.1}),([2.9,2.9],[None,2.9],{'floor':2.9}),
            ([17.5,3],[None,10],{'floor':3}),
            ([600,600],[None,5],{}),([20,20],[None,5],{}),([30,30],[None,30],{'stage':'soft_slow','floor':30}),
            ([15,20],[None,20],{})):
        verdict=paced(intervals,gaps,**options)
        assert verdict['checks']['navigation_pacing'] is False and verdict['status']=='failed'
    legacy=copy.deepcopy(metrics.data);legacy['navigations'][0].pop('min_interval_seconds')
    assert m2_report(legacy,mock=False)['checks']['navigation_pacing'] is False
    broken=copy.deepcopy(metrics.data);broken['navigations'][0]['navigation_pause_kind']='batch_rest'
    assert m2_report(broken,mock=False)['checks']['navigation_pacing'] is False
    missing=copy.deepcopy(metrics.data);missing.pop('cdn')
    assert m2_report(missing,mock=False)['status']=='partial'
    broken=copy.deepcopy(metrics.data);broken['clicks'][0]['verified']=False
    assert m2_report(broken,mock=False)['checks']['click_evidence'] is False
    broken=copy.deepcopy(metrics.data);broken['cdn']['in_flight']=1
    assert m2_report(broken,mock=False)['checks']['cdn_concurrency'] is False
    manual=copy.deepcopy(metrics.data);manual['risk_events']=[{'kind':'captcha'}]
    manual['wall_seconds']=1200
    manual['verifications']=[{'detected_at':1000,'notified_at':1002,'fronted_at':1003,'confirmed_at':1006,'resume_after':1126,
        'resumed_at':1126,'status':'recovered','read_only_checks':4}]
    assert m2_report(manual,mock=False)['checks']['verification_cooldown'] is True
    assert m2_report(manual,mock=False)['status']=='passed'
    manual['wall_seconds']=1200.001
    assert m2_report(manual,mock=False)['checks']['collection_time'] is False
    manual['verifications'][0]['resumed_at']=1125
    assert m2_report(manual,mock=False)['checks']['verification_cooldown'] is False
    assert m2_report(metrics.data,mock=True)['status']=='not_run'


@pytest.mark.parametrize('stage',['seed','references'])
def test_m12_collection_stages_use_fresh_evidence_without_model_calls(tmp_path,monkeypatch,stage):
    from scripts import verify_e2e
    from visual_style_agent.tmall import TmallPlatform

    root=tmp_path/'data';calls=[]
    monkeypatch.setattr(verify_e2e,'session_status',lambda options:{'status':'authenticated'})
    def collect(collector,scope):
        calls.append(scope)
        assert collector.options['discovery_count']==5 and collector.options['max_images']==60
        assert collector.options['discovery_entry']=='seed_click' and collector.options['media_limit_policy']=='verified_cap'
        with CollectionMetrics(collector.directory).attempt() as metrics:
            metrics.data['browser_launches']=1
            counts={'ten_minutes':1,'hour':1}
            metrics.navigation('navigate',1000,slow=False,interval=20,min_interval=20,account_counts=counts)
            if scope=='references':
                metrics.navigation('click',1020,slow=False,interval=20,min_interval=20,account_counts={'ten_minutes':2,'hour':2})
                metrics.click(metrics.started,'clicked',{'x_ratio':.5,'y_ratio':.5},dispatched=True)
            metrics.cache_hit()
        return [{'id':str(index),'source_url':TARGET.replace('100',str(100+index)),'sha256':f'{index:064x}'}
            for index in range(1 if scope=='seed' else 6)]
    monkeypatch.setattr(TmallPlatform,'collect_measured_seed',lambda self:collect(self,'seed')[0])
    monkeypatch.setattr(TmallPlatform,'collect_reference_set',lambda self:{'products':collect(self,'references')})
    args=SimpleNamespace(stage=stage,timeout=10,seed=TARGET)
    config=SimpleNamespace(execution='custom',platform_options=options(tmp_path))
    assert verify_e2e.collection_stage(args,config,root,'fixture-e2e')==0
    report=json.loads((tmp_path/'report.json').read_bytes())
    assert calls==[stage] and report['passed'] and report['m2']['status']=='passed'
    assert report['model_calls']==report['image_generation_calls']==0
    assert report['checks']['navigation_under_ten_minute_cap']
    assert report['checks'].get('collection_within_30_minutes') is (True if stage=='references' else None)
    assert ('click_evidence' in report['m2']['not_applicable']) is (stage=='seed')


def test_m12_human_quality_record_binds_both_real_deliveries_and_requires_all_checks(tmp_path):
    from scripts.verify_e2e import QUALITY_CHECKS,VerificationFailed,record_quality_review
    from visual_style_agent.storage import file_hash

    skill=tmp_path/'store.skill';images=tmp_path/'image-set.zip'
    skill.write_bytes(b'fixture skill');images.write_bytes(b'fixture images')
    report=tmp_path/'report.json';decisions=tmp_path/'decisions.json'
    targets={key:{'path':str(path),'sha256':file_hash(path)} for key,path in [('skill',skill),('image_set',images)]}
    reference=tmp_path/'reference.png';reference.write_bytes(b'fixture reference')
    write_json(report,{'execution':'custom','mode':'B','checks':{'skill_accepted':True},
        'quality':{'targets':targets,'references':[{'path':str(reference),'sha256':file_hash(reference)}]}})
    review={'skill_sha256':targets['skill']['sha256'],'image_set_sha256':targets['image_set']['sha256'],'reviewer':'人工夹具',
        'checks':{key:{'passed':True,'notes':'对照本轮图片与参考夹具。'} for key in QUALITY_CHECKS}}
    review['checks']['generated_comparison']['passed']=None
    write_json(decisions,review)
    with pytest.raises(VerificationFailed,match='三项'):record_quality_review(report,decisions)
    review['checks']['generated_comparison']['passed']=False
    write_json(decisions,review)
    assert record_quality_review(report,decisions)==1
    assert json.loads((tmp_path/'quality-review.json').read_bytes())['verdict']=='failed'
    images.write_bytes(b'changed')
    with pytest.raises(VerificationFailed,match='哈希'):record_quality_review(report,decisions)


def test_m2_session_navigation_evidence_records_floor_and_actual_wait(tmp_path,monkeypatch):
    clock=[1000]
    monkeypatch.setattr(browser_session.time,'time',lambda:clock[0])
    session=ChromiumSession(options(tmp_path))
    session.wait_until=lambda due:clock.__setitem__(0,max(clock[0],due))
    session.check_risk=lambda:None
    draws=iter([60.0,60.0,60.0,60.0]);bounds=[]
    session.random=SimpleNamespace(uniform=lambda low,high:bounds.append((low,high)) or next(draws))
    with CollectionMetrics(tmp_path/'assets').attempt() as metrics:
        session.metrics=metrics
        metrics.configure_pacing(session.pacing.model_dump())
        for kind in ('navigate','click','click'):session.before_collection_navigation(kind)
        rows=metrics.data['navigations']
        clock[0]+=2
        session.finish_navigation_batch()
        session.before_collection_navigation('navigate')
        assert bounds==[]  # 固定 60 秒不需要抽样
        assert [row['batch_position'] for row in rows]==[1,2,3,1]
        assert [row['min_interval_seconds'] for row in rows]==[60,60,180,60]
        assert [row['interval_seconds'] for row in rows]==[60,60,180,60]
        assert [row['gap_seconds'] for row in rows]==[None,60,60,182.0]
        assert {row['pacing'] for row in rows}=={'fixed'}
        assert m2_report(metrics.data,mock=False)['checks']['navigation_pacing'] is True
        skipped=copy.deepcopy(metrics.data);skipped['navigations'][1]['gap_seconds']=56
        assert m2_report(skipped,mock=False)['checks']['navigation_pacing'] is False
        cut_rest=copy.deepcopy(metrics.data);cut_rest['navigations'][-1]['at']-=2
        assert m2_report(cut_rest,mock=False)['checks']['navigation_pacing'] is False


@pytest.mark.parametrize('interrupted',[False,True])
def test_batch_rest_survives_new_sessions_and_different_output_in_project(tmp_path,monkeypatch,interrupted):
    from test_playwright_collection import fake_driver

    clock=[1000.0];dispatches=[]
    monkeypatch.setenv('VSA_TMALL_LIVE_ENABLED','1')
    monkeypatch.setattr(browser_session.time,'time',lambda:clock[0])
    monkeypatch.setattr(browser_session.time,'sleep',lambda seconds:clock.__setitem__(0,clock[0]+seconds))
    def navigate(url,**kwargs):
        dispatches.append(clock[0])
        clock[0]+=2
        return SimpleNamespace(status=200)
    fake_driver(monkeypatch,page_factory=lambda:SimpleNamespace(goto=navigate,
        set_default_timeout=lambda value:None,is_closed=lambda:False,close=lambda:None))
    configs=[options(tmp_path/f'job-{index}')|{'session_directory':str(tmp_path/'sessions'),'pacing':{'navigation_min_seconds':45,'navigation_seconds':45}}
        for index in range(4)]
    for index,config in enumerate(configs[:3]):
        session=ChromiumSession(config);session.check_risk=lambda:None
        with CollectionMetrics(tmp_path/f'assets-{index}').attempt() as metrics:
            session.metrics=metrics
            with session:
                if interrupted and index==2:
                    session.before_navigation()
                    navigate(TARGET)
                else:session.navigate(TARGET)
            assert metrics.data['navigations'][0]['batch_position']==index+1
    with pytest.raises(NeedsInput) as error:
        with ChromiumSession(configs[3]):pytest.fail('Account rest must defer the legacy browser launch')
    due=dispatches[2]+182
    assert error.value.reason=='platform_budget' and error.value.retry_at==due
    assert session_status(configs[3])['next_navigation_at']==due
    assert len(dispatches)==3 and (browser_session.account_store(configs[3])/'activity.json').exists()
    with ChromiumSession(options(tmp_path/'unrelated')|{'account_id':'another-account'}) as unrelated:
        unrelated.navigate(TARGET)
    assert dispatches[-1]<due
    clock[0]=due
    with ChromiumSession(configs[3]|{'profile_directory':str(tmp_path/'other-profile')}) as resumed:
        resumed.navigate(TARGET)
        assert browser_session.read_navigation_batch(resumed.batch_directory)=={'count':1}
    assert dispatches[-1]==due


def test_m2_cdn_window_allows_a_full_reference_set_and_records_quota_waits(tmp_path,monkeypatch):
    from visual_style_agent.domain import BrowserPacing
    from pydantic import ValidationError

    assert BrowserPacing().cdn_per_ten_minutes==360 and BrowserPacing().cdn_seconds==4 and BrowserPacing().cdn_concurrency==2
    with pytest.raises(ValidationError):BrowserPacing(cdn_per_ten_minutes=361)
    assert (BrowserPacing().navigation_min_seconds,BrowserPacing().navigation_seconds)==(45,60)
    with pytest.raises(ValidationError):BrowserPacing(navigation_min_seconds=44.9)
    with pytest.raises(ValidationError):BrowserPacing(navigation_min_seconds=61)
    assert BrowserPacing().batch_rest_seconds==180 and BrowserPacing().cdn_min_seconds==1.5
    with pytest.raises(ValidationError):BrowserPacing(batch_rest_seconds=179.9)
    with pytest.raises(ValidationError):BrowserPacing(cdn_min_seconds=4.1)
    clock=[1000.0];waits=[]
    monkeypatch.setattr(browser_session.time,'time',lambda:clock[0])
    session=ChromiumSession(options(tmp_path)|{'pacing':{'cdn_per_ten_minutes':3}})
    bounds=[]
    session.random=SimpleNamespace(uniform=lambda low,high:bounds.append((low,high)) or 2.75)
    session.check_risk=lambda:None
    session.wait_until=lambda due:(waits.append(due),clock.__setitem__(0,max(clock[0],due)))
    with CollectionMetrics(tmp_path/'assets').attempt() as metrics:
        session.metrics=metrics
        for _ in range(3):session.before_media_request()
        assert not metrics.data.get('budget_waits')
        session.before_media_request()
        assert metrics.data['budget_waits']==[{'at':1005.5,'retry_at':1600.0,'kind':'cdn'}] and clock[0]==1600
        assert bounds==[(1.5,4)]*4
        assert [row['sampled_interval_seconds'] for row in metrics.data['cdn']['pacing']]==[2.75]*4
    # 305 张参考图（上一轮真实七商品档的 CDN 请求数）在默认窗口内不再触发等待。
    session=ChromiumSession(options(tmp_path/'full'))
    session.check_risk=lambda:None
    session.wait_until=lambda due:clock.__setitem__(0,max(clock[0],due))
    with CollectionMetrics(tmp_path/'full-assets').attempt() as metrics:
        session.metrics=metrics
        for _ in range(305):session.before_media_request()
        assert not metrics.data.get('budget_waits')


def test_rolling_budget_preserves_live_legacy_buckets_and_expiry_order(tmp_path,monkeypatch):
    clock=[1000]
    monkeypatch.setattr(browser_session.time,'time',lambda:clock[0])
    session=ChromiumSession(options(tmp_path)|{'collection_dataset_version':1,
        'pacing':{'navigation_per_ten_minutes':3,'navigation_per_hour':4}})
    path=session.account_directory/'activity.json'
    old={'ten_minutes':{'start':999,'count':2},'hour':{'start':900,'count':2}}
    write_json(path,old)
    assert session.charge('navigate')=={'ten_minutes':3,'hour':3}
    with pytest.raises(NeedsInput) as limited:session.charge('navigate')
    assert limited.value.retry_at==1599
    migrated=json.loads(path.read_bytes())
    assert all(migrated[key]==value for key,value in old.items())
    assert migrated['navigation_times']==[1000]

    clock[0]=1599
    assert session.charge('navigate')=={'ten_minutes':2,'hour':4}
    with pytest.raises(NeedsInput) as limited:session.charge('navigate')
    assert limited.value.retry_at==4500
    assert 'ten_minutes' not in json.loads(path.read_bytes())

    clock[0]=4500
    assert session.charge('navigate')=={'ten_minutes':1,'hour':3}
    assert 'hour' not in json.loads(path.read_bytes())


def test_rolling_budget_counts_recent_requests_across_old_bucket_boundary(tmp_path,monkeypatch):
    clock=[1000]
    monkeypatch.setattr(browser_session.time,'time',lambda:clock[0])
    session=ChromiumSession(options(tmp_path)|{'collection_dataset_version':1,
        'pacing':{'navigation_per_ten_minutes':3}})
    session.charge('navigate')
    clock[0]=1599
    for _ in range(2):session.charge('navigate')
    clock[0]=1601
    assert session.charge('navigate')['ten_minutes']==3
    with pytest.raises(NeedsInput) as limited:session.charge('navigate')
    assert limited.value.retry_at==2199


def test_interrupted_long_batch_keeps_its_config_when_another_task_resumes(tmp_path,monkeypatch):
    clock=[1000]
    monkeypatch.setattr(browser_session.time,'time',lambda:clock[0])
    config=options(tmp_path)
    first=ChromiumSession(config|{'pacing':{'batch_rest_seconds':300}})
    second=ChromiumSession(config)
    for _ in range(3):first.reserve_navigation_batch(clock[0])
    clock[0]+=20
    assert second.batch_rest_due()==1320
    assert first.batch_rest_due()==1320


def test_m2_pacing_epoch_preserves_legacy_evidence_and_checks_configured_rest(tmp_path):
    from visual_style_agent.domain import BrowserPacing

    with CollectionMetrics(tmp_path).attempt() as metrics:
        metrics.navigation('navigate',1000,slow=False,interval=60,min_interval=60,batch_position=3)
        pacing=BrowserPacing(batch_rest_seconds=300).model_dump()
        metrics.configure_pacing(pacing)
        metrics.navigation('navigate',1060,slow=False,interval=300,min_interval=300,batch_position=3,sampled_interval=50)
        metrics.data['navigations'][-1]['batch_rest_until']=1365
        metrics.navigation('navigate',1365,slow=False,interval=50,min_interval=45,batch_position=1,sampled_interval=50)
        assert m2_report(metrics.data,mock=False)['checks']['navigation_pacing']
        missing=copy.deepcopy(metrics.data)
        del missing['navigations'][1]['batch_rest_until']
        assert m2_report(missing,mock=False)['checks']['navigation_pacing'] is False
        metrics.data['navigations'][1].update(interval_seconds=180,min_interval_seconds=180)
        assert m2_report(metrics.data,mock=False)['checks']['navigation_pacing'] is False
