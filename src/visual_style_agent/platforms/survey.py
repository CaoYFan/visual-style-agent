"""Observe one supplied product in its existing, paced account session."""
from collections import Counter
import hashlib
from pathlib import Path
import time
from urllib.parse import urlsplit, urlunsplit

from ..domain import AgentError, NeedsInput
from ..storage import atomic_write, file_hash, write_json
from .accounts import choose
from .admission_records import put
from .dom_session import ProductSession
from .registry import identify, installed


def observe(root, platform, url, profile=None, *, recheck=False):
    link = identify(url)
    package = installed().get(platform)
    rules = package.config.model_extra.get('survey') if package else None
    if not rules or not link or link['platform'] != platform or any(ch.isspace() for ch in url):
        raise AgentError('勘察需要本平台的单个商品详情页链接')
    new_policy = isinstance(rules['category_source'], list)
    key = link['product_id']
    private = Path(root)/'admission-drafts'/platform/package.sha256/key
    options = choose(root,platform,profile) | package.stamp | {'asset_directory':str(private),'seed_url':link['canonical_url']}
    with ProductSession(options,mode='survey_recheck' if recheck else 'survey') as session:
        raw = session.read(link['canonical_url'])
        observed = package.factory()(options).snapshot(link,raw,require_category=recheck)
        meta = raw['survey_meta']
        if rules['store_field']=='campaign' and meta['campaign'] != key.partition('-')[0]:
            raise NeedsInput('needs_evidence','页面档期与商品地址不一致')
        if recheck:
            session.confirm_access(link['canonical_url'])
    media = [{k:r[k] for k in ('role','url','label','order_evidence')} for r in observed['images']]
    covers = []
    for cover in meta['covers']:
        parts = urlsplit('https:'+cover['url'] if cover['url'].startswith('//') else cover['url'])
        allowed = parts.scheme=='https' and any(parts.hostname==h or (parts.hostname or '').endswith('.'+h)
                                                for h in package.config.media['hosts'])
        covers.append({'role':'video_cover','url':urlunsplit(('https',parts.hostname,parts.path,'','')) if allowed else '',
                       'label':cover['label']})
    html = meta['fixture_html'].encode()
    expected = [{'role':r['role'],'url':r['url']} for r in media]
    draft = private/hashlib.sha256(html).hexdigest()
    atomic_write(draft/'page.html',html)
    write_json(draft/'expected.json',expected)
    counts = Counter(r['role'] for r in media)
    record = package.stamp | {'product_id':key.partition('-')[2],'surveyed_at':time.time(),'source_url':link['canonical_url'],
              'is_mock':False,'status':'observed' if meta['category'] else 'missing_breadcrumb',
              'category':meta['category'],'breadcrumb':meta['breadcrumb'],'store':meta[rules['store_field']],
              'store_type':rules['store_types'][0],'merchant':meta['merchant'],'brand':observed['brand'],
              'counts':{r:counts[r] for r in rules['required_regions']},'video_count':meta['video_count'],
              'images':media,'covers':covers,'snapshot_sha256':file_hash(draft/'page.html'),
              'expected_sha256':file_hash(draft/'expected.json')}
    if new_policy:
        from .category_infer import classify
        record.update(classify(package, root, key, raw))
        if not record['category_source']:
            # Preserve the verified observation if the provider or budget is unavailable.
            put(package,'survey',key,record)
            record.update(classify(package, root, key, raw, allow_call=True))
    put(package,'survey',key,record)
    return {k:record[k] for k in ('product_id','status','category','store','counts','video_count','snapshot_sha256')}
