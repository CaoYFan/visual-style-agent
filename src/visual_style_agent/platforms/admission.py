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
                and isinstance(row.get('product_id'),str) and row.get('category') and row.get('store')}
    if (len(surveyed)<10 or len({r['category'] for r in surveyed.values()})<2 or len({r['store'] for r in surveyed.values()})<2 or
        package.config.id=='jd' and any(sum(r.get('store_type')==kind for r in surveyed.values())<5 for kind in ('direct','third_party'))):
        missing.append('真实页面勘察')
    if not any(r.get('order_reviewed') is True and r.get('reviewer') and r.get('platform_package_sha256')==package.sha256 for r in records('fixtures')):
        missing.append('人工定稿夹具')
    if not pilot:
        stores={r['store'] for r in records('captures') if isinstance(r.get('store'),str) and r['store'] and
                r.get('platform_package_sha256')==package.sha256 and r.get('order_reviewed') is True and r.get('complete') is True}
        if len(stores)<3:
            missing.append('三套真实采集')
        if not any(r.get('passed') is True and r.get('platform_package_sha256')==package.sha256 and r.get('run_id') for r in records('acceptance')):
            missing.append('真实 Skill 验收')
    if not any(r.get('passed') is True and r.get('order_reviewed') is True and r.get('run_id') for r in records('tmall_regression',LEGACY)):
        missing.append('天猫真实回归')
    if not review.get('reviewer'):
        missing.append('人工审核')
    if not package.config.adapter:
        missing.append('已验证的采集适配器')
    return missing
