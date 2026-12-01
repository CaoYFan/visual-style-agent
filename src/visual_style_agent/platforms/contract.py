"""Validate a package's recorded product before handing it to distillation."""
import re
from urllib.parse import urlsplit

from ..domain import AgentError, NeedsInput
from .registry import FIELDS, REGIONS


def variant_id(value):
    return str(value) if type(value) in (int,str) and re.fullmatch(r'[0-9]{1,30}',str(value)) else None


def provenance(record):
    stamp={key:record[key] for key in FIELDS if key in record}
    if not stamp or set(stamp)=={'platform'}:return {}  # pre-package workbench receipt
    if (set(stamp)!=set(FIELDS) or not re.fullmatch(r'[a-z][a-z0-9-]*',str(stamp['platform']))
            or not re.fullmatch(r'\d+\.\d+\.\d+',str(stamp['platform_package_version']))
            or not re.fullmatch(r'[0-9a-f]{64}',str(stamp['platform_package_sha256']))):
        raise AgentError('平台包版本凭据不完整')
    return stamp


def validate_product(source, rows):
    if not provenance(source):raise AgentError('缺少平台包版本凭据')
    original=source.get('media_occurrences',[])
    if (len(original)!=len(rows) or not rows or not any(r['region']=='main' for r in rows)):
        raise NeedsInput('needs_platform_update','主图区为空或图位记录不完整')
    seen=set()
    for i,(raw,row) in enumerate(zip(original,rows,strict=True),1):
        if (row['order']!=i or raw.get('source_order')!=i or not row['occurrence_id'] or row['occurrence_id'] in seen
                or row['region'] not in REGIONS or not re.fullmatch('[a-f0-9]{64}',row['sha256'])
                or not raw.get('order_evidence') or raw['order_evidence']!=row['order_evidence']
                or raw.get('source_url')!=row['source_url'] or not (urlsplit(row['source_url']).hostname or source.get('source_kind')=='manual_saved_page' and re.fullmatch(r'cid:[0-9a-f]{64}',row['source_url']))):
            raise NeedsInput('needs_platform_update',f'第 {i} 个图位缺少顺序、来源或图片凭据')
        if row['region']=='main' and raw['order_evidence'] in {'network_fallback','legacy_gallery_only'}:
            raise NeedsInput('needs_platform_update',f'主图区第 {i} 位顺序依据不足')
        seen.add(row['occurrence_id'])


def platform_notice(row, source=None):
    if 'region' in row:return row['region']=='notice'
    if row.get('source_role',row.get('role'))!='notice':return False
    from .registry import LEGACY, recorded_package
    stamp = {k:record[k] for record in (source or {},row) for k in FIELDS if k in record}
    package = recorded_package(stamp.get('platform',LEGACY), stamp.get('platform_package_sha256'))
    if 'platform_package_version' in stamp and stamp['platform_package_version'] != package.config.version:
        raise NeedsInput('platform_package_unavailable','平台包版本与冻结记录不符')
    marker = package.config.media.get('notice')
    if isinstance(marker,dict):
        return bool(marker.get('order_evidence') and row.get('order_evidence') == marker['order_evidence'])
    return bool(marker and marker in row.get('source_url',''))
