"""Reviewable platform changes with isolated replay and content-addressed publication."""
import difflib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile

from ..domain import AgentError
from ..storage import atomic_write, canonical, digest, single_task_lock, write_json
from . import registry


def ticket(root, owner, package, reason, snapshot=None):
    base=Path(root)/'platform-repairs'
    ident=digest([owner,package.stamp,reason])[:32]
    directory=base/ident
    with single_task_lock(directory):
        record=directory/'ticket.json'
        if not record.is_file():
            write_json(record,{'id':ident,'owner':owner,**package.stamp,'reason':reason,'status':'open'})
        if snapshot and snapshot.is_file() and not (directory/'observed.json').exists():
            atomic_write(directory/'observed.json',snapshot.read_bytes())
    return ident


def directory_for(root, ident):
    if not isinstance(ident,str) or not re.fullmatch('[a-f0-9]{32}',ident):raise AgentError('无效的平台修复工单')
    directory=Path(root)/'platform-repairs'/ident
    if not (directory/'ticket.json').is_file():raise AgentError('找不到平台修复工单')
    return directory


def validate_changes(base, candidate):
    old=registry.files(base.path)
    new=registry.files(candidate.path)
    changed=sorted(k for k in old.keys()|new.keys() if old.get(k)!=new.get(k))
    fixtures=set()
    for k in changed:
        if k in {'adapter.py','snapshot.js','platform.json'}:continue
        match=re.fullmatch(r'fixtures/([a-z0-9-]+)/(?P<file>page\.html|expected\.json)',k)
        if not match or k in old:raise AgentError('修复越过允许范围或修改了旧夹具：'+k)
        fixtures.add(match[1])
    if not set(base.config.repair_suite).issubset(candidate.config.repair_suite):
        raise AgentError('修复必须保留原有回归测试集')
    if not fixtures or any(not {f'fixtures/{f}/page.html',f'fixtures/{f}/expected.json'}<=new.keys() for f in fixtures):
        raise AgentError('需要新的页面夹具和逐图期望输出')
    if (candidate.config.id!=base.config.id or candidate.spec!=base.spec or
            tuple(map(int,candidate.config.version.split('.')))<=tuple(map(int,base.config.version.split('.')))):
        raise AgentError('修复必须保留平台身份并递增版本号')
    return changed


def command(args,env,cwd,timeout=120):
    process=subprocess.Popen(args,cwd=cwd,env=env,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,start_new_session=True)
    try:output=process.communicate(timeout=timeout)[0]
    except subprocess.TimeoutExpired:
        os.killpg(process.pid,signal.SIGKILL)
        process.communicate()
        raise AgentError('隔离回放超时')
    if process.returncode:raise AgentError(f'隔离回放失败 ({process.returncode})：'+output.decode(errors='replace')[-800:])
    return output.decode(errors='replace').strip()


