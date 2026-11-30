"""Read-only review presentation and adoption of receipt-bound historical candidates."""
import base64
import json
from pathlib import Path

from .domain import AgentError
from .pipeline_collection import read_receipt
from .skill_release import check, open_review
from .storage import atomic_write, canonical, digest, file_hash
from .visual_distill import inventory, package_files


def find_review(store,job,ident=None):
    rows = store.records(job,'skill_reviews')
    if ident:rows = [r for r in rows if r['id']==ident]
    if not rows and not ident and (manual:=store.get(job,'visual_manual_fields','current')):
        return {'manual':manual,'job':job,'id':'manual-'+job}
    if not rows and not ident:
        run=store.db.execute("SELECT status,reason,snapshot FROM runs WHERE id=?",(job,)).fetchone()
        if run and run['status'] in ('waiting_input','failed') and json.loads(run['snapshot']).get('stage_owner') in ('acceptance','distill'):
            return {'blocked':run['reason'],'job':job,'id':'wait-'+job}
    if not rows:raise AgentError('该任务没有 Skill 审核快照')
    return max(rows,key=lambda r:(r['snapshot']['round'],r['snapshot']['attempt'],len(r['id'])))


def adopt(store,path):
    path = Path(path).resolve()
    for row in store.db.execute("""SELECT id,snapshot,config FROM runs
        WHERE json_extract(snapshot,'$.stage_owner')='acceptance' ORDER BY created_at DESC"""):
        job = row['id']
        snap = json.loads(row['snapshot'])
        receipt = snap['distilled']
        if path not in (Path(receipt['path']),Path(receipt['path']).parent) and not path.is_dir():continue
        handoff = read_receipt(receipt)
        if path not in (Path(receipt['path']),Path(handoff['root'])):continue
        result=store.get(job,'visual_pipeline','result',{})
        if not result.get('report'):continue
        files = package_files(Path(handoff['root']))
        if inventory(files)!=handoff['files']:raise AgentError('候选文件与历史回执不符')
        report = read_receipt(result['report'])
        if report['skill_sha256']!=handoff['skill_sha256']:raise AgentError('验收报告与候选不匹配')
        if existing:=store.get(job,'skill_reviews','review-'+job):
            return find_review(store,job)
        from .pipeline_collection import load_collection
        data=load_collection(snap['collection'],verify_images=False)
        issues=check(files,handoff | {'assets':data['assets'],'name':Path(handoff['root']).name},'visual')
        if issues:report=report | {'passed':False,'sample_only':False,'issues':issues}
        fidelity=Path(result['report']['path']).with_name('FIDELITY.md')
        with store.transaction():
            return open_review(store,snap['collection_run'],{'review_id':'review-'+job,'run_id':job,'profile':'visual',
                'root':handoff['root'],'files':handoff['files'],'skill_sha256':handoff['skill_sha256'],
                'revision':snap['revision'],'round':0,'attempt':snap['attempt'],'mode':'initial','collection':snap['collection'],
                'distilled':receipt,'report':report,'report_receipt':result['report'],'fidelity_sha256':file_hash(fidelity),
                'is_mock':bool(report.get('is_mock') or json.loads(row['config'])['execution']=='mock')})
    if not path.is_dir():raise AgentError('找不到与冻结回执相符的候选，请核对数据目录')
    files=package_files(path)
    index=json.loads(files.get('references/rules.json',files.get('references/provenance.json',b'{}')))
    import yaml
    fields=yaml.safe_load(files['SKILL.md'].decode().split('---\n',2)[1])
    if not (index.get('is_mock') is True or fields.get('metadata',{}).get('is_mock') is True):
        raise AgentError('真实候选必须提供与采集和验收绑定的蒸馏回执')
    sha=digest(inventory(files))
    job='adopt-'+sha[:24]
    with store.transaction():
        return open_review(store,job,{'review_id':'review-'+job,'run_id':job,'profile':'visual','root':str(path),
            'files':inventory(files),'skill_sha256':sha,'revision':0,'round':0,'attempt':0,'mode':'initial',
            'collection':None,'report':{'passed':False,'layers':[],'scores':[]},'is_mock':True})


