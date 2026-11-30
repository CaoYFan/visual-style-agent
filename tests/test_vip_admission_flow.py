"""Pilot checks use isolated indexes. No fixture can register production evidence."""
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

from playwright.sync_api import sync_playwright
import pytest

from test_platform_dom_product import picture, raw_snapshot
from visual_style_agent.domain import AgentError, NeedsInput
from visual_style_agent.platforms import admission, admission_records as evidence, admission_review as ui
from visual_style_agent.platforms import offline_regression, pilot_acceptance as pilots, registry, survey
from visual_style_agent.platforms.dom_session import ProductSession
from visual_style_agent.storage import digest, file_hash, write_json

PROJECT = Path(__file__).resolve().parents[1]


@pytest.fixture
def package(tmp_path,monkeypatch):
    vip = registry.installed()['vip']
    monkeypatch.setattr(admission,'ROOT',tmp_path/'platforms')
    return vip


def put_offline(package):
    root = evidence.directory(package)
    log = b'2 passed'
    sha = hashlib.sha256(log).hexdigest()
    (root/'logs').mkdir(parents=True)
    (root/'logs'/(sha+'.log')).write_bytes(log)
    row = {'platform':'tmall','git_commit':offline_regression.head(),'tmall_package_sha256':registry.installed()['tmall'].sha256,
           'test_log_sha256':sha,'passed':True,'fp5_byte_equal':True}
    evidence.put(package,'tmall_offline_regression','baseline',row)
    return row


def test_vt01_03_07_17(package, tmp_path):
    row = put_offline(package)
    assert '天猫真实回归' not in admission.missing_evidence(package,pilot=True)
    assert '天猫真实回归' in admission.missing_evidence(package)
    for field in ('git_commit','tmall_package_sha256','test_log_sha256'):
        evidence.put(package,'tmall_offline_regression','baseline',row | {field:'0'*64})
        assert '天猫真实回归' in admission.missing_evidence(package,pilot=True)
    evidence.put(package,'tmall_offline_regression','baseline',row)
    taobao=registry.installed()['taobao']
    put_offline(taobao)
    assert {'天猫真实回归','阿里账号实页核对'}<=set(admission.missing_evidence(taobao,pilot=True))
    observation = package.stamp | {'status':'observed','store':'123','category':'外套','is_mock':False,
        'category_source':'page_breadcrumb','breadcrumb':['外套'],'category_evidence':{'breadcrumb':['外套']}}
    for i in range(10):
        evidence.put(package,'survey',str(i),observation | {'product_id':str(i)})
    assert '真实页面勘察' in admission.missing_evidence(package,pilot=True)
    evidence.put(package,'survey','0',observation | {'product_id':'0','store':'234','category':'鞋','breadcrumb':['鞋'],'category_evidence':{'breadcrumb':['鞋']}})
    root=evidence.directory(package)
    evidence.put(package,'fixtures','f',package.stamp | {'order_reviewed':True,'is_mock':False,'reviewer':'fixture'})
    write_json(root/'review.json',evidence.index(root) | {'reviewer':'fixture'})
    assert not admission.missing_evidence(package,pilot=True)
    from visual_style_agent.service import Service,ServiceError
    service=Service(tmp_path/'service')
    try:
        with pytest.raises(ServiceError,match='三套真实采集') as blocked:
            service.write('/v1/workbench/collections',{'url':package.config.canonical_url.format(product_id='11-22')},'pilot')
        assert blocked.value.status==503
    finally:
        service.close()


def survey_fixture(package,tmp_path,monkeypatch,*,recheck=False,blocked=False,category='外套'):
    url=package.config.canonical_url.format(product_id='11-202')
    fixture=(package.path/'fixtures/multi-color/page.html').read_text()
    fixture=fixture.replace('样本外套','样本商品')+f'<div id="J_detail_crumbs"><a>首页</a><a>{category}</a></div><form>COOKIE-PRIVATE user_id=private</form>'
    with sync_playwright() as driver:
        browser=driver.chromium.launch(channel='chrome')
        page=browser.new_page()
        page.route('**/*',lambda route:route.fulfill(body=fixture,content_type='text/html') if route.request.url==url else route.abort())
        page.goto(url)
        raw=page.evaluate((package.path/'snapshot.js').read_text(),package.config.media | {'survey':True})
        browser.close()
    class Session:
        def __init__(self,opts,*,mode):
            assert mode==('survey_recheck' if recheck else 'survey') and opts['seed_url']==url
        def __enter__(self):return self
        def __exit__(self,*args):pass
        def read(self,address):
            assert address==url
            return raw
        def confirm_access(self,address):
            assert recheck and address==url
            if blocked:
                raise NeedsInput('platform_restricted','fixture restriction')
    monkeypatch.setattr(survey,'ProductSession',Session)
    monkeypatch.setattr(survey,'choose',lambda *args:{})
    return survey.observe(tmp_path,'vip',url,recheck=recheck)


