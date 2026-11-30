"""Recover an old full Tmall album exclusively from its local acquisition evidence."""
from hashlib import sha256
import json
from pathlib import Path

from .domain import AgentError
from .platforms import registry
from .storage import file_hash


def document(path, inputs):
    content=path.read_bytes()
    inputs.append({'path':str(path),'sha256':sha256(content).hexdigest()})
    return json.loads(content)


def seed_order(raw, root, inputs):
    provenance=document(root.parent/'import-provenance.json',inputs)
    origins=[row for row in provenance if row['product_id']==raw['product_id']]
    if len(origins)!=1:raise AgentError('历史种子缺少唯一的原采集来源')
    origin=Path(origins[0]['source_manifest']).resolve()
    if not origin.is_relative_to(root.parent.parent) or origin.name!=raw['product_id']+'.source.json':
        raise AgentError('历史种子采集凭据路径不符')
    original=document(origin,inputs)
    def pixels(proof):
        return [(r['source_url'],r['original_sha256'],r['sha256']) for r in proof['gallery']]
    if inputs[-1]['sha256']!=origins[0]['source_manifest_sha256'] or pixels(original)!=pixels(raw):
        raise AgentError('历史种子原图与导入记录不一致')
    location=origin.parent.parent
    if not location.is_relative_to(root.parent.parent):raise AgentError('历史 DOM 记录路径越界')
    snapshot=document(location/'parser-input.json',inputs)['snapshot']
    details=document(location/'detail-dom.json',inputs)['images']
    if any(r['role'] not in {'main','gallery'} or r.get('network_fallback') for r in snapshot['images']):
        raise AgentError('历史主图区快照含不确定位置')
    images=snapshot['images']+[{'role':'detail','url':row['attributes']['src']} for row in details]
    link=registry.identify(raw['source_url'])
    if not link or link['platform']!=registry.LEGACY:raise AgentError('历史 DOM 记录的来源平台不符')
    parser=registry.installed()[link['platform']].module('browser').parse_snapshot
    parsed=parser(raw['source_url'],snapshot | {'images':images},allow_unknown_category=True)
    if any(parsed[k]!=raw[k] for k in ('source_url','variant_id','shop','brand','title')) or parsed['id']!=raw['product_id']:
        raise AgentError('历史页面快照与种子商品身份不一致')
    if (parsed['unresolved_detail_images'] or
            [(r['role'],r['url']) for r in parsed['images']]!=[(r['role'],r['source_url']) for r in raw['gallery']]):
        raise AgentError('历史 DOM 图序无法逐项对应已冻结图册')
    return parsed['media_occurrences']


def recover_index(manifest, root):
    inputs=[]
    summary=document(root.parent/'summary.json',inputs)
    expected=summary['products']
    if summary['status']!='complete' or not expected or len(expected)!=len(manifest['products']):
        raise AgentError('历史图册缺少完整采集汇总')
    archives=[]
    replay=None
    for n,(product,archived) in enumerate(zip(manifest['products'],expected,strict=True)):
        primary=Path(product['asset']).resolve()
        source=primary.with_suffix('.source.json').resolve()
        if not source.is_relative_to(root) or source!=Path(archived['source_manifest']).resolve():
            raise AgentError('历史商品归档路径不符')
        raw=document(source,inputs)
        archive_sha=inputs[-1]['sha256']
        if (product.get('is_mock') is not False or raw['product_id']!=archived['product_id']
                or product['source_url']!=archived['source_url'] or product['sha256']!=archived['primary_sha256']
                or raw['gallery']!=archived['gallery'] or not raw['gallery']):
            raise AgentError('历史相册和原采集汇总不一致')
        for row in raw['gallery']:
            original=Path(row['original_path']).resolve()
            if not original.is_relative_to(root) or file_hash(original)!=row['original_sha256']:
                raise AgentError('历史相册原图哈希不一致')
        capture=primary.with_suffix('.capture.json').resolve()
        if not capture.is_relative_to(root) or file_hash(capture)!=raw['page_sha256']:
            raise AgentError('历史页面采集快照哈希不一致')
        archives.append({'product_id':raw['product_id'],'manifest':str(source),'sha256':archive_sha,
                         'capture_sha256':raw['page_sha256'],'image_count':len(raw['gallery'])})
        if n==0 and raw.get('media_occurrences') is None:
            replay=seed_order(raw,root,inputs)
    return {'inputs':inputs,'product_archives':archives,'seed_occurrences':replay}
