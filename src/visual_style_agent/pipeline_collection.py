"""Freeze and verify the complete ordered collection at the Worker boundary."""
from .platforms.contract import provenance, validate_product
import json
from collections import Counter
from pathlib import Path

from .collection_design import freeze_collection
from .domain import AgentError, NeedsInput
from .image_sets import GALLERY_ROLES, batch_split
from .storage import atomic_write, canonical, digest, file_hash


def freeze_file(path, value):
    data = canonical(value).encode()
    if path.exists():
        if path.read_bytes() != data:
            raise AgentError(f'冻结的 {path.name} 与本次输入不符')
    else:
        atomic_write(path, data)
    return {'path':str(path.resolve()), 'sha256':file_hash(path)}


def read_receipt(receipt):
    path = Path(receipt['path'])
    if not path.is_file() or file_hash(path) != receipt['sha256']:
        raise AgentError(f'{path.name} 交接哈希不一致')
    return json.loads(path.read_bytes())


def album_sequence(data):
    seed = data['products'][0]['id']
    return [r for r in data['occurrences'] if r['product_id']==seed and r['region'] in ('main','detail')]


def collect_handoff(receipt, directory):
    try:
        return _collect_handoff(receipt,directory)
    except NeedsInput:
        raise
    except (KeyError,ValueError,OSError,AgentError) as exc:
        failed = {'manifest_sha256':receipt['sha256'],'products':[],'occurrences':[],'assets':{},
                  'main_image_count':0,'category_coverage':{},'integrity':{'passed':False,'reasons':[str(exc)]}}
        return freeze_file(directory/'collection-handoff.json',failed | {'collection_sha256':digest(failed)})


def _collect_handoff(receipt, directory):
    manifest = read_receipt({'path':receipt['manifest'], 'sha256':receipt['sha256']})
    if manifest.get('status') != 'collected' or not manifest.get('products'):
        raise AgentError('采集快照未完成')
    root = Path(receipt['manifest']).resolve().parent
    products, occurrences, assets, counts = [], [], {}, Counter()
    archives = {Path(r['manifest']).resolve():r['sha256'] for r in manifest.get('product_archives', [])}
    if (len(archives)!=len(manifest['products']) or
            len({p['id'] for p in manifest['products']})!=len(manifest['products'])):
        raise AgentError('商品相册清单缺失或存在重复商品')
    main_count = 0
    reasons = []
    for index, product in enumerate(manifest['products']):
        primary = Path(product['asset']).resolve()
        source = primary.with_suffix('.source.json')
        if not primary.is_relative_to(root) or not source.resolve().is_relative_to(root):
            raise AgentError('采集快照中的商品路径越界')
        if archives.get(source) != file_hash(source):
            raise AgentError('商品相册快照哈希不一致')
        raw = json.loads(source.read_bytes())
        stamp=provenance(raw)
        if provenance(manifest) and (not stamp or index==0 and stamp!=provenance(manifest)):
            raise AgentError('商品平台包版本与交接清单不符')
        from .category_rules import apparel_family, sports_equipment
        if sports_equipment(product['category'],raw.get('title')):
            reasons.append(f"{product['id']} 为运动器材，超出服装采集范围")
        if raw.get('media_scope') != 'full' or raw.get('excluded_by_image_cap') or raw.get('dom_image_limit_reached'):
            reasons.append(f"{product['id']} 相册采集范围不完整")
        for expected, row in enumerate(raw.get('media_occurrences', []), 1):
            if row['source_order'] != expected:
                raise AgentError(f"{product['id']} 第 {expected} 位缺失或顺序不连续")
        snapshot = freeze_collection(product)
        category = product['category']
        category_basis = 'product_category'
        if category=='unclassified':
            category = apparel_family(raw.get('title','')) or category
            if category!='unclassified':category_basis='inferred_from_product_title'
        products.append(snapshot['product'] | stamp | {'seed':index == 0,'category':category,'category_basis':category_basis, 'snapshot_sha256':snapshot['sha256']})
        images = {a['asset_id']:a for a in snapshot['assets']}
        assets.update({a['sha256']:{k:a[k] for k in ('path','size','sha256')} for a in images.values()})
        counts[category] += len(images)
        rows = [o | {'product_id':product['id'], 'sha256':images[o['asset_id']]['sha256'],
                     'region':'main' if o['source_role'] in GALLERY_ROLES else o['source_role'] if o['source_role'] in {'notice','sku','skc'} else 'detail'}
                for o in snapshot['occurrences']]
        if stamp:
            for row in rows:
                if row['region']=='skc':row['region']='sku'
            validate_product(raw,rows)
        occurrences.extend(rows)
        if index == 0:
            split = batch_split([r for r in rows if r['region'] in ('main','detail')])
            main_count = len(split.get('gallery', []))
            if stamp and raw.get('region_notes',{}).get('detail') and not any(r['region']=='detail' for r in rows):
                main_count=sum(r['region']=='main' for r in rows)
            if not main_count or any(r['region']=='main' for r in split.get('detail', [])):
                reasons.append('种子商品主图区顺序不完整')
            if snapshot['order_basis'] != 'recorded_occurrences' or any(
                    o['order_evidence']=='network_fallback' for o in rows if o['region']=='main'):
                reasons.append('主图顺序依据不足')
    data = provenance(manifest) | {'manifest_sha256':receipt['sha256'], 'products':products, 'occurrences':occurrences,
            'assets':assets, 'main_image_count':main_count, 'category_coverage':dict(counts),
            'coverage_note':'未采集到其他品类' if len(counts)==1 else '',
            'integrity':{'passed':not reasons, 'reasons':reasons}}
    return freeze_file(directory/'collection-handoff.json', data | {'collection_sha256':digest(data)})


def load_collection(receipt, *, verify_images=True):
    data = read_receipt(receipt)
    if digest({k:v for k,v in data.items() if k!='collection_sha256'}) != data['collection_sha256']:
        raise AgentError('采集快照哈希不一致')
    if not data['integrity']['passed']:
        raise AgentError('；'.join(data['integrity']['reasons']))
    if verify_images:
        for sha, asset in data['assets'].items():
            if file_hash(Path(asset['path'])) != sha:
                raise AgentError('采集图片哈希不一致')
    return data
