import hashlib
import json
from types import SimpleNamespace
from unittest.mock import MagicMock
from urllib.parse import quote

import pytest
from visual_style_agent import browser_session
from visual_style_agent.domain import NeedsInput
from visual_style_agent.platforms import accounts, dom_session, registry
from visual_style_agent.storage import write_json


class Cookies:
    def __init__(self, nick, key='tracknick', domain='.taobao.com'):
        self.cookie = {'name':key,'domain':domain,'value':quote(nick)}

    def cookies(self, urls):
        return [self.cookie]


def setup_account(root, nick):
    config = registry.installed()['taobao'].config
    ident = accounts.register(root, 'taobao', nick)['profile_id']
    directory = accounts.profile(root, 'taobao', ident)
    state = json.loads((directory/'account.json').read_bytes())
    accounts.confirm_identity(directory, config, state, accounts.IdentityProbe(Cookies(nick), config))
    write_json(directory/'account.json', state)
    options = accounts.choose(root, 'taobao', ident)
    return options | registry.installed()['taobao'].stamp


def test_w_a1_same_nick_paths_and_workbench_batch(tmp_path, monkeypatch):
    opts = setup_account(tmp_path, '阿里🧥')
    nick_id = browser_session.detect_identity(Cookies('阿里🧥'))['account_id']
    assert opts['account_id'] == nick_id
    tmall_profile = tmp_path/'dedicated'
    monkeypatch.setenv('VSA_COLLECTOR_PROFILE', str(tmall_profile))
    write_json(tmall_profile/'profile-identity.json', {'last_account_id':nick_id})
    rows = next(p['accounts'] for p in accounts.accounts(tmp_path) if p['id']=='taobao')
    assert rows[0]['shared_with_tmall']
    tmall = browser_session.ChromiumSession(opts | {'profile_directory':str(tmall_profile),'workbench_live':True})
    for name in ('VSA_TAOBAO_LIVE_ENABLED','VSA_TMALL_LIVE_ENABLED'):
        monkeypatch.setenv(name,'1')
    monkeypatch.setattr(dom_session,'missing_evidence',lambda *args, **kwargs:[])
    monkeypatch.setattr(dom_session,'sync_playwright',MagicMock())
    with dom_session.ProductSession(opts | {'workbench_live':True}) as taobao:
        assert taobao.account_directory == tmall.account_directory
        assert taobao.batch_directory == tmall.batch_directory
        taobao.charge('navigate')
        assert len(tmall.navigation_activity()['navigation_times'])==1
        assert taobao.reserve_navigation_batch(1000)==1 and tmall.reserve_navigation_batch(1001)==2
        cli = browser_session.ChromiumSession(opts | {'profile_directory':str(tmall_profile)})
        assert cli.reserve_navigation_batch(1002)==3
        assert taobao.batch_rest_due() == tmall.batch_rest_due() == cli.batch_rest_due()
        taobao.check_risk=lambda:None
        taobao.before_media_request()
        assert json.loads((tmall.account_directory/'cdn.json').read_bytes())['count']==1


def test_w_a2_a3_mutual_lock_pause_and_original_product_review(tmp_path,monkeypatch):
    opts=setup_account(tmp_path,'shared')
    monkeypatch.setenv('VSA_TMALL_LIVE_ENABLED','1')
    monkeypatch.setenv('VSA_TAOBAO_LIVE_ENABLED','1')
    monkeypatch.setattr(dom_session,'missing_evidence',lambda *args, **kwargs:[])
    monkeypatch.setattr(dom_session,'sync_playwright',MagicMock())
    tmall_opts={'account_id':opts['account_id'],'session_directory':opts['session_directory'],
                'profile_directory':str(tmp_path/'tmall-profile'),'headless':True}
    target='https://item.taobao.com/item.htm?id=11'
    with dom_session.ProductSession(opts) as taobao:
        with pytest.raises(NeedsInput) as busy:
            with browser_session.ChromiumSession(tmall_opts):pass
        assert busy.value.reason=='resource_busy'
    with browser_session.ChromiumSession(tmall_opts):
        with pytest.raises(NeedsInput) as busy:
            with dom_session.ProductSession(opts):pass
        assert busy.value.reason=='resource_busy'
    with dom_session.ProductSession(opts) as taobao:
        taobao.target_url=target
        with pytest.raises(NeedsInput):taobao.pause('platform_restricted')
    with pytest.raises(NeedsInput) as paused:
        with browser_session.ChromiumSession(tmall_opts):pass
    assert paused.value.reason=='platform_restricted'
    with dom_session.ProductSession(opts | {'manual_product_recheck':True}) as taobao:
        taobao.wait_until=lambda due:None
        taobao.check_risk=lambda:None
        taobao.page=SimpleNamespace(url=target)
        with pytest.raises(NeedsInput):taobao.confirm_access(target+'9')
        taobao.confirm_access(target)
    assert accounts.session_report(opts)['status']=='authenticated'
    assert browser_session.session_status(tmall_opts).get('reason') is None
    with browser_session.ChromiumSession(tmall_opts,allow_login=True):pass


