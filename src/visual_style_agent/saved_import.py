"""风控时的人工兜底：把人手动保存的种子 + 同店 5 款商品页导入成流水线采集任务。

导入时逐个离线解析保存件（浏览器断网、不用采集账号），合格后把保存件与解析结果复制冻结到数据目录。
生成的采集任务 source_mode = "saved_pages"：链接校验与采集都只读冻结的保存件，不打开浏览器、不占账号；
商品图片按原始 CDN 地址无 Cookie 下载原图。采集完成后与在线采集一样交给蒸馏。
"""
import json
import time
from pathlib import Path
from urllib.parse import urlsplit

from .domain import AgentError, BatchItem
from .storage import atomic_write, canonical, digest, file_hash

SAVED_SUFFIXES = {'.mhtml', '.mht', '.html', '.htm'}
MANIFEST = 'saved-import.json'
ADAPTER = 'visual_style_agent.tmall:TmallPlatform'


def saved_files(directory):
    return sorted(p for p in Path(directory).iterdir() if p.is_file() and p.suffix.lower() in SAVED_SUFFIXES)


def shop_key(info):
    """同店判断：优先用店铺地址的域名，读不到时用店铺名。"""
    from .tmall_discovery import public_shop_url
    if info.get('shop_url'):
        try:
            host = urlsplit(public_shop_url(info['shop_url'])).hostname
            if host:
                return host
        except (AgentError, ValueError):
            pass
    return (info.get('shop') or '').strip() or None


def freeze_json(path, value):
    data = canonical(value).encode()
    if path.exists() and path.read_bytes() != data:
        raise AgentError(f'冻结的 {path.name} 与本次导入不符')
    if not path.exists():
        atomic_write(path, data)
    return file_hash(path)


def prepare(root, directory, seed_url, category=None, *, parse=None):
    """解析、校验并冻结一批保存件；任何一件不合格都整批拒绝。返回冻结清单的位置与摘要。"""
    from .production import TMALL_REFERENCE_COUNT
    from .saved_pages import saved_product, sidecar
    from .tmall import product_link

    parse = parse or saved_product
    folder = Path(directory).expanduser()
    if not folder.is_dir():
        raise AgentError(f'找不到保存件文件夹：{directory}')
    try:
        seed_link = product_link(seed_url.strip()) if isinstance(seed_url, str) else None
    except (AgentError, ValueError):
        seed_link = None
    if not seed_link:
        raise AgentError('请输入种子商品的天猫详情页链接。')
    files = saved_files(folder)
    expected = TMALL_REFERENCE_COUNT + 1
    if len(files) != expected:
        raise AgentError(f'文件夹里应有 {expected} 个商品保存件（种子 1 个 + 同店 {TMALL_REFERENCE_COUNT} 个，'
                         f'.mhtml 或 .html），现在是 {len(files)} 个。')
    parsed, problems = [], []
    for path in files:
        try:
            result = parse(path, responses=sidecar(path), dataset=True)
        except (AgentError, OSError, ValueError) as error:
            problems.append(f'{path.name}：{error}')
            continue
        if not result['passed']:
            problems.append(f"{path.name}：{'；'.join(result['reasons'])}")
            continue
        parsed.append((path, result))
    if problems:
        raise AgentError('保存件不合格，请重新保存后再导入。' + ' | '.join(problems))
    ids = [result['product_id'] for _, result in parsed]
    if len(set(ids)) != len(ids):
        raise AgentError('有两个保存件是同一个商品，请换成同店的另一款。')
    seed = next(((path, result) for path, result in parsed if result['product_id'] == seed_link['product_id']), None)
    if seed is None:
        raise AgentError('种子链接对应的商品不在这些保存件里，请确认种子页也已保存。')
    seed_info = seed[1]['product']
    shop = shop_key(seed_info)
    if not shop:
        raise AgentError('种子保存件没有读到店铺，无法核对是否同店，请重新保存种子页。')
    others = [row for row in parsed if row[1]['product_id'] != seed_link['product_id']]
    for path, result in others:
        info = result['product']
        if shop_key(info) != shop or info['brand'] != seed_info['brand']:
            problems.append(f"{path.name}：与种子不是同一店铺（{info.get('shop') or '未读到店铺'}）")
    if problems:
        raise AgentError('导入的商品必须和种子同一店铺。' + ' | '.join(problems))
    category = category.strip() if isinstance(category, str) and category.strip() else None
    ident = digest({'seed': seed_link['canonical_url'], 'category': category,
                    'files': sorted((result['product_id'], file_hash(path)) for path, result in parsed)})[:24]
    target = Path(root) / 'intake' / 'saved-imports' / ident
    target.mkdir(parents=True, exist_ok=True)
    pages = []
    for path, result in [seed, *others]:
        pid = result['product_id']
        frozen = target / (pid + path.suffix.lower())
        sha = file_hash(path)
        if not frozen.exists():
            atomic_write(frozen, path.read_bytes())
        if file_hash(frozen) != sha:
            raise AgentError(f'{path.name} 在导入过程中被改动，请重新导入。')
        info_name = pid + '.info.json'
        pages.append({'product_id': pid, 'url': result['canonical_url'], 'file': frozen.name, 'sha256': sha,
                      'info': info_name, 'info_sha256': freeze_json(target / info_name, result['product']),
                      'title': result['title'], 'source_name': path.name, 'format': result['format'],
                      'image_counts': result['image_counts']})
    manifest = {'version': 1, 'seed_product_id': seed_link['product_id'], 'seed_url': seed_link['canonical_url'],
                'shop': shop, 'brand': seed_info['brand'], 'category': category, 'pages': pages}
    freeze_json(target / MANIFEST, manifest)
    return {'id': ident, 'manifest': str((target / MANIFEST).resolve()), 'seed_url': seed_link['canonical_url'],
            'category': category, 'pages': [{k: p[k] for k in ('product_id', 'title', 'source_name', 'image_counts')} for p in pages]}


