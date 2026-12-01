import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from playwright.sync_api import sync_playwright

from test_playwright_collection import fake_driver, options
from visual_style_agent import browser_session
from visual_style_agent.collection_metrics import CollectionMetrics
from visual_style_agent.domain import NeedsInput
from visual_style_agent.storage import write_json
from visual_style_agent.workbench_collection import inspect, operation_history
from visual_style_agent.workbench_collection import row_for
from test_saved_pages import task


URL='https://detail.tmall.com/item.htm?id=100'


def test_first_login_merges_activity_and_enforces_previous_deadline(tmp_path,monkeypatch):
    now=[1000.]
    monkeypatch.setattr(browser_session.time,'time',lambda:now[0])
    monkeypatch.setattr(browser_session.time,'sleep',lambda s:now.__setitem__(0,now[0]+s))
    monkeypatch.setenv('VSA_TMALL_LIVE_ENABLED','1')
    fake_driver(monkeypatch)
    opts=options(tmp_path)|{'account_id':None,'workbench_live':True}
    identity=browser_session.account_identity('fixture')
    account=browser_session.account_store(opts|identity)
    write_json(account/'activity.json',{'navigation_times':[950,1000],'last_navigation':950,'next_navigation_at':1051})
    with browser_session.ChromiumSession(opts) as session:
        session.navigate_for_access(URL)
        source=session.account_directory/'activity.json'
        assert source.exists()
        now[0]+=27;session.bind_identity(identity)
        assert not source.exists()
        merged=session.navigation_activity()
        assert merged['navigation_times']==[950,1000] and merged['next_navigation_at']==1060
        session.page.reload=lambda **kwargs:SimpleNamespace(status=200)
        session.navigate_for_access(URL,reload=True)
        assert session.navigation_activity()['navigation_times']==[950,1000,1060]
        assert session.navigation_activity()['recent_navigations'][-1]['gap_seconds']==60
        assert session.pacing.navigation_per_ten_minutes==30 and session.pacing.navigation_per_hour==60
        assert session.pacing.batch_rest_seconds==180


def test_batch_migration_is_byte_preserving_and_idempotent(tmp_path,monkeypatch):
    opts=options(tmp_path)|{'workbench_live':True}
    session=browser_session.ChromiumSession(opts)
    old=browser_session.navigation_batch_root()/session.batch_directory.name/'batch.json'
    old.parent.mkdir(parents=True)
    original=b'{ "count": 2 }\n'
    old.write_bytes(original)
    monkeypatch.setenv('VSA_TMALL_LIVE_ENABLED','1')
    fake_driver(monkeypatch)
    for _ in range(2):
        with browser_session.ChromiumSession(opts) as session:
            assert (session.batch_directory/'batch.json').read_bytes()==original
            assert session.batch_directory.is_relative_to(Path(opts['session_directory']))
    assert old.with_suffix('.json.migrated').read_bytes()==original and not old.exists()


@pytest.mark.parametrize(('overlay','reason'),[
    ('<div id="baxia-dialog-fixture"></div>','captcha'),
    ('<dialog open>请登录账号</dialog>','login'),
    ('<div role="dialog">优惠活动</div>','page_obstructed'),
    ('','page_abnormal')])
def test_obstruction_has_evidence_and_zero_dispatch(tmp_path,overlay,reason):
    with sync_playwright() as playwright:
        chrome=playwright.chromium.launch(channel='chrome',headless=True)
        page=chrome.new_page()
        page.set_content('<style>dialog,div{position:fixed;inset:0;margin:0;width:100%;height:100%}</style>'+
            ('<a href="'+URL+'">下一页</a>' if overlay else '')+overlay)
        requests=[];page.on('request',lambda req:requests.append(req.url))
        session=browser_session.ChromiumSession(options(tmp_path)|{'asset_directory':str(tmp_path/'evidence')})
        session.page=page
        with CollectionMetrics(tmp_path).attempt() as metrics:
            session.metrics=metrics
            with pytest.raises(NeedsInput) as stopped:session.follow_link(page.locator('a'),URL)
            assert stopped.value.reason==reason
            assert not session.navigation_activity().get('navigation_times') and not metrics.data['navigations']
            assert not browser_session.read_navigation_batch(session.batch_directory)
            assert metrics.data['clicks'][0]['dispatched'] is False
        evidence=json.loads((tmp_path/'evidence/obstruction.json').read_bytes())
        assert Path(evidence['screenshot']).read_bytes().startswith(b'\x89PNG')
        assert 'risk_signal' in evidence and bool(evidence['element'])==bool(overlay)
        assert requests==[]
        chrome.close()


@pytest.mark.parametrize(('field','value','trigger'),[('pcIdentityRisk',True,'identity_risk'),('pcResistDetail','true','identity_risk'),
    ('restriction_excerpt','访问过于频繁','restriction_text'),('http_status',429,'http_status')])
