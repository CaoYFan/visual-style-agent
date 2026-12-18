"""采集方案 2：从人工保存的天猫商品页离线取证。

人用日常 Chrome 打开商品页、滚到底，再用「另存为 → 网页，单个文件（.mhtml）」保存。本模块只读这个保存件：
主文档和页面资源都从 MHTML 里取，其余任何请求一律拦截，整个过程不访问平台、不使用账号 Cookie。
得到的页面快照与在线采集用同一段页面脚本（SNAPSHOT_JS）生成，再交给同一个 parse_snapshot 解析，
因此后续的归档、交接（collection-handoff.json）、蒸馏和验收都不需要区分采集方式。
"""
from __future__ import annotations

import email
import email.policy
import html as html_lib
import json
import re
from pathlib import Path
from urllib.parse import unquote, urlsplit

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


SAVED_FROM = re.compile(r'<!--\s*saved from url=\(\d+\)(\S+?)\s*-->')
CDN_URL = re.compile(r'(?:https?:)?//(?:img|gw)\.alicdn\.com/[^"\'\s<>()\\]+')
LOCAL_SRC = re.compile(r'(\s(?:src|data-src|data-ks-lazyload|data-original)=")(\./[^"/]+_files/)([^"]+)(")')
CONTENT_TYPES = {'.jpg': 'image/jpeg', '.jpeg': 'image/jpeg', '.png': 'image/png', '.webp': 'image/webp', '.gif': 'image/gif'}


def media_key(name: str) -> str:
    """图片的稳定文件名：去掉 CDN 缩放／转码后缀，例如 a.jpg_q50.jpg_.webp → a.jpg。"""
    name = unquote(name.split('?', 1)[0].rsplit('/', 1)[-1])
    found = re.match(r'(.+?\.(?:jpe?g|png|webp|gif))(?:_.*)?$', name, re.I)
    return found[1] if found else name


def read_html(path: Path) -> dict:
    """解析 Chrome「网页，全部」或「网页，仅 HTML」保存的 .html。

    这种保存件把已加载的图片改写成本地 `xxx_files/文件名`，丢掉了原始 CDN 地址。页面里仍有未加载图片的
    data-src 和服务端渲染数据（__ICE_APP_CONTEXT__）里的主图地址，按文件名对回 CDN 地址；对不回的图片
    保持原样，解析时会被记为来源不明，而不是猜一个地址。旁边有 `xxx_files` 目录时，图片内容也从目录里取。
    """
    path = Path(path)
    if not path.is_file():
        raise AgentError(f'保存件不存在：{path}')
    if path.stat().st_size > MAX_SAVED_PAGE_BYTES:
        raise AgentError('保存件超过 300 MB，请只保存单个商品页')
    text = path.read_bytes().decode('utf-8', errors='replace')
    found = SAVED_FROM.search(text[:20000])
    if not found:
        raise AgentError('不是 Chrome 保存的网页：缺少「saved from url」原始地址标记')
    page_url = html_lib.unescape(found[1])
    if urlsplit(page_url).scheme != 'https':
        raise AgentError('保存件缺少原始页面地址')
    known = {}
    for raw in CDN_URL.findall(text):
        url = 'https:' + raw if raw.startswith('//') else raw
        url = url.replace('\\u002F', '/')
        known.setdefault(media_key(url), url)
    folder = None
    resources = {}
    unresolved = []

    def rewrite(match):
        nonlocal folder
        prefix, local, name, quote = match.groups()
        folder = folder or path.parent / unquote(local[2:-1])
        key = media_key(name)
        url = known.get(key)
        if url is None:
            tag = match.string[match.string.rfind('<', 0, match.start()):match.string.find('>', match.end()) + 1]
            # 只统计商品自己的主图、缩略图和详情图；推荐位、图标对不回地址不影响归档。
            if re.search(r'class="(?:mainPic--|thumbnailPic--|descV8-)', tag) and not re.search(r'data-(?:src|ks-lazyload)="(?:https?:)?//', tag):
                unresolved.append(name)
            return match.group(0)
        file = folder / unquote(name)
        if file.is_file() and file.stat().st_size < 50_000_000:
            resources.setdefault(url, {'content_type': CONTENT_TYPES.get(Path(key).suffix.lower(), 'application/octet-stream'),
                                       'body': file.read_bytes()})
        return prefix + html_lib.escape(url, quote=True) + quote

    body = LOCAL_SRC.sub(rewrite, text)
    return {'url': page_url, 'document': {'url': page_url, 'body': body.encode('utf-8'), 'charset': 'utf-8'},
            'resources': resources, 'format': 'html', 'unresolved_local_images': len(unresolved),
            'resource_folder': bool(folder and folder.is_dir())}


def read_saved(path: Path) -> dict:
    """按文件内容判断保存格式：MHTML（单个文件）或 HTML（全部／仅 HTML）。"""
    path = Path(path)
    if not path.is_file():
        raise AgentError(f'保存件不存在：{path}')
    with path.open('rb') as handle:
        head = handle.read(4096).lstrip().lower()
    if head.startswith((b'<!doctype', b'<html', b'<!--')):
        return read_html(path)
    return read_mhtml(path) | {'format': 'mhtml'}


def ssr_responses(saved: dict, ident: str) -> list:
    """页面自带的服务端渲染数据与详情接口同构（item、skuBase 等），作为接口证据使用，无需另外抓接口。"""
    from .tmall_browser import response_product
    text = saved['document']['body'].decode(saved['document'].get('charset') or 'utf-8', errors='replace')
    marker = text.find('__ICE_APP_CONTEXT__ || {};var b = ')
    if marker < 0:
        return []
    try:
        value, _ = json.JSONDecoder().raw_decode(text, marker + len('__ICE_APP_CONTEXT__ || {};var b = '))
        res = value['loaderData']['home']['data']['res']
        row = response_product(json.dumps({'data': res}).encode(), ident)
    except (ValueError, KeyError, TypeError):
        return []
    return [row] if row else []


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
            # 双保险：route 之外的连接（预连接、WebSocket、DNS 预取）也一律在本机失败，不会经系统代理出网。
            browser = playwright.chromium.launch(channel='chrome', headless=True, proxy={'server': 'http://127.0.0.1:9'},
                                                 args=['--host-resolver-rules=MAP * ~NOTFOUND',
                                                       '--disable-background-networking', '--no-pings'])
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

    saved = read_saved(path)
    link = product_link(saved['url'])
    if not link:
        raise AgentError('保存件不是天猫商品详情页（detail.tmall.com/item.htm）')
    snapshot = offline_snapshot(saved, dataset=dataset)
    reasons = completeness(snapshot)
    product = None
    if not reasons:
        network = saved_responses(responses, link['product_id']) or ssr_responses(saved, link['product_id'])
        product = parse_snapshot(saved['url'], snapshot, network,
                                 allow_unknown_category=allow_unknown_category,
                                 variant_catalogue_sources=[] if dataset else None)
    images = snapshot.get('images', [])
    stored = {url for url in saved['resources']}
    return {'product_id': link['product_id'], 'canonical_url': link['canonical_url'], 'saved_file': str(Path(path).resolve()),
            'title': snapshot.get('product_title'), 'passed': not reasons, 'reasons': reasons,
            'image_counts': {role: sum(1 for row in images if row.get('role') == role) for role in ('main', 'gallery', 'detail')},
            'images_in_saved_file': sum(1 for row in images if row.get('url') in stored),
            'blocked_requests': snapshot['blocked_requests'], 'format': saved['format'],
            'unresolved_local_images': saved.get('unresolved_local_images', 0), 'product': product}
