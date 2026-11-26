"""Real Chromium, synthetic in-memory DOM and local CDP only. No platform requests."""
import json
import shutil
import subprocess
import time
import urllib.request
from pathlib import Path

import pytest
from playwright.sync_api import sync_playwright

from visual_style_agent.browser_session import ChromiumSession
from visual_style_agent.tmall_browser import SNAPSHOT_JS,parse_snapshot

CHROME='/Applications/Google Chrome.app/Contents/MacOS/Google Chrome'
CHROME=CHROME if Path(CHROME).exists() else shutil.which('google-chrome')
pytestmark=pytest.mark.skipif(not CHROME,reason='Installed Chromium/Chrome is required for native browser verification')


def test_sales_labels_are_read_from_the_same_visible_product_card():
    from visual_style_agent.tmall_discovery import LISTING_JS,merge_candidates,ranked_catalog

    with sync_playwright() as playwright:
        browser=playwright.chromium.launch(channel='chrome',headless=True)
        try:
            page=browser.new_page()
            page.route('**/*',lambda route:route.abort())
            page.set_content('''<section>
              <article><a href="https://detail.tmall.com/item.htm?id=101">夹克</a><span>月销 20</span></article>
              <article><div><a href="https://detail.tmall.com/item.htm?id=102">大衣</a></div><span>月销 1.2万</span></article>
              <article><a href="https://detail.tmall.com/item.htm?id=103">衬衫</a><span hidden>月销 99万</span></article>
              <article><a href="https://detail.tmall.com/item.htm?id=104">长裤</a><span>月销 10</span><span>已售 65</span></article>
              <span>月销 40万</span></section>''')
            found={}
            merge_candidates(found,page.evaluate(LISTING_JS)['links'],'https://detail.tmall.com/item.htm?id=100',5)
            ordered,scope=ranked_catalog(list(found.values()))
            assert scope=='observed_sales_partial'
        finally:browser.close()


def test_image_only_card_links_take_title_and_sales_from_the_card_and_find_next_page():
    from visual_style_agent.tmall_discovery import LISTING_JS,merge_candidates

    with sync_playwright() as playwright:
        browser=playwright.chromium.launch(channel='chrome',headless=True)
        try:
            page=browser.new_page()
            page.route('**/*',lambda route:route.abort())
            page.set_content('''<section>
              <div class="item"><div class="pic"><a href="https://detail.tmall.com/item.htm?id=101"><img alt="商品图片" width="10" height="10"></a></div>
                <div class="info"><p>三条纹连帽运动外套</p><p>¥599</p><p>已售 300</p></div></div>
              <div class="item"><div class="pic"><a href="https://detail.tmall.com/item.htm?id=102"><img alt="商品图片" width="10" height="10"></a></div>
                <div class="info"><a href="https://detail.tmall.com/item.htm?id=102">休闲长裤</a><p>月销 1.2万</p></div></div>
              </section><div class="pagination"><a class="J_SearchAsync next" href="https://adidas.tmall.com/category.htm?pageNo=2">&gt;</a></div>''')
            listing=page.evaluate(LISTING_JS)
            found={}
            merge_candidates(found,listing['links'],'https://detail.tmall.com/item.htm?id=100',5)
            assert {ident:(row['title'],row['sales']['count']) for ident,row in found.items()}=={
                '101':('三条纹连帽运动外套',300),'102':('休闲长裤',12000)}
            assert [row['url'] for row in listing['next']]==['https://adidas.tmall.com/category.htm?pageNo=2']
        finally:browser.close()