def decision(report,approved):
    return {'reviewer':ui.REVIEWER,'job':report['job'],'snapshot_sha256':digest(report),
        'package_sha256':report['platform_package_sha256'],'items':[
        {k:r[k] for k in ('section','id','sha256')} | {'approved':approved,'reason':'fixture feedback'}
        for r in report['items']]}


def isolate_release(package,tmp_path,monkeypatch):
    root=admission.ROOT
    monkeypatch.setattr(registry,'ROOT',root)
    original=registry.installed().copy() if (root/'vip/platform.json').exists() else {'vip':package}
    def installed():
        active=root/'releases/active.json'
        if active.exists():
            sha=json.loads(active.read_bytes())['vip']
            return original | {'vip':registry.read_package(root/'releases/vip'/sha)}
        return original
    monkeypatch.setattr(registry,'installed',installed)
    monkeypatch.setattr(pilots,'installed',installed)


def test_vt05_08_09_15(package,tmp_path,monkeypatch):
    result=survey_fixture(package,tmp_path,monkeypatch)
    assert result['category']=='外套' and result['store']=='11' and result['counts']=={'main':2,'sku':1,'detail':0}
    assert result['video_count']==1
    root=evidence.directory(package)
    ref,row=evidence.records(root,evidence.index(root),'survey')['11-202']
    assert file_hash(root/ref['file'])==ref['sha256'] and row['is_mock'] is False
    html=next((tmp_path/'admission-drafts').rglob('page.html')).read_text()
    assert all(key not in html+json.dumps(row) for key in ('COOKIE-PRIVATE','user_id','<form','<script',str(tmp_path)))
    isolate_release(package,tmp_path,monkeypatch)
    report=ui.snapshot(package,tmp_path)
    good=decision(report,True)
    page=Path(ui.export(package,tmp_path)['page'])
    assert page.is_file() and '__REVIEW_STYLE__' not in page.read_text()
    for invalid in ({'reviewer':''},{'snapshot_sha256':'bad'},{'package_sha256':'bad'}):
        before=file_hash(root/'review.json')
        with pytest.raises(AgentError):
            ui.apply_decision(package,tmp_path,good | invalid,PROJECT)
        assert before==file_hash(root/'review.json')
    ui.apply_decision(package,tmp_path,decision(report,False),PROJECT)
    rejected=next(iter(evidence.records(root,evidence.index(root),'fixtures').values()))[1]
    assert rejected['order_reviewed'] is False and rejected['reason']=='fixture feedback'
    result=ui.apply_decision(package,tmp_path,good,PROJECT)
    fresh=registry.installed()['vip']
    assert result['platform_package_sha256']==fresh.sha256!=package.sha256
    assert (fresh.path/'fixtures/survey-11-202/page.html').read_text()==html
    assert evidence.status(fresh)['products']==1 and '人工审核' not in admission.missing_evidence(fresh,pilot=True)
    other=registry.Package(fresh.path,fresh.config,'a'*64)
    assert evidence.status(other)['products']==0
    assert (root/'review.json').is_file()


