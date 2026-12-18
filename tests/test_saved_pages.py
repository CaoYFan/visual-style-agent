"""采集方案 2：人工保存的商品页（MHTML）离线取证。浏览器全程断网，只从保存件取页面与资源。"""
import base64
import json
from email.mime.base import MIMEBase
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from io import BytesIO

import pytest
from PIL import Image

from visual_style_agent.cli import main
from visual_style_agent.domain import AgentError
from visual_style_agent.saved_pages import completeness, read_mhtml, saved_product

PAGE = 'https://detail.tmall.com/item.htm?id=1104300945757'
CDN = 'https://img.alicdn.com/imgextra/i1/2200000000/'


def png():
    out = BytesIO()
    Image.new('RGB', (8, 8), (200, 40, 40)).save(out, 'PNG')
    return out.getvalue()


def page_html(*, detail=True, title='Fixture 连帽夹克'):
    rich = f'<div class="descV8-richtext"><img class="richImg" src="{CDN}O1CN01detail1.jpg"></div>' if detail else ''
    return f"""<html><head><title>{title}-tmall.com天猫</title>
<script src="https://g.alicdn.com/app/index.js"></script></head><body>
<div id="page-content-area">
  <h1 class="mainTitle--a1">{title}</h1>
  <a href="https://fixture.tmall.com/"><span title="Fixture官方旗舰店">Fixture官方旗舰店</span></a>
  <img class="mainPic--m1" src="{CDN}O1CN01main.jpg">
  <img class="thumbnailPic--t1" src="{CDN}O1CN01thumb1.jpg">
  <img class="thumbnailPic--t1" src="{CDN}O1CN01thumb2.jpg">
  <div class="generalParamsInfoItem--g1"><span class="generalParamsInfoItemTitle--x">品牌</span><span class="generalParamsInfoItemSubTitle--y">Fixture</span></div>
  <div class="generalParamsInfoItem--g1"><span class="generalParamsInfoItemTitle--x">品类</span><span class="generalParamsInfoItemSubTitle--y">外套</span></div>
  {rich}
</div></body></html>"""


def mhtml(path, html, *, url=PAGE, saved=('O1CN01main.jpg', 'O1CN01thumb1.jpg', 'O1CN01detail1.jpg')):
    root = MIMEMultipart('related', type='text/html')
    root['Snapshot-Content-Location'] = url
    doc = MIMEText(html, 'html', 'utf-8')
    doc['Content-Location'] = url
    root.attach(doc)
    for name in saved:
        part = MIMEBase('image', 'png')
        part.set_payload(base64.b64encode(png()).decode())
        part['Content-Transfer-Encoding'] = 'base64'
        part['Content-Location'] = CDN + name
        root.attach(part)
    path.write_bytes(root.as_bytes())
    return path


def test_read_mhtml_keeps_original_page_and_resource_urls(tmp_path):
    saved = read_mhtml(mhtml(tmp_path / 'item.mhtml', page_html()))
    assert saved['url'] == PAGE
    assert set(saved['resources']) == {CDN + n for n in ('O1CN01main.jpg', 'O1CN01thumb1.jpg', 'O1CN01detail1.jpg')}
    assert b'mainTitle--a1' in saved['document']['body']


def test_saved_page_parses_offline_like_live_collector(tmp_path):
    result = saved_product(mhtml(tmp_path / 'item.mhtml', page_html()))
    assert result['passed'] and result['reasons'] == []
    product = result['product']
    assert (product['id'], product['brand'], product['category']) == ('1104300945757', 'Fixture', '外套')
    assert product['source_url'] == PAGE and product['shop'] == 'Fixture官方旗舰店'
    assert result['image_counts'] == {'main': 1, 'gallery': 2, 'detail': 1}
    assert [row['role'] for row in product['media_occurrences']] == ['main', 'gallery', 'gallery', 'detail']
    # 未保存的缩略图和外部脚本都被拦截，没有任何请求离开本机。
    assert result['images_in_saved_file'] == 3 and result['blocked_requests'] >= 2


def test_missing_detail_images_asks_for_a_new_save(tmp_path):
    result = saved_product(mhtml(tmp_path / 'item.mhtml', page_html(detail=False)))
    assert not result['passed'] and result['product'] is None
    assert any('滚动到最底部' in reason for reason in result['reasons'])


def test_completeness_flags_login_state():
    snapshot = {'images': [{'role': 'main'}, {'role': 'detail'}], 'product_title': 't', 'login_prompt': True}
    assert completeness(snapshot) == ['保存时页面处于登录或验证状态，请处理后重新保存']


def test_rejects_non_mhtml_and_non_tmall_pages(tmp_path):
    plain = tmp_path / 'page.html'
    plain.write_text(page_html())
    with pytest.raises(AgentError, match='网页，单个文件'):
        read_mhtml(plain)
    other = mhtml(tmp_path / 'other.mhtml', page_html(), url='https://item.jd.com/1.html')
    with pytest.raises(AgentError, match='detail.tmall.com'):
        saved_product(other)