@pytest.mark.parametrize('covered',[False,True])
def test_m2_native_link_hit_test_records_verified_click_or_blocks_overlay(tmp_path,covered):
    from visual_style_agent.collection_metrics import CollectionMetrics
    from visual_style_agent.domain import NeedsInput
    from test_playwright_collection import options

    destination='https://fixture.tmall.com/category.htm'
    with sync_playwright() as playwright:
        browser=playwright.chromium.launch(channel='chrome',headless=True)
        try:
            page=browser.new_page()
            page.route('**/*',lambda route:route.abort())
            page.set_content(f'<a href="{destination}" style="display:block;width:180px;height:36px" target="_self">示例链接</a>'
                '<script>window.activations=0;document.querySelector("a").onclick=e=>{e.preventDefault();window.activations++}</script>'
                +('<div style="position:fixed;inset:0;z-index:9"></div>' if covered else ''))
            session=ChromiumSession(options(tmp_path))
            session.page=page
            with CollectionMetrics(tmp_path/'assets').attempt() as metrics:
                session.metrics=metrics
                if covered:
                    with pytest.raises(NeedsInput,match='blocked'):session.follow_link(page.locator('a'),destination)
                else:session.follow_link(page.locator('a'),destination)
                assert page.evaluate('window.activations')==(0 if covered else 1)
                row=metrics.data['clicks'][0]
                assert row['status']==('blocked' if covered else 'clicked')
                assert row['dispatched'] is not covered and row['verified'] is not covered
                assert row['duration_ms']>=0 and row['x_ratio']==(None if covered else .5)
        finally:browser.close()


def test_dynamic_controls_wait_for_content_on_the_same_page(tmp_path):
    from playwright.sync_api import TimeoutError
    from test_playwright_collection import options
    from visual_style_agent.tmall_discovery import CATALOG_READY_JS,LISTING_JS

    with sync_playwright() as playwright:
        browser=playwright.chromium.launch(channel='chrome',headless=True)
        try:
            page=browser.new_page()
            page.route('**/*',lambda route:route.abort())
            page.set_content('''<button id="open">Open</button>
                <button id="hover" hidden>Options</button><button id="hold" hidden>Load</button>
                <a href="https://detail.tmall.com/item.htm">Invalid card</a>
                <a id="result" href="https://detail.tmall.com/item.htm?id=101" hidden></a><script>
                window.activations = 0;
                const open = document.querySelector('#open'), hover = document.querySelector('#hover');
                const hold = document.querySelector('#hold'), result = document.querySelector('#result');
                open.onclick = () => { window.activations++; setTimeout(() => hover.hidden = false, 20); };
                hover.onmouseenter = () => { hold.hidden = false; };
                let pressed;
                hold.onmousedown = () => { pressed = performance.now(); };
                hold.onmouseup = () => {
                    if (performance.now() - pressed >= 40) setTimeout(() => {
                        result.textContent = 'fixture item 101'; result.hidden = false;
                    }, 30);
                };
                </script>''')
            session=ChromiumSession(options(tmp_path));session.page=page
            assert not page.evaluate(CATALOG_READY_JS)
            session.activate_control(page.locator('#open'),ready=page.locator('#hover'))
            session.activate_control(page.locator('#hover'),action='hover',ready=page.locator('#hold'))
            session.activate_control(page.locator('#hold'),action='hold',hold_ms=75,ready=page.locator('#result'))
            page.wait_for_function(CATALOG_READY_JS,timeout=1000)
            assert [row['text'] for row in page.evaluate(LISTING_JS)['links']]==['fixture item 101']
            assert page.evaluate('window.activations')==1
            with pytest.raises(TimeoutError):
                session.activate_control(page.locator('#open'),ready=page.locator('#missing'),timeout=100)
            assert page.evaluate('window.activations')==2
        finally:browser.close()


def test_native_recovery_reuses_the_page_response_without_requesting_again(tmp_path,monkeypatch):
    from test_playwright_collection import options
    from visual_style_agent.storage import write_json
    from visual_style_agent.tmall import product_link

    target='https://detail.tmall.com/item.htm?id=100'
    endpoint='https://detail.tmall.com/h5/mtop.taobao.pcdetail.data.get/1.0/'
    visited=[]
    with sync_playwright() as playwright:
        browser=playwright.chromium.launch(channel='chrome',headless=True)
        try:
            page=browser.new_page()
            html=f'''<div id="J_SiteNavLogin"><a href="/my_itaobao">Fixture User</a></div>
                <main id="page-content-area"><h1 class="mainTitle--fixture">Fixture 穆勒拖鞋</h1>
                <div class="generalParamsInfoItem--fixture"><span class="generalParamsInfoItemTitle--fixture">品牌</span><span class="generalParamsInfoItemSubTitle--fixture">Fixture</span></div>
                <img class="mainPic--fixture" data-src="https://img.alicdn.com/main.png"><img class="descV8-fixture" data-src="https://img.alicdn.com/detail.png"></main>
                <script>fetch({json.dumps(endpoint)}).then(result=>result.json()).then(()=>window.fixtureReady=true)</script>'''
            def route_request(route):
                url=route.request.url
                if url==target:
                    visited.append(url);route.fulfill(body=html,content_type='text/html; charset=utf-8')
                elif url==endpoint:
                    visited.append(url);route.fulfill(json={'data':{'item':{'itemId':'100','categoryId':'501'}}})
                else:route.abort()
            page.route('**/*',route_request)
            session=ChromiumSession(options(tmp_path),allow_login=True)
            session.page=page;session.owned_pages=[page]
            session.recovery_response_page=page;session.recovery_target=product_link(target)
            page.context.on('response',session.observe_response)
            monkeypatch.setattr(session,'save',lambda authenticated:None)
            risk=session.account_directory/'risk.json'
            write_json(risk,{'status':'paused','reason':'platform_restricted','verification_url':target})
            page.goto(target)
            page.wait_for_function('() => window.fixtureReady === true',timeout=1000)
            session.verify_product_access(target)
            assert visited==[target,endpoint]
            assert json.loads(risk.read_bytes())['access_verified'] is True
        finally:browser.close()


