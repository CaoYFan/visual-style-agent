"""Export a review of immutable inputs and import decisions against that exact snapshot."""
import json
from pathlib import Path
import shutil
import tempfile

from ..domain import AgentError
from ..storage import atomic_write, digest, file_hash, single_task_lock, write_json
from . import registry
from .admission_records import directory, index, records, save

REVIEWER = 'caoyifan'


def snapshot(package, data, job=None):
    root = directory(package)
    review = index(root)
    items = []
    if job:
        from ..storage import Store
        store = Store(Path(data)/'platform-pilot-runs'/job)
        try:
            binding = store.job(job)['request'].get('pilot_admission')
            if not binding or binding['platform_package_sha256']!=package.sha256:
                raise AgentError('任务与平台包不符')
            for row in store.records(job,'learning_reviews'):
                if row['status']=='pending' or store.get(job,'pilot_review',row['id']):
                    artifact = row['snapshot']['artifact']
                    if file_hash(Path(artifact['archive']))!=artifact['sha256']:
                        raise AgentError('Skill 文件已变化')
                    items.append({'id':row['id'],'section':'skill','sha256':row['hash'],'products':[],
                                  'skill':Path(artifact['archive']).resolve().as_uri(),'skill_sha256':artifact['sha256']})
        finally:
            store.close()
    else:
        fixtures = records(root,review,'fixtures')
        for section in ('survey','captures'):
            for key,(ref,row) in sorted(records(root,review,section).items()):
                if section=='survey':
                    prior = fixtures.get(key)
                    if (prior and prior[1].get('order_reviewed') is True and prior[1].get('evidence_sha256')==ref['sha256']
                            and (package.path/'fixtures'/('survey-'+key)/'page.html').is_file()):
                        continue
                    products = [row]
                else:
                    if not row['complete'] or row.get('order_reviewed'):
                        continue
                    for product in row['products']:
                        items.append({'section':section,'id':key+'/'+product['product_id'],'capture_id':key,
                                      'sha256':ref['sha256'],'products':[product]})
                    continue
                items.append({'section':section,'id':key,'sha256':ref['sha256'],'products':products})
    if not items:
        raise AgentError('当前没有待审核的证据')
    return package.stamp | {'job':job,'items':items}


def export(package,data,job=None):
    report = snapshot(package,data,job)
    template = Path(__file__).resolve().parents[1]/'workbench'
    css = (template/'reference-review.html').read_text().split('<style>',1)[1].split('</style>',1)[0]
    encoded = json.dumps(report | {'hash':digest(report)},ensure_ascii=False).replace('<',r'\u003c')
    page = (template/'admission-review.html').read_text().replace('__REVIEW_STYLE__',css).replace('__DATA__',encoded)
    path = Path(data)/'admission-reviews'/package.config.id/digest(report)/'index.html'
    atomic_write(path,page.encode())
    return {'page':str(path.resolve()),'snapshot_sha256':digest(report),'items':len(report['items'])}


def apply_decision(package,data,decision,project):
    if not isinstance(decision,dict) or decision.get('reviewer')!=REVIEWER:
        raise AgentError('需要指定审核人在审核页确认')
    job = decision.get('job')
    if job is not None and (not isinstance(job,str) or not job.startswith('pilot-') or not job[6:].isalnum()):
        raise AgentError('无效的审核任务')
    root = directory(package)
    with single_task_lock(root):
        if registry.installed()[package.config.id].sha256!=package.sha256:
            raise AgentError('平台包已变化')
        report = snapshot(package,data,job)
        if decision.get('package_sha256')!=package.sha256 or decision.get('snapshot_sha256')!=digest(report):
            raise AgentError('待审证据或平台包已变化')
        choices = decision.get('items')
        if not isinstance(choices,list) or len(choices)!=len(report['items']):
            raise AgentError('需要逐项核对本次审核清单')
        for item, choice in zip(report['items'],choices,strict=True):
            if (not isinstance(choice,dict) or any(choice.get(k)!=item[k] for k in ('section','id','sha256'))
                    or type(choice.get('approved')) is not bool or not isinstance(choice.get('reason'),str)
                    or len(choice['reason'])>2000 or not choice['approved'] and not choice['reason'].strip()):
                raise AgentError('审核项与证据不符或缺少原因')
        if job:
            return apply_skill(data,project,job,choices[0],decision['reviewer'])
        return apply_materials(package,data,report,choices,decision['reviewer'])