def test_risk_snapshot_and_last_ten(tmp_path,field,value,trigger):
    session=browser_session.ChromiumSession(options(tmp_path)|{'asset_directory':str(tmp_path/'evidence')})
    session.page=SimpleNamespace(url=URL,screenshot=lambda path,**_:Path(path).write_bytes(b'PNG'))
    signal={'url':URL,'title':'商品详情',field:value}
    if trigger=='http_status':session.response_risk='platform_restricted';session.http_status=429
    if trigger=='restriction_text':signal.update(blocked=True,restriction_time='预计 2026-12-01 10 时')
    if trigger=='identity_risk':signal['detail_restricted']=True
    state={}
    for n in range(12):
        session.navigation_url=URL;session.note_navigation(state,'navigate',1000+n*60);state['last_navigation']=1000+n*60
    write_json(session.account_directory/'activity.json',state)
    with pytest.raises(NeedsInput) as error:session.enforce_access(signal)
    assert error.value.reason=='platform_restricted'
    risk=json.loads((session.account_directory/'risk.json').read_bytes())
    assert risk['trigger']==trigger
    if field=='restriction_excerpt':assert value in risk[field]
    else:assert risk[field]==value
    assert risk['url']==URL and Path(risk['screenshot']).is_file() and risk['title']=='商品详情'
    assert len(risk['recent_navigations'])==10 and all(r['gap_seconds']==60 for r in risk['recent_navigations'])
    if trigger=='restriction_text':assert risk['restricted_until']==1796090400


def test_continue_on_open_page_does_not_navigate(task,tmp_path,monkeypatch):
    service,item=task
    identity=browser_session.account_identity('fixture')
    page=SimpleNamespace(url=URL)
    session=browser_session.ChromiumSession(options(tmp_path)|identity|{'workbench_live':True})
    session.identity=identity;session.context=SimpleNamespace(cookies=lambda _:[{'name':'tracknick','domain':'.taobao.com','value':'fixture'}])
    session.page=session.borrowed_page=page
    def no_navigation(*args,**kwargs):pytest.fail('unexpected page request')
    session.navigate=session.navigate_for_access=no_navigation
    row=row_for(service.store,item)
    session.check_risk=lambda:session.enforce_access({'url':URL,'detail_restricted':True,'pcIdentityRisk':True})
    with pytest.raises(NeedsInput) as stopped:inspect(service.store,row,session,{'mode':'recheck'},lambda *_:None)
    assert stopped.value.reason=='platform_restricted'
    session.check_risk=lambda:None
    def validate(self,url,*,session,preopened):
        assert preopened and url==URL
        return {'status':'valid','reason':'fixture','identity':{}}
    from visual_style_agent.tmall import TmallPlatform
    monkeypatch.setattr(TmallPlatform,'validate_url',validate)
    assert inspect(service.store,row,session,{'mode':'recheck'},lambda *_:None)['status']=='valid'
    assert not session.navigation_activity().get('navigation_times')


def test_legacy_click_receipt_is_not_a_visit(task):
    service,item=task
    from datetime import datetime
    at=datetime.fromisoformat('2026-11-30T18:11:54.633+08:00').timestamp()
    run='run-test'
    metrics=service.store.root/'jobs'/run/'assets'/'collection-metrics.json'
    write_json(metrics,{'navigations':[{'at':at-181.165,'kind':'navigate'},{'at':at,'kind':'click'},
        {'at':at+282.172,'kind':'navigate'}],'clicks':[{'navigation_index':2,'dispatched':False,'status':'blocked'}]})
    events=operation_history(service.store,dict(row_for(service.store,item))|{'run_id':run})
    attempted=next(e for e in events if e['at']==at)
    assert attempted['group']=='internal' and attempted['kind']=='not_dispatched'
    visits=[e for e in events if e['group']=='navigation']
    assert len(visits)==2 and visits[-1]['gap_seconds']==463.337



def test_same_account_on_two_device_roots_has_independent_standard_limits(tmp_path,monkeypatch):
    monkeypatch.setenv('VSA_TMALL_LIVE_ENABLED','1')
    fake_driver(monkeypatch)
    identity=browser_session.account_identity('fixture')
    ledgers=[]
    for name in ('device-a','device-b'):
        opts=options(tmp_path/name)|{'account_id':None,'workbench_live':True}
        with browser_session.ChromiumSession(opts) as session:
            session.bind_identity(identity)
            assert not session.navigation_activity().get('navigation_times')
            session.navigate_for_access(URL)
            assert len(session.navigation_activity()['navigation_times'])==1
            assert (session.pacing.navigation_per_ten_minutes,session.pacing.navigation_per_hour,session.pacing.batch_rest_seconds)==(30,60,180)
            ledgers.append(session.account_directory/'activity.json')
    assert ledgers[0]!=ledgers[1] and all(path.is_file() for path in ledgers)