def test_m2_native_challenge_and_recovery_use_same_page_without_new_requests(tmp_path,monkeypatch):
    from visual_style_agent import browser_session,notify_desktop
    from visual_style_agent.collection_metrics import CollectionMetrics,m2_report
    from test_playwright_collection import options

    target='https://detail.tmall.com/item.htm?id=100'
    clock=[1000];requests=[]
    monkeypatch.setattr(browser_session.time,'time',lambda:clock[0])
    monkeypatch.setattr(notify_desktop,'desktop_notice',lambda *args,**kwargs:True)
    with sync_playwright() as playwright:
        browser=playwright.chromium.launch(channel='chrome',headless=True)
        try:
            page=browser.new_page()
            def fixture(route):
                requests.append(route.request.url)
                if route.request.url==target:
                    route.fulfill(status=200,content_type='text/html; charset=utf-8',body='<title>安全验证</title><p>请完成下方验证</p>')
                else:route.abort()
            page.route('**/*',fixture)
            page.goto(target)
            assert page.title()=='安全验证'
            session=ChromiumSession(options(tmp_path));session.page=page;session.expected_url=target
            session.save=lambda authenticated:None
            def advance(due):
                if clock[0]==1000:
                    page.set_content('''<title>羽绒服</title><div id="J_SiteNavLogin"><a href="/my_itaobao">账号夹具</a></div>
                    <div id="page-content-area"><span class="mainTitle--fixture">羽绒服</span>
                    <div class="generalParamsInfoItem--x"><div class="generalParamsInfoItemTitle--x">品牌</div><div class="generalParamsInfoItemSubTitle--x">夹具</div></div>
                    <div class="generalParamsInfoItem--x"><div class="generalParamsInfoItemTitle--x">填充物</div><div class="generalParamsInfoItemSubTitle--x">鹅绒</div></div>
                    <img class="mainPic--fixture" data-src="https://img.alicdn.com/test.png"></div>''')
                clock[0]=due
            session.wait_until=advance
            with CollectionMetrics(tmp_path/'assets').attempt() as metrics:
                session.metrics=metrics
                session.check_risk()
                assert session.page is page and not page.is_closed()
                assert requests==[target] and len(page.context.pages)==1
                assert session.verification_recoveries==1
                assert m2_report(metrics.data,mock=False)['checks']['verification_cooldown'] is True
        finally:browser.close()


def test_real_chromium_extracts_both_tmall_parameter_layouts_without_exporting_account_text():
    html='''<div id="J_SiteNavLogin"><a href="https://i.taobao.com/my_itaobao">PRIVATE FIXTURE ACCOUNT</a></div>
<div id="page-content-area"><span class="mainTitle--fixture">雪中飞羽绒服</span>
<div class="emphasisParamsInfoItem--fixture"><div class="emphasisParamsInfoItemTitle--fixture">鹅绒</div><div class="emphasisParamsInfoItemSubTitle--fixture">填充物</div></div>
<div class="generalParamsInfoItem--fixture"><div class="generalParamsInfoItemTitle--fixture">品牌</div><div class="generalParamsInfoItemSubTitle--fixture">SNOW FLYING/雪中飞</div></div>
<img class="mainPic--fixture" src="https://img.alicdn.com/fixture.png"></div>'''
    with sync_playwright() as p:
        browser=p.chromium.launch(channel='chrome',headless=True)
        try:
            page=browser.new_page();page.route('**/*',lambda route:route.abort());page.set_content(html)
            value=page.evaluate(SNAPSHOT_JS)
            assert value['authenticated'] and value['properties']['填充物']=='鹅绒'
            assert value['properties']['品牌']=='SNOW FLYING/雪中飞'
            assert 'PRIVATE FIXTURE ACCOUNT' not in json.dumps(value)
            value['url']='https://detail.tmall.com/item.htm?id=100'
            assert parse_snapshot(value['url'],value)['category']=='羽绒服'
        finally:browser.close()