def check_candidate(package):
    repo=Path(__file__).resolve().parents[3]
    source=repo/'src'
    env={'PATH':os.defpath,'PYTHONPATH':str(source),'PYTHONDONTWRITEBYTECODE':'1','PYTHONNOUSERSITE':'1'}
    dom=command([sys.executable,'-B','-m','visual_style_agent.platforms.replay',str(package.path)],env,repo)
    # Execute candidate Python only in a restricted OS process, with a private copy of sources.
    sandbox=shutil.which('sandbox-exec')
    if not sandbox:raise AgentError('此主机缺少平台包 Python 隔离回放运行器')
    with tempfile.TemporaryDirectory(prefix='vsa-replay-') as scratch:
        temp=Path(scratch).resolve()
        writable=temp/'runtime'
        writable.mkdir()
        target=temp/'src'/'visual_style_agent'
        shutil.copytree(source/'visual_style_agent',target,ignore=shutil.ignore_patterns('__pycache__','releases'))
        shutil.rmtree(target/'platforms'/package.config.id)
        shutil.copytree(package.path,target/'platforms'/package.config.id)
        suite=package.config.repair_suite
        tests=temp/'tests'
        tests.mkdir()
        (temp/'services').mkdir()
        (temp/'services'/'pi-runner').symlink_to(repo/'services'/'pi-runner',target_is_directory=True)
        support = {'test_queue.py','conftest.py','test_platform_dom_product.py'}
        for name in sorted(support | {case.partition('::')[0] for case in suite}):
            shutil.copyfile(repo/'tests'/name,tests/name)
        # All credentials, profiles, project configuration and network addresses are outside the allowlist.
        reads=[temp,Path(sys.base_prefix).resolve(),Path(sys.prefix).resolve(),Path('/System'),Path('/usr'),Path('/Library/Apple'),repo/'services'/'pi-runner',Path(shutil.which('node')).resolve().parent.parent,Path('/opt/homebrew/opt'),Path('/opt/homebrew/Cellar')]
        rules=['(version 1)','(deny default)','(import "system.sb")','(allow process-fork)','(allow process-exec)','(allow file-map-executable)','(allow sysctl-read)',
               '(allow file-read-metadata)','(allow file-read* '+ ' '.join('(subpath '+json.dumps(str(path))+')' for path in reads)+')',
               '(allow file-read* (literal "/dev/null") (literal "/dev/urandom") (literal "/dev/random"))',
               '(allow file-write* (subpath '+json.dumps(str(writable))+'))']
        policy=temp/'sandbox.sb'
        policy.write_text('\n'.join(rules))
        isolated=env | {'PYTHONPATH':str(temp/'src'),'TMPDIR':str(writable),'HOME':str(writable),'OPENSSL_CONF':'/dev/null','PYTEST_DISABLE_PLUGIN_AUTOLOAD':'1','PATH':str(Path(shutil.which('node')).resolve().parent)+':'+os.defpath}
        args=[sandbox,'-f',str(policy),sys.executable,'-B','-m','pytest','-q','-p','no:cacheprovider',
              *['tests/'+name for name in suite]]
        if suite==['test_platform_dom_product.py']:args.extend(['-k','archive_contract or brand_confirmation'])
        command(args,isolated,temp)
    return {'dom_fixtures':int(dom),'python_suites':len(suite)}


def propose(root, ident, changes, explanation):
    directory=directory_for(root,ident)
    with single_task_lock(directory):
        record=json.loads((directory/'ticket.json').read_bytes())
        if record['status']=='published':raise AgentError('该修复已发布')
        base=registry.pinned(record)
        if not isinstance(explanation,str) or not explanation.strip():raise AgentError('请填写修复说明')
        if not isinstance(changes,dict) or not 1<=len(changes)<=32:raise AgentError('无效的修复文件')
        with tempfile.TemporaryDirectory(dir=directory) as scratch:
            stage=Path(scratch)/base.config.id
            shutil.copytree(base.path,stage,ignore=shutil.ignore_patterns('__pycache__'))
            for name,content in changes.items():
                if (name not in {'adapter.py','snapshot.js','platform.json'} and
                        not re.fullmatch(r'fixtures/[a-z0-9-]+/(page\.html|expected\.json)',name)):
                    raise AgentError('修复越过允许的文件范围')
                if not isinstance(content,str) or len(content.encode())>2_000_000:raise AgentError('修复文件尺寸不符')
                atomic_write(stage/name,content.encode())
            candidate=registry.read_package(stage)
            changed=validate_changes(base,candidate)
            report=check_candidate(candidate)
            preview=''.join(line for name in changed for line in difflib.unified_diff(
                (base.path/name).read_text().splitlines(True) if (base.path/name).exists() else [],
                (stage/name).read_text().splitlines(True),fromfile='old/'+name,tofile='new/'+name))
            dest=directory/candidate.sha256
            if not dest.exists():stage.rename(dest)
            record.update(status='review',candidate_sha256=candidate.sha256,candidate_version=candidate.config.version,
                          explanation=explanation,diff=preview,report=report)
            write_json(directory/'ticket.json',record)
            return record