def apply_skill(data,project,job,choice,reviewer):
    from ..engine import Agent
    from .pilot_acceptance import record_skill
    agent = Agent(Path(data)/'platform-pilot-runs'/job,project)
    try:
        action = {'action':'approve' if choice['approved'] else 'reject','hash':choice['sha256'],'feedback':choice['reason']}
        prior=agent.store.get(job,'learning_decisions',choice['id'])
        if prior and prior!=action:
            raise AgentError('此 Skill 已提交其他决定')
        agent.store.put(job,'pilot_review',choice['id'],{'reviewer':reviewer,'decision':action})
        result = agent.decide_learning(job,choice['id'],action)
        row = agent.store.get(job,'learning_reviews',choice['id'])
        if agent.store.get(job,'learning_decisions',choice['id'])!=action:
            raise AgentError('Skill 审核尚未提交')
        record_skill(agent.store,job,row,action)
        return {'job':job,'status':result['status'],'passed':choice['approved']}
    finally:
        agent.close()


def apply_materials(package,data,report,choices,reviewer):
    root = directory(package)
    review = index(root)
    survey_choices = [c for c in choices if c['section']=='survey']
    promote = bool(survey_choices) and all(c['approved'] for c in survey_choices)
    releases = registry.ROOT/'releases'
    with single_task_lock(releases), tempfile.TemporaryDirectory() as scratch:
        if registry.installed()[package.config.id].sha256!=package.sha256:
            raise AgentError('平台包已变化')
        candidate = package
        if promote:
            stage = Path(scratch)/'candidate'
            shutil.copytree(package.path,stage,ignore=shutil.ignore_patterns('__pycache__'))
            for item in report['items']:
                if item['section']!='survey':
                    continue
                row = item['products'][0]
                source = (Path(data)/'admission-drafts'/package.config.id/row['platform_package_sha256']/
                          item['id']/row['snapshot_sha256'])
                dest = stage/'fixtures'/('survey-'+item['id'])
                for name,sha in [('page.html',row['snapshot_sha256']),('expected.json',row['expected_sha256'])]:
                    if file_hash(source/name)!=sha:
                        raise AgentError('待定稿夹具已变化')
                    atomic_write(dest/name,(source/name).read_bytes())
            from .replay import replay
            replay(stage)
            candidate = registry.read_package(stage)
            for release in (package,candidate):
                dest = releases/package.config.id/release.sha256
                if not dest.is_dir():
                    dest.parent.mkdir(parents=True,exist_ok=True)
                    with tempfile.TemporaryDirectory(dir=dest.parent) as temp:
                        clone = Path(temp)/'package'
                        shutil.copytree(release.path,clone,ignore=shutil.ignore_patterns('__pycache__'))
                        clone.rename(dest)
                if registry.read_package(dest).sha256!=release.sha256:
                    raise AgentError('冻结平台包校验失败')
        switched = candidate.sha256 != package.sha256
        target = directory(candidate)
        with single_task_lock(target):
            current = index(target)
            if switched:
                # Only these inputs survive a fixture-only release. Capture and Skill decisions do not.
                for section in ('survey','tmall_offline_regression'):
                    for key,(_,row) in records(root,review,section).items():
                        if section=='tmall_offline_regression':
                            from .offline_regression import verified
                            if not verified(root,row):
                                continue
                            name = row['test_log_sha256']+'.log'
                            atomic_write(target/'logs'/name,(root/'logs'/name).read_bytes())
                        save(target,current,section,key,row)
            for item,c in zip(report['items'],choices,strict=True):
                receipt = {'reviewer':reviewer,'order_reviewed':c['approved'],'reason':c['reason'],
                           'evidence_sha256':c['sha256'],'review_snapshot':digest(report),'is_mock':False}
                if c['section']=='survey':
                    # Accepted fixtures belong to the exact package containing the reviewed DOM.
                    section = 'fixtures' if promote or not c['approved'] else 'fixture_decisions'
                    save(target,current,section,c['id'],candidate.stamp | receipt)
            capture_ids = {item['capture_id'] for item in report['items'] if item['section']=='captures'}
            for key in sorted(capture_ids):
                checked = [c for item,c in zip(report['items'],choices,strict=True) if item.get('capture_id')==key]
                old = records(root,review,'captures')[key][1]
                receipt = {'reviewer':reviewer,'order_reviewed':all(c['approved'] for c in checked),
                           'product_decisions':checked,'review_snapshot':digest(report)}
                save(root,review,'captures',key,old | receipt)
            if capture_ids and not switched:
                current['captures']=review['captures']
            current['reviewer']=reviewer
            write_json(target/'review.json',current)
            if switched:
                write_json(root/'review.json',review)
                active = releases/'active.json'
                state = json.loads(active.read_bytes()) if active.exists() else {}
                write_json(active,state | {package.config.id:candidate.sha256})
        return candidate.stamp | {'reviewed':len(choices),'approved':sum(c['approved'] for c in choices)}
