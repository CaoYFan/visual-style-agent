"""Immutable evidence files with a single atomic, locked index per release."""
import hashlib
import json
from pathlib import Path
import re

from ..domain import AgentError
from ..storage import atomic_write, canonical, file_hash, single_task_lock, write_json
from . import admission


def directory(package):
    return admission.ROOT/'admissions'/package.config.id/package.sha256


def index(root):
    path = root/'review.json'
    return json.loads(path.read_bytes()) if path.is_file() else {}


def save(root, review, section, key, record):
    if not re.fullmatch(r'[a-zA-Z0-9_-]+', key):
        raise AgentError('无效的证据编号')
    content = (canonical(record)+'\n').encode()
    sha = hashlib.sha256(content).hexdigest()
    name = f'{section}/{sha}/{key}.json'
    path = root/name
    if not path.exists():
        atomic_write(path, content)
    if file_hash(path) != sha:
        raise AgentError('证据文件已变化')
    refs = review.setdefault(section, [])
    refs[:] = [r for r in refs if Path(r['file']).stem != key]
    refs.append({'file':name, 'sha256':sha})


def put(package, section, key, record):
    root = directory(package)
    with single_task_lock(root):
        review = index(root)
        save(root, review, section, key, record)
        write_json(root/'review.json', review)


def records(root, review, section):
    refs = review.get(section, [])
    rows = admission.reviewed(root, refs)
    if len(rows) != len(refs):
        raise AgentError('准入证据已变化，请重新核对')
    return {Path(ref['file']).stem:(ref, row) for ref, row in zip(refs,rows,strict=True)}


def status(package):
    root = directory(package)
    review = index(root)
    observed = [r for _,r in records(root,review,'survey').values() if r.get('status')=='observed'
                and r.get('platform')==package.config.id and r.get('is_mock') is False and admission.valid_category(r,package) and r.get('store')]
    captures = [r for _,r in records(root,review,'captures').values() if r.get('complete') is True
                and r.get('order_reviewed') is True and r.get('is_mock') is False and r.get('platform_package_sha256')==package.sha256]
    return package.stamp | {'pilot_missing':admission.missing_evidence(package,pilot=True),
            'production_missing':admission.missing_evidence(package),
            'products':len({r['product_id'] for r in observed}), 'categories':len({r['category'] for r in observed}),
            'stores':len({r['store'] for r in observed}), 'reviewed_captures':len(captures),
            'reviewed_campaigns':len({r['campaign'] for r in captures if r.get('campaign')})}