def decide(root, ident, sha, approve):
    directory=directory_for(root,ident)
    with single_task_lock(directory):
        record=json.loads((directory/'ticket.json').read_bytes())
        if record['status']!='review' or record['candidate_sha256']!=sha:raise AgentError('待审核版本已变化')
        if approve:
            releases=registry.ROOT/'releases'
            with single_task_lock(releases):
                base=registry.installed()[record['platform']]
                if base.sha256!=record['platform_package_sha256']:raise AgentError('线上版本已变化，需要重新回放')
                candidate=registry.read_package(directory/sha)
                if candidate.sha256!=sha:raise AgentError('审核后的修复文件已变化')
                validate_changes(base,candidate)
                for item in (base,candidate):
                    dest=releases/base.config.id/item.sha256
                    if not dest.exists():
                        dest.parent.mkdir(exist_ok=True)
                        with tempfile.TemporaryDirectory(dir=dest.parent) as scratch:
                            clone=Path(scratch)/'package'
                            shutil.copytree(item.path,clone,ignore=shutil.ignore_patterns('__pycache__'))
                            clone.rename(dest)
                    if registry.read_package(dest).sha256!=item.sha256:raise AgentError('发布归档损坏')
                active=releases/'active.json'
                state=json.loads(active.read_bytes()) if active.exists() else {}
                write_json(active,state|{base.config.id:sha})
        record['status']='published' if approve else 'rejected'
        write_json(directory/'ticket.json',record)
        return record


def queue(root):
    return [json.loads(path.read_bytes()) for path in sorted((Path(root)/'platform-repairs').glob('*/ticket.json'))]


def dispatch_one(root, project):
    """An idle worker can propose a repair when an operator has configured its independent budget."""
    from ..domain import read_config
    config_path=Path(root)/'platform-repair.json'
    if not config_path.is_file():return None
    for row in queue(root):
        if row['status']!='open':continue
        directory=directory_for(root,row['id'])
        marker=directory/'agent-attempt.json'
        if marker.is_file() or not (directory/'observed.json').exists():continue
        try:
            with single_task_lock(directory/'dispatch',reentrant=False):
                if marker.is_file():continue
                try:
                    result=generate(root,row['id'],read_config(config_path),project)
                    outcome={'status':result['status']}
                except (AgentError,OSError,ValueError) as error:
                    outcome={'status':'needs_review','reason':str(error)[:300]}
                write_json(marker,outcome)
                return {'platform_repair':row['id'],**outcome}
        except AgentError as error:
            if 'Another task is running' not in str(error):raise
    return None


def record_issue(store, owner, options, reason, snapshot=None):
    ident=ticket(store.root,owner,registry.pinned(options),reason,snapshot)
    store.db.execute('INSERT OR REPLACE INTO records VALUES(?,?,?,?)',(owner,'platform_issue','current',canonical({'ticket':ident,'reason':reason})))
    return ident


def generate(root, ident, config, project):
    """A text-only maintenance job. The model returns proposed files and has no write tools."""
    from types import SimpleNamespace
    from ..pi_runtime import PiRuntime
    from ..storage import Store

    directory=directory_for(root,ident)
    record=json.loads((directory/'ticket.json').read_bytes())
    if record['status'] not in {'open','rejected'}:raise AgentError('该工单已有待审或已发布的修复')
    if config.execution!='mock' and (not config.model_budget or config.limits.image_calls!=0):
        raise AgentError('修复配置需要已授权的文本模型预算和零出图额度')
    if config.learning_optimization:raise AgentError('请使用独立的文本修复预算配置')
    package=registry.pinned(record)
    material={name:content.decode() for name,content in registry.files(package.path).items()
              if name in {'SKILL.md','platform.json','snapshot.js','adapter.py','references/page-survey.md'}
              or name.startswith('fixtures/') and name.endswith(('/page.html','/expected.json'))}
    observed=directory/'observed.json'
    if not observed.exists():raise AgentError('工单缺少故障页面快照')
    payload={'reason':record['reason'],'package':material,'observed':json.loads(observed.read_bytes())}
    job='repair-'+digest([ident,config.model_dump(),payload])[:24]
    store=Store(directory/'agent')
    runtime=PiRuntime(store,job,config,project,SimpleNamespace(directory=directory/'agent'/job))
    try:
        with single_task_lock(directory/'agent'):
            if not store.db.execute('SELECT 1 FROM jobs WHERE id=?',(job,)).fetchone():
                store.create(job,config.model_dump(),{'ticket':ident})
            response=runtime.run('suggest','platform_repair',payload)
            store.status(job,'completed')
    finally:
        runtime.close()
        store.close()
    if not response['files']:raise AgentError(response['explanation'])
    changes={row['path']:row['content'] for row in response['files']}
    if len(changes)!=len(response['files']):raise AgentError('修复建议含重复文件')
    return propose(root,ident,changes,response['explanation'])