def test_vt04_06(package,tmp_path,monkeypatch):
    def unexpected(*args,**kwargs):pytest.fail('unexpected platform access')
    monkeypatch.setattr(survey,'choose',unexpected)
    for url in ('https://m.tb.cn/example','https://item.jd.com/123.html',
                'https://detail.vip.com/detail-11-22.html https://detail.vip.com/detail-11-23.html'):
        with pytest.raises(AgentError):survey.observe(tmp_path,'vip',url)
    with pytest.raises(AgentError):
        ProductSession(package.stamp | {'seed_url':'https://detail.vip.com/detail-11-22.html'},mode='survey').read(
            'https://detail.vip.com/detail-11-23.html')
    base=tmp_path/'vip';profile=base/'profile'
    opts=package.stamp | {'session_directory':str(base),'profile_directory':str(profile),'account_id':'fixture'}
    write_json(profile/'account.json',{'status':'needs_login','label':'private'})
    write_json(profile/'account-binding.json',{'platform':'vip','account_id':'fixture'})
    monkeypatch.setattr('visual_style_agent.platforms.dom_session.sync_playwright',unexpected)
    with pytest.raises(NeedsInput) as err:
        with ProductSession(opts,mode='survey'):pass
    assert err.value.reason=='login'
    write_json(profile/'account.json',{'status':'ready','account_id':'fixture','label':'private'})
    session=ProductSession(opts,mode='survey')
    from visual_style_agent.browser_session import account_store
    write_json(account_store(opts)/'risk.json',{'status':'paused','reason':'platform_restricted'})
    with pytest.raises(NeedsInput) as err:
        with session:pass
    assert err.value.reason=='platform_restricted'
    session.directory=profile;session.account_directory=account_store(opts)
    session.page=SimpleNamespace();session.response_gate='platform_restricted'
    with pytest.raises(NeedsInput):session.check_risk()
    assert json.loads((profile/'account.json').read_bytes())['status']=='paused'
    assert not (evidence.directory(package)/'review.json').exists()


def archive_manifest(package,tmp_path):
    base=tmp_path/'platform-pilots/vip'/package.sha256/'dataset'
    seed=package.config.canonical_url.format(product_id='11-22')
    adapter=package.factory()(package.stamp | {'asset_directory':str(base),'seed_url':seed,'account_id':'test','discovery_count':4})
    urls=[package.config.canonical_url.format(product_id=f'11-{i}') for i in range(23,27)]
    class Browser:
        def read(self,url):
            raw=raw_snapshot('vip')
            raw['images']=[dict(r,url=r['url'].replace('image-',url.rsplit('-',1)[1][:2]+'-')) for r in [*raw['images'][:5],*raw['images'][-3:]]]
            raw['candidates']=urls
            return raw
    adapter.collect_info=lambda info,ident,b:adapter.archive(info,ident,picture)
    adapter.collect_reference_set(session=Browser())
    return base/'reference-set.json',registry.identify(seed)


def test_vt10_11_12(package,tmp_path,monkeypatch):
    manifest,link=archive_manifest(package,tmp_path)
    row=pilots.capture(package,link,manifest)
    assert row['complete'] and not row['order_reviewed']
    with pytest.raises(AgentError):
        pilots.approved_capture(tmp_path,manifest)
    report=ui.snapshot(package,tmp_path)
    isolate_release(package,tmp_path,monkeypatch)
    ui.apply_decision(package,tmp_path,decision(report,True),PROJECT)
    assert pilots.approved_capture(tmp_path,manifest)[1]['complete']
    evidence.put(package,'captures','second',row | {'order_reviewed':True})
    assert evidence.status(package)['reviewed_campaigns']==1
    old=file_hash(manifest)
    frozen=pilots.FrozenPlatform({'reference_manifest':str(manifest),'reference_manifest_sha256':old})
    manifest.write_bytes(manifest.read_bytes()+b'\n')
    with pytest.raises(AgentError):pilots.approved_capture(tmp_path,manifest)
    with pytest.raises(AgentError,match='changed'):frozen.collect('seed')
    doc=json.loads(manifest.read_bytes())
    source=Path(doc['product_archives'][0]['manifest']);proof=json.loads(source.read_bytes())
    for r in proof['media_occurrences']:r['role']='detail'
    write_json(source,proof)
    doc['product_archives'][0]['sha256']=file_hash(source)
    write_json(manifest,doc)
    assert not pilots.capture(package,link,manifest)['complete']


