"""Queue-backed stage ownership and immutable handoffs for newly submitted albums."""
import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path

from .domain import AgentConfig, AgentError, NeedsInput
from .pipeline_collection import collect_handoff, freeze_file, load_collection, read_receipt
from .storage import canonical, digest, file_hash

KEY = 'visual_pipeline'
ALLOWED = {'collection':{'collect'},'distill':{'visual_review_plan','visual_measure','visual_rules','visual_style_rules','visual_inference','patch_style','visual_author','visual_cards'},
           'acceptance':{'visual_load','visual_answer','visual_grade','visual_boundary'},'generation':{'render','analyze_target'}}
SETTINGS = {'visual_review_plan':'author','visual_measure':'observe','visual_inference':'synthesize','visual_rules':'synthesize','visual_style_rules':'synthesize','visual_author':'author','visual_cards':'author',
            'visual_load':'author','visual_answer':'author','visual_grade':'author','visual_boundary':'author'}


def authorize(store, job, owner, command):
    row = store.db.execute("SELECT snapshot,config FROM runs WHERE id=?",(job,)).fetchone()
    if row:
        actual = stage_owner({'snapshot':json.loads(row['snapshot'] or '{}'),'config':json.loads(row['config'])})
        if actual and actual!=owner:
            store.event(job,actual,'worker_command_denied',{'command':command,'claimed_owner':owner})
            raise AgentError(f'{actual} Worker 无权使用 {owner} 身份')
    if command not in ALLOWED[owner]:
        store.event(job,owner,'worker_command_denied',{'command':command})
        raise AgentError(f'{owner} Worker 无权执行 {command}')


def set_record(store, job, kind, key, value):
    # Also used under Scheduler.finish and Service.write; never commit the enclosing transaction.
    store.db.execute('INSERT INTO records VALUES(?,?,?,?) ON CONFLICT(job,kind,key) DO UPDATE SET data=excluded.data',
                     (job,kind,key,canonical(value)))


def enqueue(store, source, owner, config, snapshot):
    ident = 'run-'+digest([source['id'],owner,snapshot])[:24]
    snapshot = snapshot | {'stage_owner':owner,'scope':source['snapshot']['scope'],'items':[]}
    store.db.execute("""INSERT OR IGNORE INTO runs(id,task_id,scope_id,batch_id,config,mode,brief,status,created_at,snapshot)
        VALUES(?,?,?,?,?,'product_art','','queued',?,?)""",(ident,source['task_id'],source['scope_id'],source['batch_id'],
        canonical(config),time.time(),canonical(snapshot)))
    return ident


def configuration_file(root):
    from .collection_handoff import AUTO_CONFIG
    return Path(os.environ.get('VSA_AUTO_DISTILL_CONFIG') or root/AUTO_CONFIG)


def configured(root, *, learning, config=None):
    if config is None:
        path = configuration_file(root)
        if not path.is_file():
            raise NeedsInput('pipeline_config','缺少 auto-distill.json 模型与预算配置')
        from .production import production_config
        config = production_config(path)
    data = config.model_dump()
    data.update(collection_only=False, collect_full_reference_set=False,platform_options={},platform_adapter='mock',
                controlled_production=False,require_learning_review=False,skill_main_only=False,image_set_batches=None,
                learning_only=learning,production_workflow_version=2)
    if learning:
        data.update(image_budget=None,image_set_version=None,image_adapter='mock' if config.execution=='mock' else 'disabled')
        data['limits']['image_calls'] = 0
    policy = data.get('learning_optimization')
    if policy:
        if learning:policy['budgets']['render'] = {'tokens':0,'requests':0,'amount':'0'}
        for task, alias in SETTINGS.items():
            # Album observation and visual measurement both inspect four individually supplied frames.
            if task=='visual_measure' and policy.get('batch_size')==4 and 'observe_collection' in policy['stages']:
                alias='observe_collection'
            policy['stages'].setdefault(task,policy['stages'][alias])
            forecast = policy.get('forecast')
            if forecast and alias in forecast['unit_estimates']:
                forecast['unit_estimates'].setdefault(task,forecast['unit_estimates'][alias])
    return AgentConfig.model_validate(data).model_dump()


