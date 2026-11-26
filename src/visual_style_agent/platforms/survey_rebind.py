"""Replay hashed private VIP DOM snapshots with the target package's selectors."""
import json
from pathlib import Path
import re
import subprocess

from ..domain import AgentError
from ..storage import file_hash, single_task_lock, write_json
from . import admission_records as evidence
from .category_infer import PROJECT, classify


def draft_path(data, platform, key, row):
    stamp = row.get('draft_package_sha256', row['platform_package_sha256'])
    if (not re.fullmatch(r'[0-9]+-[0-9]+', key)
            or not all(re.fullmatch(r'[0-9a-f]{64}', s) for s in (stamp, row['snapshot_sha256']))):
        raise AgentError('勘察快照标识无效')
    directory = Path(data)/'admission-drafts'/platform/stamp/key/row['snapshot_sha256']
    for name, field in [('page.html', 'snapshot_sha256'), ('expected.json', 'expected_sha256')]:
        if not (directory/name).is_file() or file_hash(directory/name) != row[field]:
            raise AgentError('勘察快照哈希不符：' + key + '/' + name)
    return directory


def rebuild_rows(package, data, source_sha, source, *, allow_call=False):
    pages, inputs = [], []
    for key, (_, row) in sorted(source.items()):
        url = package.config.canonical_url.format(product_id=key)
        if (row['platform_package_sha256'] != source_sha or row['platform'] != package.config.id
                or row['is_mock'] is not False or row['source_url'] != url or key != row['store']+'-'+row['product_id']):
            raise AgentError('勘察记录与原始商品不一致')
        path = draft_path(data, package.config.id, key, row)
        pages.append({'url': url, 'html': (path/'page.html').read_text()})
        inputs.append((key, row, json.loads((path/'expected.json').read_bytes())))
    runner = PROJECT/'services/pi-runner/survey-replay.mjs'
    result = subprocess.run(['node', str(runner)], input=json.dumps({'script': (package.path/'snapshot.js').read_text(),
                            'pages': pages}), capture_output=True, text=True, timeout=90)
    if result.returncode:
        raise AgentError('离线 DOM 重放失败：' + result.stderr[-800:])
    rows = {}
    for (key, old, expected), raw in zip(inputs, json.loads(result.stdout), strict=True):
        meta = raw['survey_meta']
        images = [{k:r[k] for k in ('role','url','label','order_evidence')} for r in raw['images']]
        if (raw['group_error'] or meta['campaign'] != old['store'] or raw['brand'] != old['brand']
                or [{'role':r['role'],'url':r['url']} for r in images] != expected or images != old['images']
                or meta['video_count'] != old['video_count'] or meta['breadcrumb'] != old['breadcrumb']):
            raise AgentError('快照重放结果与已冻结证据不一致：' + key)
        decision = classify(package, data, key, raw, allow_call=allow_call)
        if old.get('category_source') == 'human_review':
            proof = old.get('category_evidence', {})
            if (proof.get('reviewer') != 'caoyifan' or not proof.get('review_snapshot')
                    or not isinstance(proof.get('original'),dict)):
                raise AgentError('原人工类目依据不完整')
            decision.update({k: old[k] for k in ('category','category_source','category_evidence','status')})
        row = old | package.stamp | decision
        if source_sha != package.sha256:
            row.update(rebound_from=source_sha, draft_package_sha256=old.get('draft_package_sha256', source_sha))
        rows[key] = row
    return rows


def run(package, data, source_sha=None, *, allow_call=False):
    from .registry import recorded_package
    target = evidence.directory(package)
    if source_sha is None:
        if evidence.index(target).get('survey'):
            source_sha = package.sha256
        else:
            sources = [p.parent.name for p in target.parent.glob('*/review.json') if evidence.index(p.parent).get('survey')]
            if len(sources) != 1:
                raise AgentError('请用 --from-package 指定含勘察记录的原包哈希')
            source_sha = sources[0]
    original = recorded_package(package.config.id, source_sha)
    origin = evidence.directory(original)
    with single_task_lock(origin), single_task_lock(target):
        source = evidence.records(origin, evidence.index(origin), 'survey')
        if not source:
            raise AgentError('原包没有勘察记录')
        rows = rebuild_rows(package, data, source_sha, source, allow_call=allow_call)
        if not allow_call:
            review = evidence.index(target)
            existing = evidence.records(target, review, 'survey')
            for key,row in rows.items():
                previous = existing.get(key)
                if previous and source_sha != package.sha256 and previous[1] != row:
                    prior = previous[1]
                    if (prior.get('rebound_from') != source_sha or prior['snapshot_sha256'] != row['snapshot_sha256']
                            or prior['surveyed_at'] != row['surveyed_at'] or prior['expected_sha256'] != row['expected_sha256']):
                        raise AgentError('目标包已有不同的勘察记录：' + key)
                    if prior.get('category_source') == 'human_review':
                        rows[key] = prior
                        continue
                evidence.save(target, review, 'survey', key, row)
            write_json(target/'review.json', review)
    from collections import Counter
    return {'source_package':source_sha, 'target_package':package.sha256, 'products_replayed':len(rows),
            'sources':dict(Counter(r['category_source'] or 'pending' for r in rows.values())),
            'categories':dict(Counter(r['category'] or '待判断' for r in rows.values()))}