def recheck(path, mapping_directory=None):
    path=Path(path).resolve()
    files=package_files(path)
    context={'name':path.name}
    profile='visual' if 'references/blueprint.json' in files else 'learning'
    if profile=='visual':
        from .visual_distill import skill_version
        jobs=next((p for p in path.parents if p.name=='jobs'),None)
        source=path.parent/'distill-handoff.json'
        if jobs and not source.is_file():
            version=skill_version(files)
            source=next((f for f in jobs.glob('*/pipeline/**/distill-handoff.json')
                         if json.loads(f.read_bytes()).get('skill_sha256')==version),source)
        if source.is_file():
            context.update(json.loads(source.read_bytes()))
            if jobs:
                for manifest in jobs.glob('*/pipeline/**/collection-handoff.json'):
                    data=json.loads(manifest.read_bytes())
                    if data.get('collection_sha256')==context.get('collection_sha256'):
                        context.update(assets=data['assets'],occurrences=data['occurrences'])
                        break
    report={'profile':profile,'issues':check(files,context,profile)}
    if mapping_directory is not None:
        from .measurement_mapping import mapping
        if profile!='visual' or 'skill_sha256' not in context or inventory(files)!=context['files'] or skill_version(files)!=context['skill_sha256']:
            raise AgentError('归并表需要与冻结回执一致的视觉候选')
        proposal=mapping(json.loads(files['references/research/observations.json']),context['skill_sha256'])
        output=Path(mapping_directory).resolve()/(context['skill_sha256']+'.json')
        if output.is_relative_to(path):raise AgentError('归并表须保存到冻结候选目录之外')
        output.parent.mkdir(parents=True,exist_ok=True)
        if not output.exists():
            with output.open('x',encoding='utf-8') as stream:json.dump(proposal,stream,ensure_ascii=False,indent=2)
        saved=json.loads(output.read_bytes())
        if saved.get('skill_sha256')!=context['skill_sha256']:raise AgentError('已有归并表不属于该候选')
        from collections import Counter
        counts={k:dict(Counter(r['values'][k] for r in saved['rows'] if r['values'][k])) for k in proposal['options']}
        report.update(skill_sha256=context['skill_sha256'],measurement_map=str(output),measurements=len(saved['rows']),
                      unresolved_images=sum(None in r['values'].values() for r in saved['rows']),counts=counts)
    return report


def next_review(store,row):
    if 'manual' in row or 'blocked' in row:return {'message':'任务等待处理，请打开工作台查看。'}
    job=row['snapshot']['run_id']
    again=store.get(job,'skill_reviews',row['id']+'-next')
    if again:return {'review':again['id'],'run':job}
    run_id=(row.get('result') or {}).get('run_id',job)
    run=store.db.execute('SELECT status,reason FROM runs WHERE id=?',(run_id,)).fetchone()
    if run and run['status'] in ('failed','cancelled','waiting_input'):
        message={'failed':'本轮补蒸馏失败，请在工作台展开任务详情核对原因。',
                 'cancelled':'本轮补蒸馏已取消，请在工作台查看任务记录。',
                 'waiting_input':'本轮补蒸馏等待处理，请在工作台打开任务并选择下一步。'}[run['status']]
        return {'message':message}
    return {}