def stage_owner(run):
    return (run.get('snapshot') or {}).get('stage_owner') or (
        'collection' if run['config'].get('collection_only') and run['config']['platform_options'].get('visual_pipeline')==1 else None)


def execute(agent, run, session):
    from .adapters import Tools
    from .collection_recovery import collect_only
    from .pi_runtime import PiRuntime
    from .skill_acceptance import acceptance
    from .visual_distill import distill, package_files
    store, job, snap = agent.store, run['id'], run['snapshot']
    owner = stage_owner(run)
    directory = store.root/'jobs'/job/'pipeline'
    if owner in ('distill','acceptance'):
        directory = directory/f"round-{snap.get('round',0)}"/f"attempt-{snap.get('attempt',0)}"
    cmd = run['command']
    if cmd and cmd['kind']=='budget':
        if not cmd.get('applied'):
            agent._apply_limits(job,**cmd['payload'])
        run['config']=store.job(job)['config']
        with store.db:
            store.db.execute('UPDATE runs SET config=? WHERE id=?',(canonical(run['config']),job))
    elif cmd and cmd['kind']=='model_budget':
        if not cmd.get('applied'):
            agent._apply_model_budget(job,**cmd['payload'])
    elif cmd and cmd['kind'] not in {'resume','production_start'}:
        if not (owner=='generation' and cmd['kind'] in {'reconcile','poll_image'}):
            authorize(store,job,owner,cmd['kind'])
    if owner=='collection':
        authorize(store,job,owner,'collect')
        collect_only(store,run,session=session)
        receipt = collect_handoff(store.get(job,'reference_sets','complete'),directory)
        integrity = read_receipt(receipt)['integrity']
        if not integrity['passed']:
            return {'status':'failed','reason':'；'.join(integrity['reasons']),'collection':receipt}
        load_collection(receipt,verify_images=False)
        return {'status':'completed','pipeline_state':'collected','collection':receipt,'next_config':configured(store.root,learning=True)}
    if not store.db.execute('SELECT 1 FROM jobs WHERE id=?',(job,)).fetchone():
        store.create(job,run['config'],{'queue_run':job,'seed':snap['scope']['brand'],'target':snap.get('target'),
                     'batch_inputs':[],'pipeline_owner':owner})
    store.status(job,'running')
    config = AgentConfig.model_validate(run['config'])
    request=read_receipt(snap['feedback']) if owner=='distill' and snap.get('feedback') else None
    planning=request is not None and 'opinion' in request
    rounds=min(config.store_skill_autofix_rounds,max(0,2-snap.get('autofix_used',0)))
    if not planning and config.learning_optimization and config.learning_optimization.forecast:
        from math import ceil
        from .pipeline_collection import album_sequence
        from .visual_distill import partition
        data = load_collection(snap['collection'],verify_images=False)
        sealed = snap.get('holdout')
        handoff = snap.get('distilled') if owner == 'acceptance' else snap.get('previous') or snap.get('measurements')
        if handoff:
            sealed = read_receipt(handoff)['holdout']
        h = len(partition(data, sealed=sealed))
        units = ceil((len(data['assets'])-h)/4) + ceil(h/4)
        if owner=='distill' and snap.get('previous') and snap.get('feedback'):
            sequence = album_sequence(data)
            positions = read_receipt(snap['feedback']).get('slots',[])
            units = ceil(len({sequence[n-1]['sha256'] for n in positions if 1<=n<=len(sequence)})/4)
        if owner=='distill' and snap.get('measurements'):units=0
        approved = store.get(job,KEY,'command',{}) if owner=='generation' else {}
        work = {'distill':{'visual_rules':1,'visual_inference':1,'visual_style_rules':1,'patch_style':1+config.store_skill_autofix_rounds,'visual_author':1,'visual_cards':1},'collection_analysis':{'visual_measure':units}} if owner=='distill' else (
            {'eval':{'visual_load':1,'visual_answer':h*4,'visual_grade':h,'visual_boundary':1}} if owner=='acceptance' else
            {'render':{'render_image':approved['end']},'distill':{'analyze_target':int(snap['overlays']['use_detected'])}})
        if owner=='distill' and snap.get('scope_plan'):
            scope=snap['scope_plan']
            work['distill']={'visual_rules':int(scope['rules']),'visual_inference':(1+rounds)*int(bool(scope['rules'] or scope['inferred'])),'visual_style_rules':int(scope['rules']),
                            'patch_style':(1+config.store_skill_autofix_rounds)*int(scope['rules']),
                            'visual_cards':(1+rounds)*int(bool(scope['slots'] or scope['cards'])),'visual_author':int(bool(scope['sections']))}
        store.put(job,'learning_forecast_work','current',{'workload':work})
    tools = Tools(store,job,config)
    pi = PiRuntime(store,job,config,agent.project,tools)
    rework=store.get(job,'visual_rule_revision','current') if owner=='distill' else None
    if rework and rework['collection']!=snap['collection']['sha256']:raise AgentError('规则修订与冻结图册不一致')
    recovery=store.get(job,'visual_autofix_recovery','current') if owner=='distill' else None
    def model(key, task, payload):
        authorize(store,job,owner,task)
        if owner=='acceptance' and snap.get('resume_answers_from') and task in ('visual_load','visual_answer'):
            from .skill_acceptance import replay_evaluation_answer
            return replay_evaluation_answer(store,snap['resume_answers_from'],job,key,task,payload,pi.profile(task).model_id)
        if rework:
            if task=='visual_measure':
                cached=store.db.execute("SELECT result FROM stages WHERE job=? AND key=? AND status='succeeded'",(job,key)).fetchone()
                if not cached or digest(json.loads(cached[0]))!=rework['measurements'].get(key):
                    raise AgentError('新规则版本缺少同批原图已通过的测量')
            else:key=key+f"-rule-rev-{rework['revision']}"
        replay=recovery and recovery.get('render_cached')
        if recovery and ((replay and key!=recovery['rejected']['key']) or task in ('visual_measure','visual_rules','visual_style_rules')):
            cached=store.db.execute("SELECT result FROM stages WHERE job=? AND key=? AND status='succeeded'",(job,key)).fetchone()
            if not cached or digest(json.loads(cached[0]))!=(replay or recovery['cached']).get(key) or recovery['collection']!=snap['collection']['sha256']:
                raise AgentError('补丁恢复所绑定的测量或规则回执已变化')
        if task!='patch_style' or not key.startswith('visual-standard-store-autofix-') or payload.get('consolidation_groups'):
            return pi.run(key,task,payload)
        from .model_recovery import rejected_autofix
        from .store_skill_quality import RejectedAutofix
        def check_rejection():
            rejected=rejected_autofix(store,job,key)
            if recovery and recovery['rejected']['key']==key and recovery['rejected']!=rejected:
                raise AgentError('已绑定的补丁拒绝回执已变化')
            if rejected:
                if digest(payload['style'])!=rejected['style_sha256'] or digest(payload['feedback_items'])!=rejected['feedback_sha256']:
                    raise AgentError('规则补丁恢复输入已变化')
                raise RejectedAutofix(rejected)
        check_rejection()
        try:return pi.run(key,task,payload)
        except (AgentError,ValueError):
            check_rejection()
            raise
    try:
        if owner=='distill':
            feedback = request
            if feedback and feedback['skill_sha256']!=read_receipt(snap['previous'])['skill_sha256']:
                raise AgentError('补蒸馏请求版本冲突')
            revision=rework['revision'] if rework else snap['revision']
            output=directory/f'rule-revision-{revision}' if rework else directory
            if recovery and recovery.get('render_cached'):
                output=output/('render-'+digest(recovery['render_cached'])[:16])
            if feedback and 'opinion' in feedback:
                from .skill_revision import resolve_plan,scope_for,targets
                from .visual_distill import inventory
                parent=read_receipt(snap['previous'])
                frozen=package_files(Path(parent['root']))
                if inventory(frozen)!=parent['files']:raise AgentError('补蒸馏来源已变化')
                from .review_forecast import call_limit,visual_work
                allowed=feedback.get('allowed') or targets(frozen)
                data=load_collection(snap['collection'],verify_images=False)
                def forecast(selected,calls,phase):
                    work=visual_work(frozen,data,selected,calls,rounds)
                    saved={'phase':phase,'workload':work}
                    if phase=='before_plan' and calls:saved['planning_workload']={'distill':{'visual_review_plan':calls}}
                    saved['request_ceiling']=call_limit(config,saved.get('planning_workload',work))
                    store.put(job,'learning_forecast_work','current',saved)
                    return {task:count for group in work.values() for task,count in group.items()}
                receipt=store.get(job,KEY,'review_plan')
                if receipt:
                    outcome=read_receipt(receipt)
                else:
                    opinion=bool(feedback['opinion'].strip())
                    forecast(allowed if opinion else [i['target'] for i in feedback['self_items']],2 if opinion else 0,'before_plan')
                    outcome=resolve_plan(model,feedback,allowed)
                    scope=scope_for(outcome['plan'])
                    directory_for_plan=store.root/'jobs'/snap['collection_run']/'pipeline'/f"round-{snap['round']}"
                    path=(Path(snap['feedback']['path']).parent/'unresolved.json' if outcome['state']=='plan_unresolved'
                          else directory_for_plan/'plan.json')
                    outcome.update(scope=scope,slots=scope['slots'],skill_sha256=parent['skill_sha256'])
                    receipt=freeze_file(path,outcome)
                    store.put(job,KEY,'review_plan',receipt)
                limits=forecast([i['target'] for i in outcome['plan']],outcome['planner_calls'],'planned')
                if outcome['state']=='plan_unresolved':
                    return {'status':'completed','pipeline_state':'plan_unresolved','reason':outcome['reason'],'feedback':receipt}
                feedback=outcome
            else:
                receipt=snap.get('feedback')
            plan_receipt=receipt
            def scoped_model(key,task,payload):
                if limits.get(task,0)<=0:raise AgentError('调用超出冻结计划的工作量 '+task)
                limits[task]-=1
                return model(key,task,payload)
            receipt = distill(snap['collection'],output,scoped_model if planning else model,store=store,job=job,rounds=rounds,revision=revision,
                              previous=snap.get('previous'),feedback=feedback,scope=(feedback or {}).get('scope') or snap.get('scope_plan'),measurements=snap.get('measurements'),sealed=snap.get('holdout'),
                              complete_evaluation=snap.get('complete_evaluation',False))
            used=snap.get('autofix_used',0)+len(store.records(job,'auto_revisions'))+len(store.records(job,'rejected_visual_autofixes'))
            return {'status':'completed','pipeline_state':'distilled','distilled':receipt,'revision':revision,'autofix_used':used,**({'plan_notice':feedback['notice']} if feedback and feedback.get('notice') else {}),**({'feedback':plan_receipt,'scope_plan':feedback['scope']} if plan_receipt and 'scope' in feedback else {})}
        if owner=='acceptance':
            from .model_budget import ModelLedger
            distill_job=read_receipt(snap['distilled']).get('distill_job')
            def used_tokens():
                ledger=ModelLedger(store)
                return sum(ledger.total_tokens(ident)['used'] for ident in {job,distill_job} if ident)
            receipt = acceptance(snap['collection'],snap['distilled'],directory,model,
                date=datetime.fromtimestamp(run['created_at'],timezone.utc).isoformat(),
                model_name=config.text_model.model_id if config.text_model else config.model_id,shuffle_seed=job,
                complete_evaluation=snap.get('complete_evaluation',False),main_resources_only=snap.get('main_resources_only',False),token_usage=used_tokens)
            report = read_receipt(receipt)
            version = read_receipt(snap['distilled'])
            from .skill_revision import build_plan, scope_for, self_check, targets
            files = package_files(Path(version['root']))
            base = {'status':'completed','report':receipt,'version':version['skill_sha256'],'distilled':snap['distilled'],
                    'fidelity_sha256':file_hash(directory/'FIDELITY.md')}
            if report['passed'] or report.get('sample_only') or max(snap['attempt'],snap.get('autofix_used',0))>=2 or version.get('exhausted_issues'):
                return base | {'pipeline_state':'awaiting_review'}
            plan = build_plan(self_check(files,report,automatic=True),targets(files))
            if not plan:return base | {'pipeline_state':'awaiting_review'}
            scope = scope_for(plan)
            request = freeze_file(directory/'redistill-request.json',{'skill_sha256':version['skill_sha256'],'slots':scope['slots'],
                                  'scope':scope,'plan':plan,'source':'acceptance'})
            return base | {'pipeline_state':'skill_rejected','feedback':request,'reason':report['layers'][-1]['reason']}
        if owner=='generation':
            from .pipeline_generation import render_batch
            return render_batch(store,run,tools,model)
        raise AgentError('未知 Worker')
    finally:
        pi.close()


