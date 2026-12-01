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


def source_text(primary, raw):
    metadata = {k:raw[k] for k in ('title','properties','colors','product_id','shop','brand','category') if k in raw}
    capture = primary.with_suffix('.capture.json')
    if raw.get('page_sha256') and capture.is_file() and file_hash(capture)==raw['page_sha256']:
        page = json.loads(capture.read_bytes()).get('product',{})
        metadata.update({k:page[k] for k in ('title','properties','colors') if page.get(k)})
    variants = raw.get('variants') or {}
    if isinstance(variants,dict):
        rows = variants.get('skus') or []
        metadata['sku_ids'] = sorted({str(row[k]) for row in rows for k in ('sku_id','skc_id') if row.get(k)})
        palette = {r['color'] for r in rows if isinstance(r.get('color'),str)}
        if palette:metadata['colors'] = sorted(palette)
    return metadata


def collection_sources(data, collection):
    if 'manifest' in collection:
        manifest = read_receipt({'path':collection['manifest'],'sha256':data['manifest_sha256']})
        if 'legacy_index' in collection:
            if data.get('legacy_index_sha256')!=collection['legacy_index']['sha256']:
                raise AgentError('历史相册索引与采集快照不一致')
            index=read_receipt(collection['legacy_index'])
            if index['manifest_sha256']!=data['manifest_sha256']:raise AgentError('历史索引的源清单不一致')
            entries=index['product_archives']
        else:entries=manifest['product_archives']
        archives = {Path(r['manifest']).resolve():r['sha256'] for r in entries}
        sources = {}
        for product in manifest['products']:
            primary = Path(product['asset']).resolve()
            source = primary.with_suffix('.source.json')
            raw = read_receipt({'path':str(source),'sha256':archives[source]})
            sources[product['id']] = source_text(primary,raw)
        return sources
    sources = {}
    for p in data['products']:
        # Older handoffs have only the snapshot digest. Reopen the original
        # archive and authenticate source text before using it for exclusion.
        first = next((r for r in data['occurrences'] if r['asset_id']==p['id']+'@1'),None)
        if not first:raise AgentError('历史采集缺少首图凭据，请重新交接采集快照')
        primary = Path(data['assets'][first['sha256']]['path'])
        raw = json.loads(primary.with_suffix('.source.json').read_bytes())
        original = p | {'asset':str(primary),'sha256':first['sha256'],'category':raw['category']}
        if freeze_collection(original)['sha256']!=p['snapshot_sha256']:
            raise AgentError('历史采集的来源文本与冻结凭据不符')
        sources[p['id']] = source_text(primary,raw)
    return sources


def collect_handoff(receipt, directory, *, require_complete=False):
    try:
        frozen = _collect_handoff(receipt,directory,require_complete)
        return frozen | {'manifest':str(Path(receipt['manifest']).resolve())}
    except NeedsInput:
        raise
    except (KeyError,ValueError,OSError,AgentError) as exc:
        if require_complete:raise AgentError(str(exc)) from exc
        failed = {'manifest_sha256':receipt['sha256'],'products':[],'occurrences':[],'assets':{},
                  'main_image_count':0,'category_coverage':{},'integrity':{'passed':False,'reasons':[str(exc)]}}
        return freeze_file(directory/'collection-handoff.json',failed | {'collection_sha256':digest(failed)})


def _collect_handoff(receipt, directory, require_complete):
    manifest = read_receipt({'path':receipt['manifest'], 'sha256':receipt['sha256']})
    if manifest.get('status') != 'collected' or not manifest.get('products'):
        raise AgentError('采集快照未完成')
    root = Path(receipt['manifest']).resolve().parent
    products, occurrences, assets, counts = [], [], {}, Counter()
    legacy_index=None
    replay=None
    entries=manifest.get('product_archives',[])
    if ('product_archives' not in manifest and not provenance(manifest) and not manifest.get('collection_dataset_version')
            and (root.parent/'summary.json').is_file()):
        from .legacy_album import recover_index
        recovered=recover_index(manifest,root)
        legacy_index=freeze_file(directory/'legacy-album-index.json',recovered | {'manifest_sha256':receipt['sha256']})
        entries=recovered['product_archives']
        if recovered['seed_occurrences']:
            replay={'receipt':legacy_index,'occurrences':recovered['seed_occurrences']}
    archives = {Path(r['manifest']).resolve():r['sha256'] for r in entries}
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
        snapshot = freeze_collection(product,replay=replay if index==0 else None)
        category = product['category']
        category_basis = 'product_category'
        if category=='unclassified':
            category = apparel_family(raw.get('title','')) or category
            if category!='unclassified':category_basis='inferred_from_product_title'
        products.append(snapshot['product'] | stamp | ({'source_kind':raw['source_kind']} if raw.get('source_kind') else {}) | {'seed':index == 0,'category':category,'category_basis':category_basis, 'snapshot_sha256':snapshot['sha256']})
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
            if snapshot['order_basis'] not in {'recorded_occurrences','replayed_dom','saved_dom','saved_dom_generic'} or any(
                    o['order_evidence']=='network_fallback' for o in rows if o['region']=='main'):
                reasons.append('主图顺序依据不足')
    if require_complete and reasons:raise AgentError('；'.join(reasons))
    data = provenance(manifest) | {'manifest_sha256':receipt['sha256'], 'products':products, 'occurrences':occurrences,
            'assets':assets, 'main_image_count':main_count, 'category_coverage':dict(counts),
            'coverage_note':'未采集到其他品类' if len(counts)==1 else '',
            'integrity':{'passed':not reasons, 'reasons':reasons}}
    if legacy_index:data['legacy_index_sha256']=legacy_index['sha256']
    frozen=freeze_file(directory/'collection-handoff.json', data | {'collection_sha256':digest(data)})
    return frozen | {'legacy_index':legacy_index} if legacy_index else frozen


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
