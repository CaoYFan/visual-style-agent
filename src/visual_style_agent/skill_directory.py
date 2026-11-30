"""Expose the same Skill tree for local inspection, delivery and web previews."""
import base64
import hashlib
from io import BytesIO
from pathlib import Path, PurePosixPath
import re
import stat
import zipfile

from .domain import AgentError
from .storage import atomic_write, file_hash


def _layout(bundle):
    files = {}
    entries = [item for item in bundle.infolist() if not item.is_dir()]
    roots = [item.filename for item in entries if re.fullmatch(r'(?:[a-z0-9-]+/)?SKILL\.md', item.filename)]
    if len(roots) != 1:
        raise AgentError('Skill 缺少唯一的 SKILL.md 入口')
    prefix = roots[0].removesuffix('SKILL.md')
    for item in entries:
        name = item.filename.removeprefix(prefix)
        path = PurePosixPath(name)
        if (not item.filename.startswith(prefix) or name in files or path.is_absolute()
                or '..' in path.parts or path.as_posix() != name or '\\' in name
                or stat.S_ISLNK(item.external_attr >> 16)):
            raise AgentError('Skill 目录结构无效')
        files[name] = item
    if not any(name.startswith('references/') for name in files):
        raise AgentError('Skill 缺少 references/ 资料')
    return prefix.rstrip('/') or 'visual-style', files


def portable_files(artifact):
    data = Path(artifact['archive']).read_bytes()
    if hashlib.sha256(data).hexdigest() != artifact['sha256']:
        raise AgentError('Skill 文件与冻结版本不符')
    with zipfile.ZipFile(BytesIO(data)) as bundle:
        root, entries = _layout(bundle)
        return {root + '/' + name: bundle.read(item) for name, item in entries.items()}


def local_directory(artifact, destination=None):
    """Restore absent files from their frozen archive and reject modified copies."""
    archive = Path(artifact['archive'])
    files = portable_files(artifact)
    parent = Path(destination) if destination is not None else archive.parent
    root = parent / next(iter(files)).split('/')[0]
    for name, data in files.items():
        target = parent / name
        if target.resolve() != parent.resolve() / name:
            raise AgentError('Skill 目录包含重定向路径')
        if target.exists():
            if file_hash(target) != hashlib.sha256(data).hexdigest():
                raise AgentError('Skill 目录文件与冻结版本不符：' + name)
        else:
            atomic_write(target, data)
    for path in (root / 'references').rglob('*'):
        if path.is_symlink() or (path.is_file() and path.relative_to(parent).as_posix() not in files):
            raise AgentError('references/ 内含未登记的文件')
    return {'directory': str(root), 'entry': str(root / 'SKILL.md')}


def latest_directory(store, job):
    reviews = store.records(job,'skill_reviews')
    lineage=reviews[0]['snapshot']['lineage'] if reviews else job
    released=store.get(lineage,'skill_publication','latest')
    if released:
        package=released['package']
        return local_directory(package) | {'revision':released['revision'],'sha256':package['sha256']}
    latest = store.get(lineage,'visual_pipeline','latest') or {}
    visual = store.get(latest.get('run_id',job),'visual_pipeline','result',{})
    if visual.get('state')=='skill_accepted':
        return local_directory(visual['package']) | {'sha256':visual['version'],'revision':latest.get('revision')}
    if reviews:
        approved=[r for r in reviews if (r.get('decision') or {}).get('action')=='approve']
        if not approved:raise AgentError('该任务还没有已发布的 Skill')
        row=max(approved,key=lambda r:r['snapshot']['round'])
        artifact=row['result']['package']
        return local_directory(artifact) | {'revision':row['snapshot']['revision'],'sha256':artifact['sha256']}
    versions = store.records(job, 'skill_artifacts')
    if not versions:
        raise AgentError('该任务还没有蒸馏产物')
    runtime = max(versions, key=lambda row: row['revision'])
    artifact = runtime
    from .codex_skill import selected_export_key
    export_key = selected_export_key(store, job, runtime['sha256'])
    for kind in ('accepted_store_skill_exports', 'store_skill_exports', 'codex_skill_exports'):
        key = runtime['sha256'] if kind == 'codex_skill_exports' else export_key
        candidate = store.get(job, kind, key)
        if candidate:
            artifact = candidate
            break
    if not Path(artifact['archive']).resolve().is_relative_to(store.root / 'jobs' / job):
        raise AgentError('Skill 归档不属于该任务')
    return local_directory(artifact) | {'revision': runtime['revision'], 'sha256': artifact['sha256']}


def directory_zip(archive):
    """Web downloads carry the outer directory even for flat runtime archives."""
    data = Path(archive).read_bytes()
    with zipfile.ZipFile(BytesIO(data)) as original:
        root, files = _layout(original)
        if files['SKILL.md'].filename != 'SKILL.md':
            return data
        output = BytesIO()
        with zipfile.ZipFile(output, 'w') as bundle:
            for name, item in files.items():
                copied = zipfile.ZipInfo(root + '/' + name, item.date_time)
                copied.external_attr = item.external_attr
                copied.compress_type = item.compress_type
                bundle.writestr(copied, original.read(item))
        return output.getvalue()


def preview(archive, selected='SKILL.md'):
    with zipfile.ZipFile(archive) as bundle:
        root, files = _layout(bundle)
        names = ['SKILL.md', *sorted(name for name in files if name.startswith('references/'))]
        if selected not in names:
            raise AgentError('文件不在 Skill 预览目录中')
        entry = files[selected]
        if entry.file_size > 4_000_000:
            raise AgentError('文件过大，请下载目录查看')
        data = bundle.read(entry)
    result = {'directory': root, 'files': names, 'selected': selected}
    if selected.lower().endswith(('.jpg', '.jpeg', '.png')):
        mime = 'image/png' if selected.lower().endswith('.png') else 'image/jpeg'
        return result | {'image': 'data:' + mime + ';base64,' + base64.b64encode(data).decode()}
    try:
        return result | {'markdown': data.decode()}
    except UnicodeDecodeError as exc:
        raise AgentError('文件需要下载后查看') from exc
