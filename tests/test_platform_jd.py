import json
from pathlib import Path
from types import SimpleNamespace

from playwright.sync_api import sync_playwright
import pytest

from test_platform_dom_product import picture, sample
from visual_style_agent.domain import NeedsInput
from visual_style_agent.platforms import registry
from visual_style_agent.platforms.admission import missing_evidence
from visual_style_agent.platforms.dom_session import ProductSession
from visual_style_agent.storage import write_json


def test_w_j1_j2_j3_dom_order_store_and_archive(tmp_path):
    adapter, link = sample('jd',tmp_path)
    assert adapter.package.config.adapter==adapter.package.spec=='visual_style_agent.platforms.jd.adapter:JDPlatform'
    fixture=adapter.package.path/'fixtures/offline-apparel'
    with sync_playwright() as driver:
        browser=driver.chromium.launch(channel='chrome')
        page=browser.new_page(offline=True,java_script_enabled=False)
        page.set_content((fixture/'page.html').read_text())
        script=(adapter.package.path/'snapshot.js').read_text()
        info=adapter.snapshot(link,page.evaluate(script,adapter.package.config.media))
        assert [{'url':r['url'],'role':r['role']} for r in info['images']]==json.loads((fixture/'expected.json').read_bytes())
        assert info['skipped']==[{'role':'video_cover','position':2,'order_evidence':'dom_order'}]
        assert all(r['order_evidence']=='dom_position' for r in info['images'] if r['role']=='detail')
        assert info['colors']==['红','蓝'] and info['shop']=='冬装京东自营店' and info['store_type']=='direct'
        assert info['candidates']==['https://item.jd.com/12.html']
        adapter.archive(info,'seed',picture)
        proof=json.loads((tmp_path/'11.source.json').read_bytes())
        assert proof['media_occurrences'][0]['original_evidence']=='original_unverified'
        assert len(proof['media_occurrences'])==7
        assert proof['variants']['skus'][0]['sku_id']=='111'
        page.locator('#shop-name').evaluate("""el => el.innerHTML='<a>商家甲</a><span class="shop-type">第三方</span>'""")
        third=adapter.snapshot(link,page.evaluate(script,adapter.package.config.media))
        assert third['store_type']=='third_party' and third['shop']=='商家甲'
        page.locator('#parameter-brand').evaluate("el => el.remove()")
        with pytest.raises(NeedsInput, match='品牌待确认'):adapter.snapshot(link,page.evaluate(script,adapter.package.config.media))
        browser.close()


def test_w_j4_original_requires_matching_observed_zoom(tmp_path):
    adapter,link=sample('jd',tmp_path)
    cdn='https://img10.360buyimg.com/'
    thumb,zoom=cdn+'n5/s54x54_jfs/x.jpg',cdn+'n0/jfs/x.jpg'
    row={'role':'main','url':thumb,'order_evidence':'dom_order','zoom_url':zoom}
    def read(changes):
        raw={'brand':'样本','title':'羊毛衫','category':'毛衣','images':[row|changes]}
        return adapter.snapshot(link,raw)['images'][0]
    assert read({})['download_url']==thumb
    for larger, candidate, expected, evidence in [(True,zoom,zoom,'page_zoom'),(False,zoom,thumb,'original_unverified'),
            (True,zoom.replace('x.jpg','y.jpg'),thumb,'original_unverified'),
            (True,'https://outside.invalid/n0/jfs/x.jpg',thumb,'original_unverified')]:
        actual=read({'zoom_larger':larger,'zoom_url':candidate})
        assert (actual['download_url'],actual['original_evidence'])==(expected,evidence)
    assert '真实页面勘察' in missing_evidence(adapter.package)


def test_w_j5_challenge_login_and_rate_limit_stop_at_first_page(tmp_path):
    package=registry.bundled()['jd']
    target='https://item.jd.com/11.html'
    with sync_playwright() as driver:
        browser=driver.chromium.launch(channel='chrome')
        for url,html,reason in [(target,'<p>访问频繁</p>','platform_restricted'),
               (target,'<button class="JDJRV-slide-btn">验证</button>','platform_restricted'),
               ('https://passport.jd.com/login','登录','login')]:
            session=ProductSession(package.stamp|{'account_id':'jd:sample'})
            session.account_directory=tmp_path/reason
            session.directory=tmp_path/'profile'
            write_json(session.directory/'account.json', {'label':'样本','status':'ready'})
            session.target_url=target
            page=browser.new_page()
            visits=[]
            def local(route):
                visits.append(route.request.url)
                route.fulfill(content_type='text/html; charset=utf-8',body=html)
            page.route('**/*',local)
            page.goto(url)
            session.page=page
            session.probe=SimpleNamespace(current=lambda:'jd:sample')
            with pytest.raises(NeedsInput) as exc:session.check_risk()
            assert exc.value.reason==reason and visits==[url]
            risk=json.loads((session.account_directory/'risk.json').read_bytes())
            assert risk['status']=='paused' and risk['verification_url']==target
            page.close()
        browser.close()
