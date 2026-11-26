import json
from pathlib import Path

from playwright.sync_api import sync_playwright
import pytest
from test_platform_dom_product import picture, raw_snapshot, sample
from visual_style_agent.domain import NeedsInput
from visual_style_agent.platforms import registry


def test_w_v1_w_v2_seed_gallery_and_order(tmp_path):
    adapter, link = sample('vip', tmp_path)
    fixture = adapter.package.path/'fixtures/multi-color'
    with sync_playwright() as driver:
        browser = driver.chromium.launch(channel='chrome')
        page = browser.new_page(offline=True, java_script_enabled=False)
        page.set_content((fixture/'page.html').read_text())
        script = (adapter.package.path/'snapshot.js').read_text()
        raw = page.evaluate(script)
        info = adapter.snapshot(link, raw)
        assert [{'role':r['role'],'url':r['url']} for r in info['images']] == json.loads((fixture/'expected.json').read_bytes())
        assert [r['label'] for r in info['images']] == ['红','红','蓝']
        assert info['skipped'] == ['video_cover']
        assert info['shop_source']=='campaign_name' and info['shop']=='样本冬装专场'
        page.locator('.color-selected').evaluate("el => el.classList.remove('color-selected')")
        with pytest.raises(NeedsInput) as error:
            adapter.snapshot(link, page.evaluate(script))
        assert error.value.reason=='needs_platform_update'
        browser.close()


def test_w_v3_unknown_shop_stays_empty_and_candidates_stay_in_campaign(tmp_path, monkeypatch):
    adapter, link=sample('vip',tmp_path)
    raw=raw_snapshot('vip') | {'shop':'','shop_source':''}
    urls=[f'https://detail.vip.com/detail-{ident}.html' for ident in ('12-33','11-44','11-55')]
    visits=[]
    class Browser:
        def read(self,url):
            visits.append(url)
            return raw | {'brand':'其他品牌' if url==urls[1] else '样本品牌','candidates':urls}
    monkeypatch.setattr(adapter,'collect_info',lambda info,ident,b:adapter.archive(info,ident,picture))
    result=adapter.collect_reference_set(session=Browser())
    assert visits==[link['canonical_url'],*urls[1:]]
    assert result['canonical_ids']==['vip:11-22','vip:11-55']
    proof=json.loads(Path(result['product_archives'][0]['manifest']).read_bytes())
    assert proof['shop']==proof['shop_source']==''