def test_w_a4_independent_identity(tmp_path):
    a,b=(setup_account(tmp_path,nick) for nick in ('甲','乙'))
    assert browser_session.account_store(a)!=browser_session.account_store(b)
    jd=registry.bundled()['jd'].config
    assert accounts.observed_identity(Cookies('京东','pin','.jd.com'),jd)=='jd:'+hashlib.sha256('京东'.encode()).hexdigest()[:24]
    vip=accounts.IdentityProbe(MagicMock(),registry.bundled()['vip'].config)
    rule=vip.rule
    vip.observe(SimpleNamespace(url='https://'+rule['host']+rule['path'],status=200,json=lambda:{'data':{rule['field']:'123'}}))
    assert vip.current()=='vip:'+hashlib.sha256(b'123').hexdigest()[:24]


@pytest.mark.parametrize('old_status',['ready','needs_login'])
def test_w_a5_migration_proves_previous_identity(tmp_path,old_status,monkeypatch):
    config=registry.bundled()['taobao'].config
    ident=accounts.register(tmp_path,'taobao','采集')['profile_id']
    directory=accounts.profile(tmp_path,'taobao',ident)
    old='taobao:'+hashlib.sha256('原昵称'.encode()).hexdigest()[:24]
    write_json(directory/'account.json',{'account_id':old,'status':old_status,'label':'采集'})
    write_json(directory/'account-binding.json',{'platform':'taobao','account_id':old})
    old_store=browser_session.account_store({'account_id':old,'session_directory':str(directory.parent)})
    write_json(old_store/'risk.json',{'status':'paused','reason':'platform_restricted','verification_url':'https://item.taobao.com/item.htm?id=12'})
    import time
    now=time.time()
    write_json(old_store/'activity.json',{'navigation_times':[now], 'next_navigation_at':now+45})
    write_json(old_store/'cdn.json',{'start':now,'count':3,'next_at':now+2})
    old_manifest=next((registry.ROOT/'releases/taobao').glob('*/platform.json'))
    previous=registry.read_package(old_manifest.parent)
    monkeypatch.setenv('VSA_TAOBAO_LIVE_ENABLED','1')
    monkeypatch.setattr(dom_session,'missing_evidence',lambda *args,**kwargs:[])
    with pytest.raises(NeedsInput) as stale:
        with dom_session.ProductSession(previous.stamp | {'account_id':old,'profile_directory':str(directory),
                                                       'session_directory':str(directory.parent)}):pass
    assert stale.value.reason=='login'
    with pytest.raises(NeedsInput):accounts.choose(tmp_path,'taobao',ident)
    state=json.loads((directory/'account.json').read_bytes())
    assert state['status']=='needs_verification'
    for nick,expected in [('另一个账号','needs_verification'),('原昵称','ready')]:
        accounts.confirm_identity(directory,config,state,accounts.IdentityProbe(Cookies(nick),config))
        assert state['status']==expected
    assert (old_store/'risk.json').exists()
    write_json(directory/'account.json',state)
    chosen=accounts.choose(tmp_path,'taobao',ident)
    shared=browser_session.account_store(chosen)
    assert json.loads((shared/'cdn.json').read_bytes())['count']==3
    assert json.loads((shared/'activity.json').read_bytes())['navigation_times']==[now]
    assert accounts.session_report(chosen)['status']=='authenticated'
    assert json.loads((browser_session.account_store(chosen)/'risk.json').read_bytes())['status']=='paused'
