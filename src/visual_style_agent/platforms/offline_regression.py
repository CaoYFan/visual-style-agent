"""Run the installed Tmall regression suite without platform or model credentials."""
import hashlib
import os
from pathlib import Path
import subprocess
import sys
import tempfile

from ..domain import AgentError
from ..storage import atomic_write
from .registry import installed, LEGACY


def head():
    result = subprocess.run(['git','rev-parse','HEAD'],cwd=Path(__file__).resolve().parents[3],
                            capture_output=True,text=True)
    return result.stdout.strip() if result.returncode == 0 else ''


def verified(root, row):
    from ..storage import file_hash
    sha = row.get('test_log_sha256')
    if not isinstance(sha,str) or len(sha)!=64 or any(c not in '0123456789abcdef' for c in sha):
        return False
    path = root/'logs'/(sha+'.log')
    return (row.get('platform') == LEGACY and row.get('passed') is True and row.get('fp5_byte_equal') is True
            and row.get('tmall_package_sha256')==installed()[LEGACY].sha256 and row.get('git_commit')
            and row['git_commit']==head() and path.resolve().is_relative_to(root.resolve())
            and path.is_file() and file_hash(path)==sha)


def run():
    from .admission_records import directory, put
    project = Path(__file__).resolve().parents[3]
    packages = installed()
    legacy = packages[LEGACY]
    revision = head()
    if not revision:
        raise AgentError('缺少 Git 版本')
    suite = list(dict.fromkeys(['test_platform_baseline.py', *legacy.config.repair_suite]))
    with tempfile.TemporaryDirectory(prefix='vsa-offline-') as tmp:
        env = {'PATH':os.environ['PATH'],'HOME':tmp,'TMPDIR':tmp,'PYTHONPATH':str(project/'src'),
               'PYTEST_DISABLE_PLUGIN_AUTOLOAD':'1','PYTHONDONTWRITEBYTECODE':'1'}
        result = subprocess.run([sys.executable,'-B','-m','pytest','-q','-p','no:cacheprovider','--tb=line',
                                 *['tests/'+case for case in suite]],cwd=project,env=env,timeout=300,
                                stdout=subprocess.PIPE,stderr=subprocess.STDOUT)
    if result.returncode or revision != head():
        raise AgentError('天猫离线回归未通过：'+result.stdout.decode(errors='replace')[-600:])
    sha = hashlib.sha256(result.stdout).hexdigest()
    record = {'platform':LEGACY,'passed':True,'fp5_byte_equal':True,'tmall_package_sha256':legacy.sha256,
              'git_commit':revision,'test_log_sha256':sha,'suite':suite,'offline':True}
    for name, package in packages.items():
        if name != LEGACY:
            atomic_write(directory(package)/'logs'/(sha+'.log'), result.stdout)
            put(package,'tmall_offline_regression','baseline',record)
    return record