def test_cli_reports_result_and_exit_code(tmp_path, capsys):
    good = mhtml(tmp_path / 'good.mhtml', page_html())
    assert main(['saved-page', str(good)]) == 0
    assert json.loads(capsys.readouterr().out)['product']['brand'] == 'Fixture'
    bad = mhtml(tmp_path / 'bad.mhtml', page_html(detail=False))
    assert main(['saved-page', str(bad)]) == 3
    assert json.loads(capsys.readouterr().out)['passed'] is False


def test_cli_uses_extension_sidecar_next_to_saved_page(tmp_path, capsys):
    from visual_style_agent.saved_pages import sidecar
    good = mhtml(tmp_path / 'tmall-item-1.mhtml', page_html())
    assert sidecar(good) is None
    ident = PAGE.split('id=')[1].split('&')[0]
    body = {'data': {'item': {'itemId': ident, 'title': 'Fixture 连帽夹克'}, 'props': {'groupProps': [{'基本信息': [{'品牌': 'Other'}]}]}}}
    (tmp_path / 'tmall-item-1.responses.json').write_text(json.dumps([json.dumps(body)]))
    assert sidecar(good) == tmp_path / 'tmall-item-1.responses.json'
    # 扩展导出的接口数据被读到：品牌与页面不一致时拒绝，而不是静默忽略。
    assert main(['saved-page', str(good)]) == 2
    assert 'disagree' in capsys.readouterr().err


def test_save_extension_stays_read_only():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1] / 'extensions' / 'save-for-agent'
    manifest = json.loads((root / 'manifest.json').read_text())
    assert manifest['manifest_version'] == 3
    assert set(manifest['permissions']) == {'activeTab', 'pageCapture', 'downloads', 'scripting', 'storage'}
    assert 'host_permissions' not in manifest and 'content_scripts' not in manifest
    assert manifest['optional_host_permissions'] == ['https://detail.tmall.com/*']
    source = '\n'.join(p.read_text() for p in root.glob('*.js'))
    for forbidden in ('webRequest', 'chrome.debugger', 'chrome.cookies', 'XMLHttpRequest()', 'sendBeacon', 'WebSocket'):
        assert forbidden not in source


def html_save(directory, *, unknown_detail=False):
    """模拟 Chrome「网页，全部」：已加载图片改写成本地 _files 路径，原 CDN 地址只剩在 data-src 和服务端数据里。"""
    files = './item_files/'
    ssr = json.dumps({'loaderData': {'home': {'data': {'res': {'item': {
        'itemId': '1104300945757', 'title': 'Fixture 连帽夹克',
        'images': [CDN + 'O1CN01main.jpg', CDN + 'O1CN01thumb1.jpg']}}}}}})
    extra = f'<img class="descV8-singleImage-image" src="{files}O1CN01lost.jpg">' if unknown_detail else ''
    html = page_html().replace(f'src="{CDN}O1CN01main.jpg"', f'src="{files}O1CN01main.jpg_q50.jpg_.webp"') \
        .replace(f'src="{CDN}O1CN01thumb1.jpg"', f'src="{files}O1CN01thumb1.jpg_760x760q30.jpg_.webp"') \
        .replace(f'src="{CDN}O1CN01detail1.jpg"', f'data-src="{CDN}O1CN01detail1.jpg" src="{files}s.gif"') \
        .replace('</body>', extra + '<script>!(function () {var a = window.__ICE_APP_CONTEXT__ || {};var b = ' + ssr +
                 ';window.__ICE_APP_CONTEXT__=b;})();</script></body>')
    html = f'<!DOCTYPE html>\n<!-- saved from url=({len(PAGE)}){PAGE}&spm=x -->\n' + html
    page = directory / 'item.html'
    page.write_text(html, encoding='utf-8')
    (directory / 'item_files').mkdir()
    (directory / 'item_files' / 'O1CN01main.jpg_q50.jpg_.webp').write_bytes(png())
    return page


def test_html_save_maps_local_images_back_to_cdn(tmp_path):
    from visual_style_agent.saved_pages import read_saved
    saved = read_saved(html_save(tmp_path))
    assert saved['format'] == 'html' and saved['url'].startswith(PAGE)
    assert saved['unresolved_local_images'] == 0 and saved['resource_folder']
    body = saved['document']['body'].decode()
    assert f'src="{CDN}O1CN01main.jpg"' in body and 'item_files/O1CN01thumb1' not in body
    assert set(saved['resources']) == {CDN + 'O1CN01main.jpg'}
    result = saved_product(tmp_path / 'item.html')
    assert result['passed'] and result['format'] == 'html'
    product = result['product']
    assert (product['id'], product['brand'], product['category']) == ('1104300945757', 'Fixture', '外套')
    assert product['identity_source'] == 'tmall_response_and_dom'  # 服务端渲染数据当作接口证据
    assert result['image_counts'] == {'main': 1, 'gallery': 2, 'detail': 1}
    assert [row['source_url'] for row in product['media_occurrences'] if row['role'] == 'detail'] == [CDN + 'O1CN01detail1.jpg']


def test_html_save_counts_product_images_it_cannot_map(tmp_path):
    from visual_style_agent.saved_pages import read_saved
    assert read_saved(html_save(tmp_path, unknown_detail=True))['unresolved_local_images'] == 1
