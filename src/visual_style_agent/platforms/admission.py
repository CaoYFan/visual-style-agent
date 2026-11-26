"""Reviewed release evidence lives outside the package whose hash it approves."""
import hashlib
import json

from .registry import LEGACY, ROOT


def reviewed(root, entries):
    if not isinstance(entries, list):
        return []
    result = []
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(entry.get('file'), str):
            return []
        path = (root/entry['file']).resolve()
        if not path.is_relative_to(root.resolve()) or not path.is_file():
            return []
        data = path.read_bytes()
        if hashlib.sha256(data).hexdigest() != entry.get('sha256'):
            return []
        try:
            result.append(json.loads(data))
        except ValueError:
            return []
    return [row for row in result if isinstance(row, dict)]


def valid_category(row, package):
    """Check the evidence behind a VIP category against the release counting it."""
    from ..storage import digest
    from .category_rules import classify_listing, listing_terms
    if not (package.path/'listing.json').is_file():
        return bool(row.get('category'))
    if any(row.get(k) != v for k,v in package.stamp.items()) or not row.get('category'):
        return False
    category, source, proof = row['category'], row.get('category_source'), row.get('category_evidence')
    if not isinstance(proof, dict):
        return False
    if source == 'human_review':
        original = proof.get('original', {})
        return (proof.get('reviewer') == 'caoyifan' and isinstance(original, dict)
                and isinstance(proof.get('review_snapshot'),str) and len(proof['review_snapshot'])==64
                and isinstance(proof.get('reviewed_sha256'),str) and len(proof['reviewed_sha256'])==64
                and set(original)=={'category','category_source','category_evidence'}
                and original.get('category_source') in ('page_breadcrumb','title_keyword','model_inferred')
                and category in listing_terms(package) and valid_category(row | original, package))
    if source == 'page_breadcrumb':
        crumbs = row.get('breadcrumb')
        return bool(isinstance(crumbs,list) and crumbs and proof.get('breadcrumb') == crumbs and crumbs[-1] == category)
    if (row.get('breadcrumb') or not isinstance(row.get('title'), str) or not isinstance(row.get('sku_names'), list)
            or not all(isinstance(s,str) for s in row['sku_names']) or not isinstance(row.get('brand'),str)):
        return False
    terms = listing_terms(package)
    match = classify_listing(row['title'], row['sku_names'], terms=terms)
    if source == 'title_keyword':
        return match['category'] == category and proof == match
    if source != 'model_inferred' or match['category'] or any(proof.get(k) != v for k,v in match.items()):
        return False
    from .category_infer import prompt
    receipt = proof.get('receipt')
    if not isinstance(receipt, dict) or not isinstance(receipt.get('usage'), dict):
        return False
    try:
        answer = json.loads(receipt['raw_answer'].strip().removeprefix('```json').removesuffix('```').strip())
    except (KeyError, TypeError, AttributeError, ValueError):
        return False
    usage = receipt['usage']
    return (isinstance(answer, dict) and answer.get('category') == receipt.get('category') == category
            and receipt.get('is_mock') is False and answer.get('is_mock') is False and category in terms
            and receipt.get('model_id') and usage.get('model') == receipt['model_id']
            and all(type(usage.get(k)) is int and usage[k] >= 0 for k in ('prompt_tokens','completion_tokens'))
            and receipt.get('call_id') and receipt.get('job') and receipt.get('prompt_sha256') == hashlib.sha256(prompt(list(terms)).encode()).hexdigest()
            and receipt.get('input_sha256') == digest({k:row[k] for k in ('title','sku_names','brand')}))


def missing_evidence(package, *, pilot=False):
    if package.config.id == LEGACY:
        return []
    root = ROOT/'admissions'/package.config.id/package.sha256
    try:
        review = json.loads((root/'review.json').read_bytes())
    except (OSError, ValueError):
        review = {}
    if not isinstance(review, dict):
        review = {}
    def records(section, platform=None):
        return [row for row in reviewed(root,review.get(section)) if
                row.get('platform') == (platform or package.config.id) and row.get('is_mock') is False]
    missing = []
    surveyed = {row['product_id']:row for row in records('survey') if row.get('status')=='observed'
                and isinstance(row.get('product_id'),str) and valid_category(row, package) and row.get('store')}
    platform = package.config.id
    if (len(surveyed)<10 or len({r['category'] for r in surveyed.values()})<2 or len({r['store'] for r in surveyed.values()})<2 or
        platform=='taobao' and not any(r.get('store_type')=='brand_direct' for r in surveyed.values()) or
        platform=='jd' and any(sum(r.get('store_type')==kind for r in surveyed.values())<5 for kind in ('direct','third_party'))):
        missing.append('真实页面勘察')
    if not any(r.get('order_reviewed') is True and r.get('reviewer') and r.get('platform_package_sha256')==package.sha256 for r in records('fixtures')):
        missing.append('人工定稿夹具')
    if not pilot:
        captures=[r for r in records('captures') if r.get('platform_package_sha256')==package.sha256
                  and r.get('order_reviewed') is True and r.get('complete') is True]
        def distinct(field, rows):
            return {r[field] for r in rows if isinstance(r.get(field),str) and r[field].strip()}
        stores=distinct('campaign' if platform=='vip' else 'store', captures)
        if len(stores)<3:
            missing.append('三套真实采集')
        if platform=='jd':
            if any(len(distinct('store',[r for r in captures if r.get('store_type')==kind]))<2 for kind in ('direct','third_party')):
                missing.append('自营和第三方各两家实采')
            originals = [r for r in records('originals') if r.get('platform_package_sha256')==package.sha256
                         and r.get('larger') is True and r.get('matches_zoom') is True]
            if len({sha for sha in distinct('image_sha256', originals) if len(sha)==64 and all(c in '0123456789abcdef' for c in sha)})<10:
                missing.append('十张实页原图核对')
            if not any(r.get('paused') is True and r.get('manual_recovery') is True and r.get('automatic_retries')==0
                       and r.get('platform_package_sha256')==package.sha256 for r in records('risk_review')):
                missing.append('真实受限暂停与人工恢复')
        if not any(r.get('passed') is True and r.get('platform_package_sha256')==package.sha256 and r.get('run_id') for r in records('acceptance')):
            missing.append('真实 Skill 验收')
    regressions=[r for r in records('tmall_regression',LEGACY) if r.get('passed') is True and r.get('order_reviewed') is True and r.get('run_id')]
    if platform=='taobao' and not any(r.get('same_alibaba_identity') is True for r in regressions):
        missing.append('阿里账号实页核对')
    offline_ok = False
    if platform=='vip' and pilot and not regressions:
        from .offline_regression import verified
        offline_ok = any(verified(root,row) for row in reviewed(root,review.get('tmall_offline_regression')))
    if not regressions and not offline_ok:
        missing.append('天猫真实回归')
    if not review.get('reviewer'):
        missing.append('人工审核')
    if not package.config.adapter:
        missing.append('已验证的采集适配器')
    return missing
