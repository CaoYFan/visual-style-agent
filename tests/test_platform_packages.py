from pathlib import Path
import shutil

import pytest

from visual_style_agent import browser_session
from visual_style_agent.domain import AgentError
from visual_style_agent.platforms import registry
from visual_style_agent.platforms.accounts import choose,register,profile,observed_identity
from visual_style_agent.storage import write_json


def test_w_p12_standard_and_documented_regions(tmp_path):
    for name,p in registry.bundled().items():
        assert registry.read_package(p.path).config.id==name
    path=tmp_path/'tmall'
    shutil.copytree(registry.bundled()['tmall'].path,path)
    skill=path/'SKILL.md'
    skill.write_text(skill.read_text().replace('`main`','主图'))
    with pytest.raises(AgentError,match='region'):registry.read_package(path)


def test_w_p11_downstream_has_no_platform_selectors():
    for path in registry.ROOT.parent.rglob('*'):
        if registry.ROOT in path.parents or path.suffix not in {'.py','.js'}:continue
        for token in ('alicdn','mainPic--','mtop.taobao','tmall:', 'detail.tmall.com'):
            assert token not in path.read_text(), (path.name,token)


def test_w_p09_w_p25_independent_profiles(tmp_path):
    for platform in ('jd','taobao'):
        ident=register(tmp_path,platform,'A')['profile_id']
        directory=profile(tmp_path,platform,ident)
        account='alibaba-0123456789abcdef' if platform=='taobao' else platform+':fixture'
        write_json(directory/'account.json',{'label':'A','status':'ready','account_id':account})
        assert choose(tmp_path,platform)['account_id']==account
    assert choose(tmp_path,'jd')['profile_directory']!=choose(tmp_path,'taobao')['profile_directory']
    another=register(tmp_path,'jd','B')['profile_id']
    write_json(profile(tmp_path,'jd',another)/'account.json',{'label':'B','status':'paused'})
    assert choose(tmp_path,'jd')['account_id']=='jd:fixture'


def test_w_p26_conflicting_identity():
    class Context:
        def cookies(self,urls):
            return [{'name':key,'domain':'.taobao.com','value':value} for key,value in [('tracknick','Alice'),('_nk_','Bob')]]
    assert browser_session.detect_identity(Context()) is None
    assert observed_identity(Context(),registry.bundled()['taobao'].config) is None


def test_all_new_platforms_inherit_tmall_account_pacing(tmp_path,monkeypatch):
    import time
    from visual_style_agent.collection_metrics import CollectionMetrics
    from visual_style_agent.domain import BrowserPacing
    from visual_style_agent.platforms.dom_session import ProductSession
    from visual_style_agent.platforms.pacing import AccountPacing,effective_pacing
    baseline=BrowserPacing()
    clock=[10000.]
    monkeypatch.setattr(time,'time',lambda:clock[0])
    monkeypatch.setattr(time,'sleep',lambda seconds:clock.__setitem__(0,clock[0]+seconds))
    for platform in ('taobao','vip','jd'):
        pack=registry.installed()[platform]
        assert effective_pacing(pack.config.pacing)==baseline
        session=ProductSession(pack.stamp)
        assert session.before_media_request.__func__ is browser_session.ChromiumSession.before_media_request
        assert session.before_collection_navigation.__func__ is browser_session.ChromiumSession.before_collection_navigation
        session.account_directory=tmp_path/platform
        session.batch_directory=session.account_directory/'batches'
        session.check_risk=lambda:None
        with CollectionMetrics(tmp_path/platform,1).attempt() as metrics:
            session.metrics=metrics
            for i in range(4):
                session.before_collection_navigation('navigate',access_check=True)
                session.finish_navigation_batch()
            visits=metrics.data['navigations']
            assert visits[3]['at']-visits[2]['at']>=baseline.batch_rest_seconds
        assert effective_pacing({},pilot=True).navigation_min_seconds==2*baseline.navigation_min_seconds
    strict=effective_pacing({'navigation_per_hour':12,'cdn_concurrency':1},{'navigation_per_hour':60})
    assert (strict.navigation_per_hour,strict.cdn_concurrency)==(12,1)


def test_new_platform_cooldown_and_sticky_restriction(tmp_path,monkeypatch):
    import json,time
    from types import SimpleNamespace
    from visual_style_agent.domain import NeedsInput
    from visual_style_agent.platforms.dom_session import ProductSession
    pkg=registry.installed()['vip']
    session=ProductSession(pkg.stamp)
    session.directory=tmp_path/'profile'
    session.account_directory=tmp_path/'account'
    write_json(session.directory/'account.json',{'status':'ready','label':'test'})
    url=pkg.config.canonical_url.format(product_id='100-200')
    session.target_url=url
    session.observe_image(SimpleNamespace(url='https://mapi-pc.vip.com/test',status=429,request=SimpleNamespace(resource_type='xhr')))
    with pytest.raises(NeedsInput) as hit:session.pause(session.response_gate)
    assert hit.value.reason=='platform_restricted'
    session.target_url='https://passport.vip.com/login'
    with pytest.raises(NeedsInput) as again:session.pause('login')
    assert again.value.reason=='platform_restricted'
    risk_file=session.account_directory/'risk.json'
    assert json.loads(risk_file.read_bytes())['verification_url']==url
    clock=[1000.]
    monkeypatch.setattr(time,'time',lambda:clock[0])
    monkeypatch.setattr(time,'sleep',lambda delay:clock.__setitem__(0,clock[0]+delay))
    session.check_risk=lambda:None
    session.page=SimpleNamespace(url=url)
    session.confirm_access(url)
    assert clock[0]==1120 and json.loads(risk_file.read_bytes())['access_verified']