def load_manifest(path):
    """采集端读取冻结清单，逐件核对哈希；保存件或解析结果被改动就停下。"""
    path = Path(path).resolve()
    manifest = json.loads(path.read_bytes())
    base = path.parent
    rows = {}
    for page in manifest['pages']:
        for name, sha in ((page['file'], page['sha256']), (page['info'], page['info_sha256'])):
            file = (base / name).resolve()
            if not file.is_relative_to(base) or not file.is_file() or file_hash(file) != sha:
                from .domain import NeedsInput
                raise NeedsInput('needs_evidence', f'保存件已改动（{name}），请重新导入。')
        rows[page['product_id']] = page | {'base': str(base)}
    return manifest, rows


def collection_config(prepared):
    from .production import TMALL_REFERENCE_COUNT, TMALL_REFERENCE_OPTIONS
    options = TMALL_REFERENCE_OPTIONS | {'source_mode': 'saved_pages', 'saved_pages': prepared['manifest'],
        'discovery_scope': 'same_store', 'collection_dataset_version': 1, 'visual_pipeline': 1, 'max_images': 120,
        'discovery_rank': 'random'}
    if prepared['category']:
        options['seed_category'] = prepared['category']
    return {'execution': 'custom', 'collection_only': True, 'collect_full_reference_set': True, 'platform_adapter': ADAPTER,
            'image_adapter': 'disabled', 'reference_count': TMALL_REFERENCE_COUNT, 'platform_options': options,
            'limits': {'image_calls': 0}}


def submit(store, directory, seed_url, category=None, *, parse=None, prepared=None):
    """导入并提交；同一批文件重复导入返回同一个任务。prepared：已在事务外解析冻结的结果。"""
    from .links import Ingress

    prepared = prepared or prepare(store.root, directory, seed_url, category, parse=parse)
    config = collection_config(prepared)
    batch = Ingress(store).submit({'items': [prepared['seed_url']], 'config': config}, 'saved-import-' + prepared['id'])
    item = validate_offline(store, batch)
    row = store.db.execute('SELECT id,status,reason,run_id FROM batch_items WHERE batch_id=? ORDER BY position LIMIT 1',
                           (batch,)).fetchone()
    return {'batch_id': batch, 'item_id': row['id'], 'status': row['status'], 'reason': row['reason'],
            'run_id': row['run_id'], 'import_id': prepared['id'], 'pages': prepared['pages'], 'validated_now': item}


def validate_offline(store, batch):
    """种子链接的校验直接读冻结的解析结果（不打开浏览器），通过后按正常流程归组成采集任务。"""
    from .intake import Intake
    from .links import Ingress
    from .tmall import TmallPlatform

    with store.transaction():
        row = store.db.execute("""SELECT i.id,i.data,i.evidence,c.token FROM batch_items i JOIN link_checks c ON c.item_id=i.id
            WHERE i.batch_id=? AND c.status='pending'""", (batch,)).fetchone()
        if not row:
            return False
        submission = json.loads(store.db.execute('SELECT request FROM batches WHERE id=?', (batch,)).fetchone()[0])
        item = json.loads(row['data'])
        result = TmallPlatform(submission['config']['platform_options']).validate_url(item['value'])
        identity = result.get('identity', {})
        if result['status'] != 'valid' or not all(identity.get(k) for k in ('brand', 'category', 'product_id')):
            raise AgentError('种子保存件校验未通过：' + result.get('reason', 'unknown'))
        store.db.execute("""UPDATE link_checks SET status='valid',finished_at=?,result=?,owner=NULL,lease_until=NULL,
            attempts=attempts+1 WHERE item_id=?""", (time.time(), canonical(result), row['id']))
        for key, value in identity.items():
            if key in {'brand', 'category', 'product_id'} and not item.get(key):
                item[key] = value
        item = BatchItem.model_validate(item).model_dump()
        evidence = json.loads(row['evidence'] or '[]') + [{'source': 'saved_page', 'value': result.get('final_url', item['value'])},
                                                          {'source': 'tmall_platform', 'value': identity}]
        Intake(store).group(row['id'], batch, item, evidence, submission)
        Ingress(store).release_local(batch, submission)
    return True
