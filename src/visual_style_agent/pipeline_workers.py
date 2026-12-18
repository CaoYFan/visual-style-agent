"""Queue-backed stage ownership and immutable handoffs for newly submitted albums."""
import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path

from .codex_skill import write_store_package
from .domain import AgentConfig, AgentError, NeedsInput
from .pipeline_collection import collect_handoff, freeze_file, load_collection, read_receipt
from .storage import canonical, digest, file_hash

KEY = 'visual_pipeline'
# 验收 Worker 效果验收默认出图张数（auto-distill.json 不写 acceptance_render 时）。
DEFAULT_ACCEPTANCE_RENDER = 3
ALLOWED = {'collection':{'collect'},'distill':{'visual_measure','visual_rules','visual_author'},
           'acceptance':{'visual_load','visual_answer','visual_grade','visual_boundary','render'},'generation':{'render','analyze_target'}}
SETTINGS = {'visual_measure':'observe','visual_rules':'synthesize','visual_author':'author',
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


def run_id(source, owner, snapshot):
    return 'run-'+digest([source['id'],owner,snapshot])[:24]


def enqueue(store, source, owner, config, snapshot):
    ident = run_id(source, owner, snapshot)
    snapshot = snapshot | {'stage_owner':owner,'scope':source['snapshot']['scope'],'items':[]}
    store.db.execute("""INSERT OR IGNORE INTO runs(id,task_id,scope_id,batch_id,config,mode,brief,status,created_at,snapshot)
        VALUES(?,?,?,?,?,'product_art','','queued',?,?)""",(ident,source['task_id'],source['scope_id'],source['batch_id'],
        canonical(config),time.time(),canonical(snapshot)))
    return ident


def configured(root, *, learning):
    from .collection_handoff import AUTO_CONFIG
    path = Path(os.environ.get('VSA_AUTO_DISTILL_CONFIG') or root/AUTO_CONFIG)
    if not path.is_file():
        raise NeedsInput('pipeline_config','缺少 auto-distill.json 模型与预算配置')
    config = AgentConfig.model_validate_json(path.read_bytes())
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


def handoff_snapshot(run, result):
    """采集完整后交给蒸馏的快照；finish 与工作台「开始蒸馏」用同一份，保证排队幂等。"""
    snap = run['snapshot']
    return {'collection_run':snap.get('collection_run',run['id']),'collection':snap.get('collection',result.get('collection')),
            'revision':snap.get('revision',0),'attempt':snap.get('attempt',0)}


def pending_distill(store, run):
    """采集完整、但当时缺配置而没有排入蒸馏的运行，返回应排入的快照；否则返回 None。"""
    rec = store.get(run['id'],KEY,'result',{})
    if stage_owner(run)!='collection' or rec.get('state')!='collected':return None
    common = handoff_snapshot(run, rec)
    exists = store.db.execute('SELECT 1 FROM runs WHERE id=?',(run_id(run,'distill',common),)).fetchone()
    return None if exists else common


def waiting_for_config(store, run):
    """旧版本留下的：采集做完了，但因缺配置被挂成等待处理的采集运行。"""
    status = store.db.execute('SELECT status FROM runs WHERE id=?',(run['id'],)).fetchone()
    return (stage_owner(run)=='collection' and status is not None and status['status']=='waiting_input'
            and store.get(run['id'],'waiting','current',{}).get('reason')=='pipeline_config')


def resume_distill(store, run):
    """补上 auto-distill.json 后续跑蒸馏；重复调用返回同一个蒸馏运行。"""
    rec = store.get(run['id'],KEY,'result',{})
    if stage_owner(run)!='collection' or rec.get('state')!='collected':
        raise AgentError('只有「采集完整」的运行可以开始蒸馏')
    common = handoff_snapshot(run, rec)
    config = configured(store.root,learning=True)
    return enqueue(store,run,'distill',config,common)


REDISTILL_STATES = {('distill','distill_failed'),('acceptance','skill_blocked'),('acceptance','effect_failed')}


def can_redistill(store, run):
    rec = store.get(run['id'],KEY,'result',{})
    return ((stage_owner(run),rec.get('state')) in REDISTILL_STATES
            and not store.get(run['id'],KEY,'manual_redistill'))


def manual_redistill(store, run):
    """人工重新蒸馏：蒸馏失败、自动重蒸用完仍被拒、效果验收不通过时各排一个蒸馏运行。

    人工重蒸只给一次机会（attempt 记为 2），之后验收再被拒不会自动重蒸，避免额外费用；
    对同一个失败运行重复调用，返回同一个蒸馏运行。
    """
    from .effect_acceptance import FIDELITY_DIMENSIONS
    ident = run['id']
    done = store.get(ident,KEY,'manual_redistill')
    if done:return done['run_id']
    rec = store.get(ident,KEY,'result',{})
    owner, state, snap = stage_owner(run), rec.get('state'), run['snapshot']
    if (owner,state) not in REDISTILL_STATES:
        raise AgentError('只有蒸馏失败、验收未通过（自动重蒸已用完）或效果验收未通过的运行可以重新蒸馏')
    config = configured(store.root,learning=True)
    common = {'collection_run':snap.get('collection_run',ident),'collection':snap['collection'],
              'revision':snap.get('revision',0),'attempt':2,'manual_from':ident}
    if owner=='distill':
        new = common | {k:snap[k] for k in ('previous','feedback') if k in snap}
    elif state=='skill_blocked':
        new = common | {'revision':common['revision']+1,'previous':snap['distilled'],'feedback':rec['feedback']}
    else:
        verdict = read_receipt(rec['effect_verdict'])
        report = read_receipt(rec['effect'])
        slots = sorted({w['position'] for w in verdict['fidelity_failures']} |
                       {r['position'] for r in report['images'] if not r['passed']})
        if not slots:slots = sorted(r['position'] for r in verdict['scores'])
        request = freeze_file(store.root/'jobs'/ident/'pipeline'/'redistill-request.json',
                              {'skill_sha256':snap['version'],'slots':slots,'reason':'；'.join(verdict['reasons']),
                               'source':'effect','fidelity_dimensions':list(FIDELITY_DIMENSIONS)})
        new = common | {'revision':common['revision']+1,'previous':snap['distilled'],'feedback':request}
    target = enqueue(store,run,'distill',config,new)
    set_record(store,ident,KEY,'manual_redistill',{'run_id':target})
    return target


def rendering(run):
    """会提交图片的运行：工作台出图（generation）与验收 Worker 的效果验收出图。"""
    owner = stage_owner(run)
    return owner=='generation' or owner=='acceptance' and (run.get('snapshot') or {}).get('phase')=='effect'


def queue_effect(store, run, row, common):
    """Skill 通过验收后，按配置排一次效果验收出图；未配置出图数量时不出图、不产生图片费用。"""
    from .effect_acceptance import effect_target
    from .skill_layers import overlay_inputs
    try:
        config = configured(store.root,learning=False)
    except NeedsInput:
        return None
    value = config.get('acceptance_render')
    count = DEFAULT_ACCEPTANCE_RENDER if value is None else value
    if not count:return None
    if config.get('image_adapter')=='disabled':
        set_record(store,run['id'],KEY,'effect_skipped',{'reason':'未配置出图模型，效果验收没有出图'})
        return None
    data = load_collection(common['collection'],verify_images=False)
    handoff = read_receipt(run['snapshot']['distilled'])
    count = min(count,len(handoff['slots']))
    try:
        target,category,from_seed = effect_target(data)
        overlays = overlay_inputs(store.root,{'overlays':{'use_detected':False}},AgentConfig.model_validate(config))
    except AgentError as error:
        # 效果验收排不上不影响已发布的 Skill，只记录原因供工作台展示。
        set_record(store,run['id'],KEY,'effect_skipped',{'reason':str(error)})
        return None
    snap = common | {'phase':'effect','publication':run['id'],'version':row['version'],'distilled':run['snapshot']['distilled'],
                     'target':target,'category':category,'target_is_seed_product':from_seed,'main_count':len(handoff['slots']),
                     'total':count,'switches':{},'overlays':overlays,'colors':[],'request_id':digest([run['id'],row['version']])}
    ident = enqueue(store,run,'acceptance',config,snap)
    set_record(store,ident,KEY,'command',{'positions':list(range(1,count+1)),'publication':run['id'],'end':count})
    return ident


def effect_render(store, run, tools, model, directory):
    """效果验收出图：复用工作台的逐图位出图，再做自动检查，等待人工打分。"""
    from .effect_acceptance import build_report
    from .pipeline_generation import render_batch
    snap = run['snapshot']
    output = render_batch(store,run,tools,model)
    batch = output['batch']
    report = build_report(directory,run['id'],snap['version'],snap['target'],snap['category'],
                          snap.get('target_is_seed_product',False),batch,tools.config.width,tools.config.height)
    # 缺规则的图位如实记在报告里，不在效果验收中触发重蒸，避免越过蒸馏 Worker 的边界。
    return {'status':'completed','pipeline_state':'effect_review','batch':batch,'effect':report}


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
        if not (rendering(run) and cmd['kind'] in {'reconcile','poll_image'}):
            authorize(store,job,owner,cmd['kind'])
    if owner=='collection':
        authorize(store,job,owner,'collect')
        collect_only(store,run,session=session)
        receipt = collect_handoff(store.get(job,'reference_sets','complete'),directory)
        integrity = read_receipt(receipt)['integrity']
        if not integrity['passed']:
            return {'status':'failed','reason':'；'.join(integrity['reasons']),'collection':receipt}
        load_collection(receipt,verify_images=False)
        # 采集 Worker 只交付采集结果；蒸馏配置由调度器在交接时读取（finish）。缺配置时停在「采集完整」，
        # 补上配置后在工作台点「开始蒸馏」续跑，不再把已完成的采集挂成等待处理。
        return {'status':'completed','pipeline_state':'collected','collection':receipt}
    if not store.db.execute('SELECT 1 FROM jobs WHERE id=?',(job,)).fetchone():
        store.create(job,run['config'],{'queue_run':job,'seed':snap['scope']['brand'],'target':snap.get('target'),
                     'batch_inputs':[],'pipeline_owner':owner})
    store.status(job,'running')
    config = AgentConfig.model_validate(run['config'])
    if config.learning_optimization and config.learning_optimization.forecast:
        from math import ceil
        from .pipeline_collection import album_sequence
        from .visual_distill import partition
        data = load_collection(snap['collection'],verify_images=False)
        h = len(partition(data))
        units = ceil((len(data['assets'])-h)/4) + ceil(h/4)
        if owner=='distill' and snap.get('previous') and snap.get('feedback'):
            sequence = album_sequence(data)
            positions = read_receipt(snap['feedback']).get('slots',[])
            units = ceil(len({sequence[n-1]['sha256'] for n in positions if 1<=n<=len(sequence)})/4)
        approved = store.get(job,KEY,'command',{}) if rendering(run) else {}
        work = {'distill':{'visual_rules':1,'visual_author':1},'collection_analysis':{'visual_measure':units}} if owner=='distill' else (
            {'eval':{'visual_load':1,'visual_answer':h*2,'visual_grade':h,'visual_boundary':1}} if owner=='acceptance' and not rendering(run) else
            {'render':{'render_image':approved['end']},'distill':{'analyze_target':int(snap['overlays']['use_detected'])}})
        store.put(job,'learning_forecast_work','current',{'workload':work})
    tools = Tools(store,job,config)
    pi = PiRuntime(store,job,config,agent.project,tools)
    def model(key, task, payload):
        authorize(store,job,owner,task)
        return pi.run(key,task,payload)
    try:
        if owner=='distill':
            feedback = read_receipt(snap['feedback']) if snap.get('feedback') else None
            if feedback and feedback['skill_sha256']!=read_receipt(snap['previous'])['skill_sha256']:
                raise AgentError('补蒸馏请求版本冲突')
            receipt = distill(snap['collection'],directory,model,revision=snap['revision'],
                              previous=snap.get('previous'),feedback=feedback)
            return {'status':'completed','pipeline_state':'distilled','distilled':receipt}
        if owner=='acceptance' and snap.get('phase')=='effect':
            return effect_render(store,run,tools,model,directory)
        if owner=='acceptance':
            receipt = acceptance(snap['collection'],snap['distilled'],directory,model,
                date=datetime.fromtimestamp(run['created_at'],timezone.utc).isoformat(),
                model_name=config.text_model.model_id if config.text_model else config.model_id,shuffle_seed=job,
                grader_name=pi.profile('visual_grade').model_id)
            report = read_receipt(receipt)
            version = read_receipt(snap['distilled'])
            if report['passed']:
                files = package_files(Path(version['root']))
                files['FIDELITY.md'] = (directory/'FIDELITY.md').read_bytes()
                published = write_store_package(directory,Path(version['root']).name,files)
                return {'status':'completed','pipeline_state':'skill_accepted','report':receipt,'version':version['skill_sha256'],
                        'package':published,'fidelity_sha256':file_hash(directory/'FIDELITY.md')}
            reason = report['layers'][-1]['reason']
            slots = report.get('repair_slots',[])
            request = freeze_file(directory/'redistill-request.json',{'skill_sha256':version['skill_sha256'],'slots':slots,
                                  'reason':reason,'source':'acceptance'})
            return {'status':'completed','pipeline_state':'skill_rejected' if snap['attempt']<2 else 'skill_blocked',
                    'feedback':request,'report':receipt,'reason':reason}
        if owner=='generation':
            from .pipeline_generation import render_batch
            return render_batch(store,run,tools,model)
        raise AgentError('未知 Worker')
    finally:
        pi.close()


def finish(store, run, result, status, reason):
    """Commit the next claimable run in the transaction finalizing its predecessor."""
    owner = stage_owner(run)
    if not owner:return
    job,snap = run['id'],run['snapshot']
    root = snap.get('collection_run',job)
    state = result.get('pipeline_state') if status=='completed' else None
    if not state:
        state = status
        if result['status']=='failed' and status in {'failed','waiting_input'}:
            state = {'collection':'collection_incomplete','distill':'distill_failed'}.get(owner,status)
    row = {'stage_owner':owner,'state':state,'reason':result.get('reason') if result['status']=='failed' else reason,'run_id':job,
           'collection_run':root,'brand':snap['scope']['brand'],'is_mock':run['config']['execution']=='mock'}
    row.update({k:result[k] for k in ('report','version','package','fidelity_sha256','collection','distilled','feedback','batch','effect') if k in result})
    set_record(store,job,KEY,'result',row)
    if status!='completed':return
    store.db.execute('UPDATE jobs SET status=?,reason=? WHERE id=?',(status,reason,job))
    if state=='batch_ready':set_record(store,job,KEY,'last_batch',result['batch'])
    common = handoff_snapshot(run, result)
    if state=='collected':
        try:
            config = configured(store.root,learning=True)
        except NeedsInput as exc:
            set_record(store,job,KEY,'result',row | {'reason':str(exc)})
            return
        enqueue(store,run,'distill',config,common)
    elif state=='distilled':
        enqueue(store,run,'acceptance',run['config'],common | {'distilled':result['distilled']})
    elif state=='skill_rejected':
        enqueue(store,run,'distill',run['config'],common | {'revision':common['revision']+1,'attempt':common['attempt']+1,
                'previous':snap['distilled'],'feedback':result['feedback']})
    elif state=='skill_accepted':
        latest = store.get(root,KEY,'latest',{})
        if common['revision']>latest.get('revision',-1):
            set_record(store,root,KEY,'latest',{'run_id':job,'version':row['version'],'revision':common['revision']})
        queue_effect(store,run,row,common)
    elif state=='batch_ready' and result.get('repair'):
        from .pipeline_generation import queue_repair
        queue_repair(store,run,result['repair'])
