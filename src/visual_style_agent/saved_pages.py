"""采集方案 2：从人工保存的天猫商品页离线取证。

人用日常 Chrome 打开商品页、滚到底，再用「另存为 → 网页，单个文件（.mhtml）」保存。本模块只读这个保存件：
主文档和页面资源都从 MHTML 里取，其余任何请求一律拦截，整个过程不访问平台、不使用账号 Cookie。
得到的页面快照与在线采集用同一段页面脚本（SNAPSHOT_JS）生成，再交给同一个 parse_snapshot 解析，
因此后续的归档、交接（collection-handoff.json）、蒸馏和验收都不需要区分采集方式。
"""
from __future__ import annotations

import email
import email.policy
import json
from pathlib import Path
from urllib.parse import urlsplit

from .domain import AgentError, NeedsInput

MAX_SAVED_PAGE_BYTES = 300_000_000
MAX_RESPONSE_SIDECAR_BYTES = 20_000_000


def read_mhtml(path: Path) -> dict:
    """解析 Chrome 保存的 MHTML：返回原始页面地址、主文档和按原地址索引的资源。"""
    path = Path(path)
    if not path.is_file():
        raise AgentError(f'保存件不存在：{path}')
    if path.stat().st_size > MAX_SAVED_PAGE_BYTES:
        raise AgentError('保存件超过 300 MB，请只保存单个商品页')
    message = email.message_from_bytes(path.read_bytes(), policy=email.policy.compat32)
    if not message.is_multipart() or message.get_content_type() != 'multipart/related':
        raise AgentError('请用 Chrome「网页，单个文件」保存为 .mhtml；当前文件不是 MHTML 保存件')
    page_url = message.get('Snapshot-Content-Location')
    document = None
    resources = {}
    for part in message.walk():
        if part.is_multipart():
            continue
        location = part.get('Content-Location')
        body = part.get_payload(decode=True) or b''
        kind = part.get_content_type()
        if document is None and kind == 'text/html':
            document = {'url': location, 'body': body, 'charset': part.get_content_charset() or 'utf-8'}
            continue
        if location and location not in resources:
            resources[location] = {'content_type': kind, 'body': body}
    if document is None:
        raise AgentError('保存件里没有页面主文档')
    page_url = page_url or document['url']
    if not page_url or urlsplit(page_url).scheme != 'https':
        raise AgentError('保存件缺少原始页面地址')
    return {'url': page_url, 'document': document, 'resources': resources}


def offline_snapshot(saved: dict, *, dataset: bool = False, timeout: float = 30) -> dict:
    """在断网的临时浏览器里打开保存件，运行与在线采集相同的页面脚本。"""
    from playwright.sync_api import Error, sync_playwright
    from .tmall_browser import DATASET_SNAPSHOT_JS, SNAPSHOT_JS

    page_url = saved['url']
    document = saved['document']
    resources = saved['resources']
    blocked = []

    def route(request_route):
        url = request_route.request.url
        if url == page_url:
            return request_route.fulfill(status=200, body=document['body'],
                                         headers={'content-type': f"text/html; charset={document['charset']}"})
        hit = resources.get(url)
        if hit is not None:
            return request_route.fulfill(status=200, body=hit['body'], headers={'content-type': hit['content_type']})
        # 保存件里没有的资源一律不取：离线解析不能触达平台或 CDN。
        blocked.append(url)
        return request_route.abort()

    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel='chrome', headless=True)
            try:
                # 全新临时上下文：不加载任何登录态，也不开放 Service Worker。
                context = browser.new_context(locale='zh-CN', viewport={'width': 1280, 'height': 900},
                                              service_workers='block')
                context.route('**/*', route)
                page = context.new_page()
                page.set_default_timeout(timeout * 1000)
                page.goto(page_url, wait_until='load')
                snapshot = page.evaluate(DATASET_SNAPSHOT_JS if dataset else SNAPSHOT_JS)
            finally:
                browser.close()
    except Error as error:
        raise NeedsInput('saved_page_unreadable', '保存件无法在离线浏览器中打开') from error
    snapshot['blocked_requests'] = len(blocked)
    return snapshot


def saved_responses(path: Path | None, ident: str) -> list:
    """可选的接口数据旁路文件（由保存扩展导出，内容为页面已收到的详情接口响应字符串数组）。"""
    if path is None:
        return []
    from .tmall_browser import response_product

    path = Path(path)
    if path.stat().st_size > MAX_RESPONSE_SIDECAR_BYTES:
        raise AgentError('接口数据文件过大')
    rows = json.loads(path.read_bytes())
    if not isinstance(rows, list) or any(not isinstance(row, str) for row in rows):
        raise AgentError('接口数据文件应为响应字符串数组')
    result = []
    for row in rows:
        value = response_product(row.encode(), ident)
        if value and value not in result:
            result.append(value)
    return result


def completeness(snapshot: dict) -> list[str]:
    """给出需要重新保存的原因；空列表表示这一页可以进入归档。"""
    reasons = []
    roles = [row.get('role') for row in snapshot.get('images', [])]
    if 'main' not in roles and 'gallery' not in roles:
        reasons.append('没有读到主图区，请确认保存的是商品详情页')
    if 'detail' not in roles:
        reasons.append('没有读到详情图，请把页面滚动到最底部、等图片加载完再保存')
    if not snapshot.get('product_title'):
        reasons.append('没有读到商品标题')
    if snapshot.get('login_prompt') or snapshot.get('login_frame'):
        reasons.append('保存时页面处于登录或验证状态，请处理后重新保存')
    return reasons


def sidecar(path: Path) -> Path | None:
    """「保存给 Agent」扩展把接口数据存成同名的 .responses.json，放在保存件旁边时自动使用。"""
    path = Path(path)
    candidate = path.with_name(path.stem + '.responses.json')
    return candidate if candidate.is_file() else None


def saved_product(path: Path, *, responses: Path | None = None, dataset: bool = False,
                  allow_unknown_category: bool = True) -> dict:
    """读取一个商品保存件，返回与在线采集一致的商品证据，以及保存质量检查结果。"""
    from .tmall import product_link
    from .tmall_browser import parse_snapshot

    saved = read_mhtml(path)
    link = product_link(saved['url'])
    if not link:
        raise AgentError('保存件不是天猫商品详情页（detail.tmall.com/item.htm）')
    snapshot = offline_snapshot(saved, dataset=dataset)
    reasons = completeness(snapshot)
    product = None
    if not reasons:
        product = parse_snapshot(saved['url'], snapshot, saved_responses(responses, link['product_id']),
                                 allow_unknown_category=allow_unknown_category,
                                 variant_catalogue_sources=[] if dataset else None)
    images = snapshot.get('images', [])
    stored = {url for url in saved['resources']}
    return {'product_id': link['product_id'], 'canonical_url': link['canonical_url'], 'saved_file': str(Path(path).resolve()),
            'title': snapshot.get('product_title'), 'passed': not reasons, 'reasons': reasons,
            'image_counts': {role: sum(1 for row in images if row.get('role') == role) for role in ('main', 'gallery', 'detail')},
            'images_in_saved_file': sum(1 for row in images if row.get('url') in stored),
            'blocked_requests': snapshot['blocked_requests'], 'product': product}