def finish(store, run, result, status, reason):
    """Commit the next claimable run in the transaction finalizing its predecessor."""
    owner = stage_owner(run)
    if not owner:
        if status=='waiting_input' and reason=='learning_review':
            from .learning_review import reopen_unresolved
            reopen_unresolved(store,run['id'])
        return
    job,snap = run['id'],run['snapshot']
    root = snap.get('collection_run',job)
    state = result.get('pipeline_state') if status=='completed' else None
    if not state:
        state = status
        if result['status']=='failed' and status in {'failed','waiting_input'}:
            state = {'collection':'collection_incomplete','distill':'distill_failed'}.get(owner,status)
    row = {'stage_owner':owner,'state':state,'reason':result.get('reason') if result['status']=='failed' else reason,'run_id':job,
           'collection_run':root,'brand':snap['scope']['brand'],'is_mock':run['config']['execution']=='mock'}
    row.update({k:result[k] for k in ('report','version','package','fidelity_sha256','collection','distilled','feedback','batch') if k in result})
    set_record(store,job,KEY,'result',row)
    if status!='completed':return
    store.db.execute('UPDATE jobs SET status=?,reason=? WHERE id=?',(status,reason,job))
    if owner=='distill' and snap.get('review_id') and state in ('plan_unresolved','distilled'):
        from .skill_release import reopen_review
        retry=reopen_review(store,snap['review_job'],snap['review_id'],'second',read_receipt(result['feedback']))
        if state=='plan_unresolved':
            set_record(store,job,KEY,'result',row | {'review_job':snap['review_job'],'review_id':retry['id'],'reason':result['reason']})
    if state=='batch_ready':set_record(store,job,KEY,'last_batch',result['batch'])
    common = {'collection_run':root,'collection':snap.get('collection',result.get('collection')),
              'revision':result.get('revision',snap.get('revision',0)),'attempt':snap.get('attempt',0)}
    for field in ('round','mode','parent_sha256','scope_plan','feedback','feedback_sha256','autofix_used','plan_notice','complete_evaluation','main_resources_only'):
        if field in result or field in snap:common[field]=result[field] if field in result else snap[field]
    if owner=='acceptance' and state in ('awaiting_review','skill_rejected'):
        from .skill_release import open_review
        version=read_receipt(snap['distilled'])
        report=read_receipt(result['report'])
        review=open_review(store,root,{'review_id':'review-'+job,'run_id':job,'profile':'visual','root':version['root'],
            'files':version['files'],'skill_sha256':version['skill_sha256'],'revision':common['revision'],
            'round':snap.get('round',0),'attempt':snap['attempt'],'mode':snap.get('mode','initial'),
            'parent_sha256':snap.get('parent_sha256'),'scope':snap.get('scope_plan',{}),'collection':snap['collection'],
            'distilled':snap['distilled'],'report':report,'report_receipt':result['report'],'fidelity_sha256':result['fidelity_sha256'],
            'feedback_sha256':snap.get('feedback_sha256') or (snap.get('feedback') or {}).get('sha256'),'plan':read_receipt(snap['feedback']).get('plan',[]) if snap.get('feedback') else [],
            'notice':snap.get('plan_notice',''),
            'is_mock':bool(report.get('is_mock') or row['is_mock']),'automatic':state=='skill_rejected'})
        set_record(store,job,KEY,'result',row | {'review_id':review['id']})
    if state=='collected':
        enqueue(store,run,'distill',result['next_config'],common)
    elif state=='distilled':
        enqueue(store,run,'acceptance',run['config'],common | {'distilled':result['distilled']})
    elif state=='skill_rejected':
        enqueue(store,run,'distill',run['config'],common | {'revision':common['revision']+1,'attempt':common['attempt']+1,
                'autofix_used':snap.get('autofix_used',snap['attempt'])+1,'previous':snap['distilled'],'feedback':result['feedback'],'mode':'auto','parent_sha256':result['version'],'scope_plan':read_receipt(result['feedback'])['scope']})
    elif state=='batch_ready' and result.get('repair'):
        from .pipeline_generation import queue_repair
        queue_repair(store,run,result['repair'])