def second_estimates(store,snap,config):
    from .review_forecast import learning_work,visual_work
    if snap['profile']=='visual':
        from .skill_revision import review_checks,self_check,targets
        from .pipeline_collection import load_collection
        if not snap.get('collection'):return {}
        files=package_files(Path(snap['root']))
        data=load_collection(snap['collection'],verify_images=False)
        allowed=targets(files)
        items=self_check(files,review_checks(files,snap,data),assets=data['assets'])
        def work(selected,calls):
            return visual_work(files,data,selected,calls,min(2,config.store_skill_autofix_rounds))
    else:
        from .learning_review import learning_targets,learning_self_items
        allowed=learning_targets(store.get(snap['run_id'],'learning_reviews',snap['learning_review']))
        items=learning_self_items(snap)
        def work(selected,calls):
            return learning_work(store,snap['run_id'],config,selected,calls)
    units={}
    for key,groups in [('upper',work(allowed,2)),('self',work({i['target'] for i in items if i['target'] in allowed},0))]:
        units[key]={t:n for tasks in groups.values() for t,n in tasks.items() if n}
    return units


def presentation(store,row):
    if 'blocked' in row:
        reason=row['blocked']
        budget=reason in ('stage_forecast_exceeded','model_budget_exceeded')
        summary='预计用量超过当前预算，请核对预算后再决定是否继续。' if budget else '蒸馏或验收尚未完成，请展开详情核对原因。'
        return {'title':'任务等待处理','blocked':summary,'detail':store.get(row['job'],'waiting','current',{}).get('message',reason),
                'job':row['job'],'review_id':row['id'],'actions':[]}
    if 'manual' in row:
        from .visual_wait import choices
        from .model_budget import ModelLedger
        notice=row['manual']
        return {'wait_hash':digest(notice),'used_tokens':ModelLedger(store).total_tokens(row['job'])['used'],
                'choices':choices(notice),'manual':row['manual'],'job':row['job'],'review_id':row['id'],'actions':[],'title':'蒸馏字段需人工补充'}
    snap=row['snapshot']
    if digest(snap)!=row['hash']:raise AgentError('审核快照哈希不匹配')
    root=Path(snap['root'])
    contents={}
    for name,sha in snap['files'].items():
        f=(root/name).resolve()
        if not f.is_relative_to(root.resolve()) or file_hash(f)!=sha:raise AgentError('审核文件已变化')
        if name.endswith('/holdout.json'):contents[name]={'text':'留出答案已封存。文件 SHA-256 '+sha}
        elif name.lower().endswith(('.jpg','.jpeg','.png','.webp')):
            mime='jpeg' if name.lower().endswith(('.jpg','.jpeg')) else name.rsplit('.',1)[1]
            contents[name]={'image':'data:image/'+mime+';base64,'+base64.b64encode(f.read_bytes()).decode()}
        else:
            try:contents[name]={'text':f.read_text()}
            except UnicodeDecodeError:contents[name]={'text':'二进制文件 · SHA-256 '+sha}
    report=snap['report']
    history=store.get(snap['lineage'],'skill_lineage',snap['lineage'])
    previous=next((v for v in reversed(history) if v['skill_sha256']==snap.get('parent_sha256')),None)
    diff=[]
    if previous:
        parent=find_review(store,previous['run_id'],previous['review_id'])['snapshot']['files']
        diff=sorted(k for k in parent.keys()|snap['files'].keys() if parent.get(k)!=snap['files'].get(k))
    estimate={}
    from .domain import AgentConfig
    from .learning_forecast import calibrated_unit
    raw=store.db.execute('SELECT config FROM jobs WHERE id=?',(snap['run_id'],)).fetchone()
    config=AgentConfig.model_validate(json.loads(raw[0])) if raw else None
    second=second_estimates(store,snap,config) if config and 'second' in snap['actions'] else {}
    if config and config.learning_optimization and config.learning_optimization.forecast and config.model_budget:
        from math import ceil
        from .domain import NeedsInput
        from .learning_forecast import workload
        try:
            if snap['profile']=='visual':
                from .pipeline_collection import load_collection
                data=load_collection(snap['collection'],verify_images=False)
                held=len(read_receipt(snap['distilled'])['holdout'])
                measured=ceil((len(data['assets'])-held)/4)+ceil(held/4)
                stages={'visual_measure':measured,'visual_rules':1,'visual_style_rules':1,'visual_inference':1,'visual_author':1,'visual_cards':1,
                        'visual_load':1,'visual_answer':4*held,'visual_grade':held,'visual_boundary':1}
                reuse_task='visual_measure'
            else:
                stages={}
                for group in workload(store,snap['run_id'],config).values():
                    for task,count in group.items():stages[task]=stages.get(task,0)+count
                reuse_task='observe'
            tasks=set(stages) | set(second.get('upper',{}))
            costs={k:calibrated_unit(store,config,k)['amount']/1e9 for k in tasks}
            total=sum(costs[k]*ceil(n*config.learning_optimization.forecast.retry_factor) for k,n in stages.items())
            measurements=costs.get(reuse_task,0)*ceil(stages.get(reuse_task,0)*config.learning_optimization.forecast.retry_factor)
            estimate={'currency':config.model_budget.currency,'units':costs,'fresh':total,'reuse':max(0,total-measurements)}
        except NeedsInput as exc:
            estimate={'reason':str(exc)}
    if config and config.learning_optimization and config.learning_optimization.forecast:
        estimate['retry_factor']=config.learning_optimization.forecast.retry_factor
    from .skill_revision import target_label
    awaiting=row['status']=='decided' and (row.get('decision') or {}).get('action')=='second'
    simple=snap['profile']=='visual' and not snap.get('pilot')
    handoff=read_receipt(snap['distilled']) if snap.get('distilled') else {}
    inferred=contents.get('references/research/inferred.json')
    return {'simple':simple,'scene_status':report.get('scene_adaptation',{}).get('status',''),'inferred_count':len(json.loads(inferred['text'])) if inferred else 0,
            'resolutions':store.records(handoff.get('distill_job') or handoff.get('generation_job') or snap['run_id'],'visual_wait_history'),
            'estimate':estimate | {'second':second},'planning':awaiting and not store.get(snap['run_id'],'skill_reviews',row['id']+'-next'),
            'notice':snap.get('notice',''),'previous_opinion':snap.get('previous_opinion'),'job':snap['run_id'],'review_id':row['id'],'hash':row['hash'],'title':root.name,
            'actions':snap['actions'] if row['status']=='pending' else [],'files':contents,'is_mock':snap['is_mock'],
            'status':row['status'],'plan':[i | {'target_label':target_label(i['target'])} for i in snap.get('plan',[])],'layers':report['layers'],'issues':list({(i['code'],i['message']):i for i in report.get('issues',[])}.values()),
            'scores':[{k:r[k] for k in ('skill','baseline')} for r in report.get('scores',[])],
            'invalid_questions':report.get('invalid_questions',[]),
            'manual_conditions':[i['message'] for i in report.get('issues',[]) if i['code']=='manual_condition'],
            'difference':report.get('score_difference'),'sample':snap['blind_sample'],'ack':bool(report.get('sample_only')),'history':history,'diff':diff,
            'legacy':snap['profile']=='visual' and 'references/research/author.json' not in contents,'pilot':bool(snap.get('pilot'))}


def export_page(store,row):
    model=presentation(store,row)
    directory=store.root/'skill-reviews'/row['id']
    assets=Path(__file__).with_name('workbench')
    html=(assets/'skill-review.html').read_text()
    html=html.replace('<link rel="stylesheet" href="/ui/skill-review.css">','<style>'+(assets/'skill-review.css').read_text()+'</style>')
    html=html.replace('<script src="/ui/skill-review.js" defer></script>','<script id="snapshot" type="application/json">'+
                      canonical(model).replace('<','\\u003c')+'</script>')
    html=html.replace('</body>','<script>'+(assets/'skill-review.js').read_text()+'</script></body>')
    path=directory/'review.html'
    atomic_write(path,html.encode())
    return {'file':str(path),'run_id':model['job'],'review_id':row['id'],'actions':model['actions']}