def test_real_cdp_detach_keeps_external_browser_alive(tmp_path,monkeypatch):
    monkeypatch.setenv('VSA_TMALL_LIVE_ENABLED','1')
    directory=tmp_path/'external-chrome'
    process=subprocess.Popen([CHROME,'--headless=new','--remote-debugging-port=0','--remote-debugging-address=127.0.0.1',
        '--user-data-dir='+str(directory),'--disable-background-networking','--no-first-run','--disable-default-apps','about:blank'],
        stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
    try:
        deadline=time.monotonic()+10;active=directory/'DevToolsActivePort'
        while not active.exists() and time.monotonic()<deadline:
            assert process.poll() is None
            time.sleep(.1)
        assert active.exists()
        port=int(active.read_text().splitlines()[0]);endpoint=f'http://127.0.0.1:{port}'
        with ChromiumSession({'account_id':'fixture','profile_directory':str(tmp_path/'private'),'session_directory':str(tmp_path/'sessions'),'cdp_url':endpoint}) as session:
            session.page.route('**/*',lambda route:route.abort());session.page.set_content('<title>Offline CDP fixture</title>')
            assert session.page.title()=='Offline CDP fixture'
        with urllib.request.urlopen(endpoint+'/json/list',timeout=2) as response:pages=json.load(response)
        assert process.poll() is None and any(p['url']=='about:blank' for p in pages)
        assert not any(p.get('title')=='Offline CDP fixture' for p in pages)
    finally:
        process.terminate()
        try:process.wait(timeout=5)
        except subprocess.TimeoutExpired:process.kill();process.wait(timeout=5)


def test_real_chromium_catalog_excludes_account_actions_and_merges_sku_variants():
    from visual_style_agent.tmall_discovery import LISTING_JS,merge_candidates
    html='''<title>Fixture store</title><a href="https://detail.tmall.com/item.htm?id=101&skuId=1">Fixture down jacket</a>
<a href="https://detail.tmall.com/item.htm?id=101&skuId=2&spm=tracking">Same product</a>
<a href="https://login.taobao.com/member/logout.jhtml">Logout</a><a href="https://cart.taobao.com/">Cart</a>
<a rel="next" href="https://fixture.tmall.com/category.htm?pageNo=2">下一页</a>'''
    with sync_playwright() as p:
        browser=p.chromium.launch(channel='chrome',headless=True)
        try:
            page=browser.new_page();page.route('**/*',lambda route:route.abort());page.set_content(html)
            value=page.evaluate(LISTING_JS);found={}
            merge_candidates(found,value['links'],'https://detail.tmall.com/item.htm?id=100',20)
            assert list(found)==['101'] and len(value['links'])==2
            assert 'logout' not in json.dumps(value['links']).lower() and len(value['next'])==1
        finally:browser.close()


@pytest.mark.parametrize('source_layout',['lazy_url','present_alternate'])
def test_richtext_lazy_attributes_produce_real_detail_urls_without_anchor_or_loading_placeholder(source_layout):
    from visual_style_agent.tmall_browser import PLATFORM_PLACEHOLDER_IMAGE,PLATFORM_NOTICE_IMAGE
    placeholder=f'https://img.alicdn.com/{PLATFORM_PLACEHOLDER_IMAGE}.png'
    real='https://img.alicdn.com/real-detail.jpg'
    if source_layout=='lazy_url':attributes=f'src="{placeholder}" data-ks-lazyload="{real}"'
    else:attributes=f'data-ks-lazyload="{placeholder}" data-src="{real}" src="https://assets.alicdn.com/s.gif"'
    html=f'''<div id="J_SiteNavLogin"><a href="https://i.taobao.com/my_itaobao">PRIVATE ACCOUNT</a></div>
<div id="page-content-area"><span class="mainTitle--fixture">雪中飞羽绒服</span>
<div class="generalParamsInfoItem--x"><span class="generalParamsInfoItemTitle--x">品牌</span><span class="generalParamsInfoItemSubTitle--x">SNOW FLYING/雪中飞</span></div>
<div class="generalParamsInfoItem--x"><span class="generalParamsInfoItemTitle--x">填充物</span><span class="generalParamsInfoItemSubTitle--x">鹅绒</span></div>
<img class="mainPic--x" src="https://img.alicdn.com/main.png">
<div class="descV8-richtext"><img class="desc_anchor lazyload richImg" src="https://assets.alicdn.com/spaceball.gif">
<div><img class="lazyload richtext-lazyload richImg" {attributes}></div></div>
<img class="descV8-singleImage-image" src="https://img.alicdn.com/{PLATFORM_NOTICE_IMAGE}.png"></div>'''
    with sync_playwright() as p:
        browser=p.chromium.launch(channel='chrome',headless=True)
        try:
            page=browser.new_page();page.route('**/*',lambda route:route.abort());page.set_content(html)
            value=page.evaluate(SNAPSHOT_JS);value['url']='https://detail.tmall.com/item.htm?id=100'
            result=parse_snapshot(value['url'],value)
            assert result['unresolved_detail_images']==0 and result['unresolved_detail_evidence']==[]
            assert result['images']==[{'url':'https://img.alicdn.com/main.png','role':'main'},
                {'url':'https://img.alicdn.com/real-detail.jpg','role':'detail'},
                {'url':f'https://img.alicdn.com/{PLATFORM_NOTICE_IMAGE}.png','role':'notice'}]
            assert 'PRIVATE ACCOUNT' not in json.dumps(value)
        finally:browser.close()


@pytest.mark.parametrize('flag,value,item_id,blocked',[
    ('pcIdentityRisk','true','100',True),('pcResistDetail',True,'100',True),
    ('pcIdentityRisk','false','100',False),('pcResistDetail',False,'100',False),
    ('pcIdentityRisk','true','999',False)])
def test_ssr_detail_restriction_pauses_authenticated_account(tmp_path,flag,value,item_id,blocked):
    from visual_style_agent.domain import NeedsInput
    from visual_style_agent.browser_session import session_status
    state={'loaderData':{'home':{'data':{'res':{'item':{'itemId':item_id},'feature':{flag:value}}}}}}
    html='<title>Product detail</title><div id="J_SiteNavLogin"><a href="https://i.taobao.com/my_itaobao">PRIVATE FIXTURE</a></div><script>window.__ICE_APP_CONTEXT__='+json.dumps(state)+'</script>'
    with sync_playwright() as p:
        browser=p.chromium.launch(channel='chrome',headless=True)
        try:
            page=browser.new_page();page.route('**/*',lambda route:route.fulfill(status=200,content_type='text/html',body=html))
            page.goto('https://detail.tmall.com/item.htm?id=100')
            config={'account_id':'fixture','profile_directory':str(tmp_path/'private'),'session_directory':str(tmp_path/'sessions')}
            session=ChromiumSession(config);session.page=page
            if blocked:
                with pytest.raises(NeedsInput,match='restriction') as error:session.check_risk()
                assert error.value.reason=='platform_restricted'
                assert session_status(config)['status']=='access_restricted'
                assert session_status(config)['verification_url']=='https://detail.tmall.com/item.htm?id=100'
                assert 'PRIVATE FIXTURE' not in json.dumps(session_status(config))
            else:session.check_risk()
        finally:browser.close()


def test_inline_restriction_records_safe_excerpt_and_blocks_until_manual_check(tmp_path,monkeypatch):
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from visual_style_agent import browser_session
    from visual_style_agent.domain import NeedsInput
    from visual_style_agent.browser_session import session_status

    due=datetime(2026,11,21,8,tzinfo=ZoneInfo('Asia/Shanghai')).timestamp()
    monkeypatch.setattr(browser_session.time,'time',lambda:due-60)
    monkeypatch.setenv('VSA_TMALL_LIVE_ENABLED','1')
    config={'account_id':'fixture','profile_directory':str(tmp_path/'private'),'session_directory':str(tmp_path/'sessions')}
    with sync_playwright() as playwright:
        browser=playwright.chromium.launch(channel='chrome',headless=True)
        try:
            page=browser.new_page()
            page.route('**/*',lambda route:route.fulfill(status=200,content_type='text/html',body=
                '<meta charset=utf-8><title>Fixture product</title><p>PRIVATE FIXTURE 系统检测到当前访问存在异常。预计 2026-11-21 8 时。</p>'))
            page.goto('https://detail.tmall.com/item.htm?id=100')
            session=ChromiumSession(config);session.page=page
            with pytest.raises(NeedsInput) as limited:session.check_risk()
            assert limited.value.reason=='platform_restricted'
            risk=json.loads((session.account_directory/'risk.json').read_text())
            assert risk['restriction_excerpt']=='系统检测到当前访问存在异常 预计 2026-11-21 8 时'
            assert session_status(config)['restricted_until']==due
            with pytest.raises(NeedsInput,match='stated time'):
                with ChromiumSession(config,allow_login=True):pytest.fail('Expected pause before launch')
            monkeypatch.setattr(browser_session.time,'time',lambda:due+60)
            with pytest.raises(NeedsInput,match='manual access'):
                with ChromiumSession(config):pytest.fail('Expected manual verification requirement')
        finally:browser.close()


def test_challenge_detection_requires_visibility_and_punish_takes_precedence(tmp_path):
    from visual_style_agent.domain import NeedsInput

    config={'account_id':'fixture','profile_directory':str(tmp_path/'private'),'session_directory':str(tmp_path/'sessions'),
        'collection_auth_check':True}
    with sync_playwright() as playwright:
        browser=playwright.chromium.launch(channel='chrome',headless=True)
        try:
            page=browser.new_page()
            page.route('**/*',lambda route:route.fulfill(status=200,content_type='text/html',
                body='<title>Fixture product</title><div id="nc_1_wrapper" hidden>Fixture</div>'))
            session=ChromiumSession(config);session.page=page
            page.goto('https://detail.tmall.com/item.htm?id=100')
            session.check_risk()
            page.locator('#nc_1_wrapper').evaluate('element => {element.hidden=false;}')
            with pytest.raises(NeedsInput) as visible:session.check_risk()
            assert visible.value.reason=='captcha'

            for path in ('punish/index.htm','verify/index.htm','item.htm?id=100&x5sec=fixture'):
                page.goto('https://detail.tmall.com/'+path)
                with pytest.raises(NeedsInput) as stopped:session.check_risk()
                assert stopped.value.reason=='platform_restricted'
        finally:browser.close()


def test_visible_official_detail_challenge_is_classified_as_captcha(tmp_path):
    from visual_style_agent.domain import NeedsInput

    config={'account_id':'fixture','profile_directory':str(tmp_path/'private'),'session_directory':str(tmp_path/'sessions'),
        'collection_auth_check':True}
    challenge='https://h5api.m.tmall.com/h5/mtop.taobao.detail.getdesc/7.0/_____tmd_____/punish?action=captchaclick'
    with sync_playwright() as playwright:
        browser=playwright.chromium.launch(channel='chrome',headless=True)
        try:
            page=browser.new_page()
            page.route('**/*',lambda route:route.fulfill(status=200,content_type='text/html',
                body=f'<title>Fixture product</title><iframe hidden src="{challenge}"></iframe>'
                if route.request.is_navigation_request() and route.request.url.startswith('https://detail.tmall.com')
                else '<title>Fixture</title>'))
            session=ChromiumSession(config);session.page=page
            page.goto('https://detail.tmall.com/item.htm?id=100')
            assert not session.risk_signal()['challenge']
            page.locator('iframe').evaluate('frame => {frame.hidden=false}')
            with pytest.raises(NeedsInput) as visible:session.check_risk()
            assert visible.value.reason=='captcha'
            page.locator('iframe').evaluate("frame => {frame.src=frame.src.replace('h5api.m.tmall.com','untrusted.example')}")
            assert not session.risk_signal()['challenge']
            page.goto('https://passport.taobao.com/iv/normal_validate.htm')
            with pytest.raises(NeedsInput) as passport:session.check_risk()
            assert passport.value.reason=='captcha'
        finally:
            browser.close()