@pytest.mark.parametrize('approve',[True,False])
def test_vt13_14_frozen_skill_and_human_decision(package,tmp_path,monkeypatch,approve):
    from test_workbench_collection import distill_config
    from visual_style_agent import adapters
    from visual_style_agent.domain import AgentConfig
    from visual_style_agent.frozen_platform import FROZEN_ADAPTER, FrozenPlatform
    # Exercise the production request builder, then run the actual graph with its offline Pi provider.
    # Only this test adapter marks the synthetic product pixels as mock.
    manifest,link=archive_manifest(package,tmp_path)
    capture=pilots.capture(package,link,manifest)
    evidence.put(package,'captures',capture['capture_id'],capture | {'order_reviewed':True,'reviewer':ui.REVIEWER})
    monkeypatch.setenv('VSA_RELAY_LIVE_ENABLED','1')
    monkeypatch.setenv('VSA_RELAY_API_KEY','fixture')
    class FrozenFixture(FrozenPlatform):
        def collect(self,ident):
            return super().collect(ident) | {'is_mock':True}
    real_build=pilots.distill_request
    def offline_model(collected,config):
        request=real_build(collected,config)
        production=request['config']
        assert production['platform_adapter']==FROZEN_ADAPTER and production['require_learning_review']
        assert production['platform_options']['reference_manifest_sha256']==file_hash(manifest)
        settings=AgentConfig(limits={"image_calls":0},learning_only=True,learning_images=True,require_learning_review=True,
                             reference_count=production['reference_count'],platform_options=production['platform_options'])
        return request | {'config':settings.model_dump()}
    monkeypatch.setattr(pilots,'distill_request',offline_model)
    monkeypatch.setattr(adapters,'MockPlatform',lambda folder,opts:FrozenFixture(opts))
    monkeypatch.setattr(ProductSession,'__enter__',lambda _:pytest.fail('browser opened for frozen learning'))
    result=pilots.start(tmp_path,PROJECT,manifest,AgentConfig.model_validate(distill_config()))
    assert result['reason']=='learning_review',result.get('waiting')
    report=ui.snapshot(package,tmp_path,result['job'])
    assert len(report['items'])==1 and report['items'][0]['skill_sha256']
    exported=ui.export(package,tmp_path,result['job'])
    page=Path(exported['page']).read_text()
    visible=json.loads(page.split('id="payload">',1)[1].split('</script>',1)[0])
    item=visible['items'][0]
    assert visible['hash']==digest(report) and item['decision'] is None
    assert item['entry']==item['skill']+'SKILL.md' and item['references']==item['skill']+'references/'
    signed=decision(report,approve)
    if approve:
        with pytest.raises(AgentError,match='不允许'):ui.apply_decision(package,tmp_path,signed,PROJECT)
        assert not evidence.records(evidence.directory(package),evidence.index(evidence.directory(package)),'acceptance')
        return
    assert ui.apply_decision(package,tmp_path,signed,PROJECT)['passed'] is approve
    assert ui.apply_decision(package,tmp_path,signed,PROJECT)['passed'] is approve
    records=evidence.records(evidence.directory(package),evidence.index(evidence.directory(package)),'acceptance')
    row=next(iter(records.values()))[1]
    assert row['passed'] is approve and row['run_id']==result['job']
    assert row['skill_sha256']==report['items'][0]['skill_sha256'] and row['is_mock'] is True
    assert '真实 Skill 验收' in admission.missing_evidence(package)


def test_operator_recheck_bound_to_original_and_live_confirmation(package,tmp_path,monkeypatch):
    import time
    original=package.config.canonical_url.format(product_id='11-202')
    session=ProductSession(package.stamp | {'seed_url':original},mode='survey_recheck')
    paused={'status':'paused','reason':'platform_restricted','verification_url':original}
    for mismatch in ({'status':'active'},{'verification_url':original+'9'},{'reason':'login'},
                     {'restricted_until':time.time()+600}):
        with pytest.raises(NeedsInput):
            session.check_pause_record(paused | mismatch)
    session.check_pause_record(paused)
    session.target_url=original
    with pytest.raises(AgentError,match='已执行'):
        session.read(original)
    with pytest.raises(NeedsInput,match='fixture restriction'):
        survey_fixture(package,tmp_path,monkeypatch,recheck=True,blocked=True)
    assert not (evidence.directory(package)/'review.json').exists()
    assert survey_fixture(package,tmp_path,monkeypatch,recheck=True)['status']=='observed'


def test_survey_retains_missing_category_without_admitting_it(package,tmp_path,monkeypatch):
    result=survey_fixture(package,tmp_path,monkeypatch,category='')
    assert result['status']=='missing_category' and result['counts']['main']==2
    assert evidence.status(package)['products']==0
    raw=raw_snapshot('vip') | {'category':'','title':'样本商品'}
    collector=package.factory()(package.stamp | {'asset_directory':str(tmp_path)})
    with pytest.raises(NeedsInput,match='品类待确认'):
        collector.snapshot(registry.identify('https://detail.vip.com/detail-11-202.html'),raw)
