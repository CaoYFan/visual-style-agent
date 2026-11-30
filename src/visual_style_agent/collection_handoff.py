"""Hand completed workbench collections to the shared distillation and acceptance workers."""
from .platforms.contract import provenance
import copy
from decimal import Decimal
import json
import os
import time
from pathlib import Path

from .domain import AgentConfig, AgentError
from .frozen_platform import FROZEN_ADAPTER
from .storage import digest, file_hash

HANDOFF = 'distill'
MINIMUM_REFERENCES = 4
AUTO_CONFIG = 'auto-distill.json'
EFFECT = 'effect'
FINAL = {'completed', 'failed', 'cancelled'}


def collected_set(store, row):
    """The verified frozen set of a completed collection task, or an AgentError explaining why not."""
    if not row or not row['run_id']:raise AgentError('采集任务尚未完成，不能进入蒸馏。')
    run = store.db.execute('SELECT status,config FROM runs WHERE id=?', (row['run_id'],)).fetchone()
    if not run or run['status'] != 'completed' or not json.loads(run['config']).get('collection_only'):
        raise AgentError('采集任务尚未完成，不能进入蒸馏。')
    receipt = store.get(row['run_id'], 'reference_sets', 'complete')
    if not receipt:raise AgentError('采集结果缺少已冻结的商品集合。')
    manifest = Path(receipt['manifest'])
    if not manifest.is_file() or file_hash(manifest) != receipt['sha256']:
        raise AgentError('已采集的商品集合被改动，不能用于蒸馏。')
    document = json.loads(manifest.read_text())
    products = document.get('products', [])
    if document.get('status') != 'collected' or len(products) < MINIMUM_REFERENCES + 1:
        raise AgentError('已采集商品不足，不能用于蒸馏。')
    return provenance(document) | {'run_id': row['run_id'], 'manifest': str(manifest.resolve()), 'sha256': receipt['sha256'],
            'seed_url': products[0]['source_url'], 'product_count': len(products),
            'categories': sorted({p.get('category') or '' for p in products} - {''})}


def handoff_state(store, item_id):
    return store.get(item_id, 'collection_control', HANDOFF)


def distill_request(collected, config, *, brief='', target=None, product_info=None):
    """Build the production request; the frozen set fixes the product count, nothing is re-collected."""
    from .production import production_request
    data = (config.model_dump() if isinstance(config, AgentConfig) else dict(config))
    data.update(production_workflow_version=2, platform_adapter=FROZEN_ADAPTER, collect_full_reference_set=False,
                learning_images=True, reference_count=collected['product_count'] - 1,
                max_learning_products=max(data.get('max_learning_products') or 0, collected['product_count']),
                platform_options=provenance(collected) | {'reference_manifest': collected['manifest'], 'reference_manifest_sha256': collected['sha256'],
                                  'seed_url': collected['seed_url'],
                                  'discovery_scope': 'same_store'})
    if not target:data.update(learning_only=True, image_adapter='disabled', image_budget=None, limits=dict(data['limits'], image_calls=0))
    if data.get('learning_optimization') and not target:
        data['learning_optimization']['budgets']['render'] = {'tokens': 0, 'requests': 0, 'amount': '0'}
    if 'refine_style' in (data.get('learning_optimization') or {}).get('stages',{}):
        data['platform_options']['reference_rule_delta']=1
    if target:data.update(learning_only=False)
    try:effective = AgentConfig.model_validate(data)
    except ValueError as error:raise AgentError('蒸馏配置无效：' + str(error).splitlines()[-1][:200]) from None
    if effective.execution=='custom':effective=effective.model_copy(update={'collection_layout_evidence':True})
    return production_request(collected['seed_url'], effective, brief=brief, target=target, product_info=product_info)


def start_distillation(store, scheduler, row, config=None, *, auto=False):
    from .pipeline_collection import collect_handoff, load_collection
    from .pipeline_workers import KEY, configured, enqueue, set_record

    existing = handoff_state(store, row['id'])
    if existing:return existing
    if not row['run_id']:raise AgentError('采集任务尚未完成，不能进入蒸馏。')
    source = scheduler.run(row['run_id'])
    if (source['config'].get('platform_options') or {}).get('visual_pipeline'):
        raise AgentError('该采集任务已使用自动蒸馏流水线。')
    if source['status']!='completed' or not source['config'].get('collection_only'):
        raise AgentError('采集任务尚未完成，不能进入蒸馏。')
    receipt = store.get(source['id'],'reference_sets','complete')
    if not receipt:raise AgentError('采集结果缺少已冻结的商品集合。')
    history = store.get(row['id'],'collection_control','distill_history',[])
    if history and history[-1].get('manifest_sha256',receipt['sha256'])!=receipt['sha256']:
        raise AgentError('冻结的图册与上次蒸馏绑定的采集回执不符。')
    effective = configured(store.root,learning=True,config=config)
    collection = collect_handoff(receipt,store.root/'jobs'/source['id']/'pipeline',require_complete=True)
    data = load_collection(collection,verify_images=False)
    source['snapshot'] = source['snapshot'] or scheduler.snapshot(source)
    revision = history[-1].get('revision',len(history)-1)+1 if history else 0
    run = enqueue(store,source,'distill',effective,
                  {'collection_run':source['id'],'collection':collection,'revision':revision,'attempt':0})
    value = {'run_id':run,'batch_id':source['batch_id'],'source_run_id':source['id'],'manifest_sha256':receipt['sha256'],
             'product_count':len(data['products']),'created_at':time.time(),'auto':auto}
    set_record(store,row['id'],'collection_control',HANDOFF,value)
    set_record(store,source['id'],KEY,'result',{'stage_owner':'collection','state':'collected','collection':collection,
               'run_id':source['id'],'collection_run':source['id'],'brand':source['snapshot']['scope']['brand']})
    return value


def current_distillation(store, value):
    """Resolve the current worker, including automatic repairs and the separate acceptance run."""
    if value.get('run_id'):
        row = store.db.execute("""SELECT r.id,r.status,r.reason,r.command,r.config,
            json_extract(r.snapshot,'$.revision') AS revision,json_extract(s.data,'$.state') AS pipeline_state,
            json_extract(r.snapshot,'$.stage_owner') AS stage_owner
            FROM runs r LEFT JOIN records s ON s.job=r.id AND s.kind='visual_pipeline' AND s.key='result'
            JOIN runs first ON first.id=?
            WHERE r.batch_id=first.batch_id AND json_extract(r.snapshot,'$.collection_run')=json_extract(first.snapshot,'$.collection_run')
            AND json_extract(r.snapshot,'$.stage_owner') IN ('distill','acceptance')
            ORDER BY revision DESC,(json_extract(r.snapshot,'$.stage_owner')='acceptance') DESC LIMIT 1""",
            (value['run_id'],)).fetchone()
        if not row:
            row = store.db.execute('SELECT id,status,reason,command,config FROM runs WHERE id=?',(value['run_id'],)).fetchone()
        return dict(row) if row else {}
    row = store.db.execute("""SELECT i.status AS item_status,i.reason AS item_reason,r.id,r.status,r.reason,r.config,r.command
        FROM batch_items i LEFT JOIN runs r ON r.id=i.run_id WHERE i.batch_id=? ORDER BY i.position LIMIT 1""",
        (value['batch_id'],)).fetchone()
    return dict(row) if row else {}


def can_restart(run):
    return (run.get('status') in {'failed','cancelled'} or run.get('reason')=='learning_rejected'
            or run.get('pipeline_state') in ('skill_blocked','discarded')
            or not run.get('id') and run.get('item_status') in {'invalid','needs_identity','removed'})


def restart_distillation(store, scheduler, row):
    """Archive the ended attempt and submit the same collection in the caller's transaction."""
    from .workbench_collection import CONTROL, record
    previous = handoff_state(store, row['id'])
    if not previous:raise AgentError('该采集任务还没有蒸馏过，请先开始蒸馏。')
    if store.get(row['id'], CONTROL, EFFECT):raise AgentError('已用该 Skill 生成过效果图，不能重新蒸馏。')
    run = current_distillation(store, previous)
    if run.get('id') and store.records(run['id'],'skill_reviews'):raise AgentError('请在 Skill 审核页选择重新蒸馏。')
    if not can_restart(run):raise AgentError('当前蒸馏状态不支持重新蒸馏。')
    history = store.get(row['id'], CONTROL, 'distill_history',[])
    archived = previous | {'run_id':previous.get('run_id') or run.get('id'), 'status':run.get('status') or run['item_status'],
                           'reason':run.get('pipeline_state') or run.get('reason'), 'archived_at':time.time()}
    if 'revision' in run:archived.update(revision=run['revision'],last_run_id=run['id'])
    record(store, row['id'], CONTROL, 'distill_history', history+[archived])
    store.db.execute('DELETE FROM records WHERE job=? AND kind=? AND key IN (?,?)', (row['id'], CONTROL, HANDOFF, 'distill_blocked'))
    return start_distillation(store,scheduler,row)


def token_gated(data):
    """Make the run-wide token ceiling the routine stop.

    The whole-stage forecast (pre-start refusal and the 150% burn alarm) is dropped, and every paid
    learning stage may use up to twice the run ceiling, so a stage can never stop before the run does.
    The monetary ceilings and per-request bounds are untouched and stay as backstops.
    """
    data = copy.deepcopy(data)
    total = data.get('total_token_limit') or 2_000_000
    policy = data.get('learning_optimization')
    if policy:
        policy['forecast'] = None
        for name, cap in policy['budgets'].items():
            if name == 'render':continue
            cap['tokens'] = max(cap['tokens'], 2 * total)
            cap['requests'] = max(cap['requests'], data['limits']['model_requests'])
            if data.get('model_budget'):
                run = data['model_budget']['run']['amount']
                if Decimal(cap['amount']) < Decimal(run):cap['amount'] = run
    return data


def auto_config(root):
    """The server-side distillation configuration, or None when auto-distillation is off."""
    path = Path(os.environ.get('VSA_AUTO_DISTILL_CONFIG') or Path(root) / AUTO_CONFIG)
    if not path.is_file():return None
    data = json.loads(path.read_text())
    from .production import production_config
    return production_config(token_gated(data))


def distill_rows(store):
    """Collection items whose distillation was handed off, in queue order."""
    from .workbench_collection import ROWS
    rows = store.db.execute(ROWS + " AND i.status!='removed' ORDER BY c.created_at,i.position,i.id").fetchall()
    return rows


def distill_run(store, value):
    if value.get('run_id'):
        return store.db.execute('SELECT id,status,reason,config FROM runs WHERE id=?',(value['run_id'],)).fetchone()
    row = store.db.execute("SELECT r.id,r.status,r.reason,r.config FROM batch_items i JOIN runs r ON r.id=i.run_id "
                           "WHERE i.batch_id=? ORDER BY i.position LIMIT 1", (value['batch_id'],)).fetchone()
    return row


def auto_tick(store, scheduler, root):
    """One step of the automatic hand-off. Returns what it did, for logs and tests.

    Only one distillation is active at a time. A distillation is finished once its run completed,
    failed or was cancelled; failed or interrupted collections are never picked (manual handling).
    """
    from .pipeline_workers import configuration_file
    if not configuration_file(root).is_file():return None
    pending = None
    for row in distill_rows(store):
        if json.loads(row['request']).get('config',{}).get('platform_options',{}).get('visual_pipeline')==1:continue
        value = handoff_state(store, row['id'])
        if not value:
            if (pending is None and row['run_status'] == 'completed'
                    and not store.get(row['id'], 'collection_control', 'distill_blocked')):pending = row
            continue
        run = current_distillation(store,value)
        if not run.get('id'):
            if can_restart(run):continue
            return {'action': 'waiting_validation', 'item': row['id']}
        if run['status'] in FINAL:continue
        if value.get('auto') and (run['status'], run['reason']) == ('waiting_input', 'production_start'):
            scheduler.enqueue(run['id'], 'production_start')
            return {'action': 'confirmed_start', 'item': row['id'], 'run_id': run['id']}
        return {'action': 'active', 'item': row['id'], 'run_id': run['id']}
    if pending is None:return {'action': 'idle'}
    try:
        with store.transaction():
            value = start_distillation(store,scheduler,pending,auto=True)
    except AgentError as error:
        from .workbench_collection import CONTROL, record
        with store.transaction():
            record(store, pending['id'], CONTROL, 'distill_blocked', {'error': str(error)[:300], 'at': time.time()})
        return {'action': 'blocked', 'item': pending['id'], 'error': str(error)}
    return {'action': 'started', 'item': pending['id'], 'batch_id': value['batch_id']}


def effect_config(distill_config, auto, *, main_only=False):
    """Reuse the distilled Skill for one target image set: the distillation's learning policy with
    the image side of the server-side auto configuration and a fresh run-wide token ceiling."""
    data = copy.deepcopy(distill_config)
    image = auto.model_dump() if isinstance(auto, AgentConfig) else dict(auto)
    data.update(learning_only=False, require_learning_review=False, collect_full_reference_set=False, image_set_version=1, output_count=1,
                image_set_batches=['gallery', 'detail'] if data.get('production_workflow_version') == 2 and not main_only else None,
                image_adapter=image['image_adapter'], image_budget=image['image_budget'],
                image_options=image['image_options'], total_token_limit=image['total_token_limit'],
                model_budget=image['model_budget'])
    if main_only:data.update(skill_main_only=True,max_auto_repairs=0)
    data['limits'] = dict(data['limits'], image_calls=image['limits']['image_calls'])
    if data.get('learning_optimization') and image.get('learning_optimization'):
        data['learning_optimization']['budgets']['render'] = image['learning_optimization']['budgets']['render']
        for task in ('plan_set','analyze_target','plan','generate','evaluate','evaluate_style','evaluate_set'):
            settings=image['learning_optimization']['stages'].get(task)
            if settings:data['learning_optimization']['stages'].setdefault(task,settings)
    try:return AgentConfig.model_validate(token_gated(data))
    except ValueError as error:raise AgentError('出图配置无效：' + str(error).splitlines()[-1][:200]) from None


def effect_start_block(config):
    """Check built-in real model and image settings before opening a production run."""
    adapters = {'visual_style_agent.relay_images:RelayImages', 'visual_style_agent.yingchu_images:YingchuImages'}
    if config.execution != 'custom' or config.image_adapter not in adapters:
        return None
    from .production import production_preflight
    missing = production_preflight(config)['missing']
    if 'VSA_RELAY_LIVE_ENABLED' in missing:
        return '工作台尚未启用真实模型和图片服务，启用后才能提交生成。'
    if missing:
        return '出图配置待补齐：' + '、'.join(missing) + '。'
    return None


def product_brief(product_info, *, optional_sizes=False):
    category = product_info.get('category') if isinstance(product_info, dict) else None
    if (not isinstance(category, str) or not category.strip() or set(product_info) - {'category', 'colors', 'sizes'}
            or any(not isinstance(product_info.get(key), list) or (not product_info[key] and not (key=='sizes' and optional_sizes))
                   or any(not isinstance(v, str) or not v.strip() for v in product_info[key]) for key in ('colors', 'sizes'))):
        raise AgentError('请填写商品品类、颜色和尺码。')
    from .storage import canonical
    return '用户确认的商品资料：' + canonical(product_info)


def current_skill_review(store, job):
    waiting = store.get(job, 'waiting', 'current', {})
    reviews = store.records(job, 'learning_reviews')
    return (next((r for r in reviews if r['id'] == waiting.get('review_id')), None)
            or max(reviews, key=lambda r: r['snapshot']['artifact']['revision'], default=None))


def approved_skill(store, job, review=None):
    review = review or current_skill_review(store, job)
    if review and review['status'] == 'approved' and digest(review['snapshot']) == review['hash']:
        artifact = review['snapshot']['artifact']
        accepted = store.get(job, 'accepted_learning', artifact['sha256'])
        if accepted and accepted['sha256'] == artifact['sha256'] and accepted['review_hash'] == review['hash']:
            return artifact
    return None


def start_effect(store, scheduler, row, target, product_info, root):
    """Create the reuse run that renders the reference image set from the distilled Skill.

    Started only by the user's button. The target must be a frozen intake asset; the Skill must
    be the distillation's approved review artifact. One live effect run per collection; a failed, cancelled or
    rejected one may be replaced.
    """
    from .skills import load_skill
    from .workbench_collection import CONTROL, record
    value = handoff_state(store, row['id'])
    run = value and distill_run(store, value)
    artifact = approved_skill(store, run['id']) if run and run['status'] == 'completed' else None
    if not artifact:raise AgentError('Skill 尚未通过审核，暂不能生成效果图。')
    target = Path(target).resolve()
    if not target.is_relative_to((Path(root) / 'intake' / 'assets').resolve()) or not target.is_file():
        raise AgentError('请选择一张已冻结的商品图。')
    target_sha=file_hash(target)
    product_brief(product_info)
    prior = store.get(row['id'], CONTROL, EFFECT)
    if prior:
        live = store.db.execute('SELECT status FROM runs WHERE id=?', (prior['run_id'],)).fetchone()
        verdicts = store.records(prior['run_id'], 'image_set_verdicts')
        rejected = verdicts and verdicts[-1]['decision']['action'] == 'reject'
        if live and live['status'] not in {'failed','cancelled'} and not rejected:
            if prior['target_sha256']==target_sha and prior['product_info']==product_info and prior['skill_sha256']==artifact['sha256']:
                return prior
            raise AgentError('当前已有出图任务，请在详情页查看进度。')
    auto = auto_config(root)
    if auto is None:raise AgentError('缺少出图配置（auto-distill.json）。')
    loaded = load_skill(artifact)
    if not loaded['learning_evidence']:raise AgentError('该 Skill 缺少完整学习证据，不能用于出图。')
    artifact = artifact | {'reference_count': len(loaded['learning_evidence']['rounds'])}
    config = effect_config(json.loads(run['config']), auto)
    if blocked := effect_start_block(config):raise AgentError(blocked)
    source = scheduler.run(run['id'])
    with store.transaction():
        if store.get(row['id'], CONTROL, EFFECT) != prior:raise AgentError('效果图任务已发生变化，请刷新。')
        effect = queue_effect(store, scheduler, source, config, artifact, target, product_info, item=row['id'])
        if prior:
            from .workbench_effects import effect_snapshot
            history=store.get(row['id'],CONTROL,'effect_history',[])
            archived=effect_snapshot(store,row['id'],prior)
            facts={key:archived[key] for key in ('status','reason','output_count','cost','currency','finished_at')} if archived else {}
            record(store,row['id'],CONTROL,'effect_history',history+[prior|facts])
        record(store, row['id'], CONTROL, EFFECT, effect)
    return effect


def queue_effect(store, scheduler, source, config, artifact, target, product_info, *, item=None, album_generation=None):
    """Freeze inputs and enqueue one reuse run inside the caller's transaction."""
    import uuid
    from .domain import AggregateBudget
    from .storage import canonical
    brief = product_brief(product_info, optional_sizes=bool(album_generation))
    ident, batch = 'run-' + uuid.uuid4().hex[:20], 'batch-' + uuid.uuid4().hex[:20]
    now = time.time()
    request = {'source_run_id':source['id'], 'skill_hash':artifact['sha256'], 'target_sha256':file_hash(target),
               'product_info':product_info, 'item':item}
    snapshot = {'scope':source['snapshot']['scope'], 'items':[], 'skill_artifact':artifact, 'target':str(target),
                'target_sha256':request['target_sha256'], 'effect_source_run':source['id'], 'independent_effect_budget':True}
    if not item:
        snapshot['effect_seed'] = source['seed']
    if album_generation:
        snapshot['album_generation']=album_generation
        request['album_generation']=album_generation
    store.db.execute('INSERT INTO batches VALUES(?,?,?,?)', (batch, digest(request | {'run':ident}), canonical(request), now))
    scheduler.intake.budget('batch', batch, AggregateBudget().model_dump())
    store.db.execute("""INSERT INTO runs(id,task_id,scope_id,batch_id,config,mode,brief,status,created_at,snapshot)
        VALUES(?,?,?,?,?,?,?,'queued',?,?)""", (ident, source['task_id'], source['scope_id'], batch,
        canonical(config.model_dump()), 'product_art', brief, now, canonical(snapshot)))
    return {'run_id':ident, 'batch_id':batch, 'source_run_id':source['id'], 'skill_sha256':artifact['sha256'],
            'target_sha256':request['target_sha256'], 'product_info':product_info, 'created_at':now}


def cancel_effect(store, scheduler, effect, run_id, version):
    if not effect or run_id != effect['run_id'] or type(version) is not int or version != store.version('run', run_id):
        raise AgentError('出图任务状态已变化，请刷新后重试。')
    run = scheduler.run(run_id)
    if run['status'] not in {'queued', 'running', 'waiting_input'} or run['reason'] in {'image_set_review', 'image_batch_review'}:
        raise AgentError('当前出图任务无法取消。')
    return {'run_id':run_id, 'status':scheduler.cancel(run_id)['status']}


def final_review(store, scheduler, row, action, *, reason=None, feedback='', review_hash=None, slots=None):
    from .workbench_collection import CONTROL
    effect = store.get(row['id'], CONTROL, EFFECT)
    if not effect:raise AgentError('还没有生成参考效果图。')
    return review_effect(store, scheduler, effect['run_id'], action, reason=reason, feedback=feedback,
                         review_hash=review_hash, slots=slots)


def review_effect(store, scheduler, ident, action, *, reason=None, feedback='', review_hash=None, slots=None, partial=None):
    """The user's verdict on the reference image set, or on one finished batch of it.

    ``changes`` sends the chosen generated slots (all of them when none are chosen) back with one
    reason (保真/美工排版/模特站位). At a batch review ``continue`` plans the next batch and
    ``approve`` ends the set with this batch only.
    """
    from .image_sets import BATCH_REVIEW, validate_review_decision
    waiting = store.get(ident, 'waiting', 'current', {})
    review = waiting.get('review_id') and store.get(ident, 'image_set_reviews', waiting['review_id'])
    if not review:raise AgentError('当前没有待确认的效果图。')
    if review_hash is not None and review['hash']!=review_hash:raise AgentError('效果图审核已更新，请刷新后重试。')
    batch = waiting.get('reason') == BATCH_REVIEW
    if action not in {'approve', 'changes', 'reject'} | ({'continue'} if batch else set()):
        raise AgentError('请选择继续、到此结束、返修或拒绝。' if batch else '请选择通过、返修或拒绝。')
    if not isinstance(feedback, str) or len(feedback) > 10000:raise AgentError('意见过长。')
    decision = {'action': action, 'hash': review['hash']}
    if partial is not None:
        if partial is not True or action!='approve':raise AgentError('部分交付必须明确确认。')
        decision['partial']=True
    if feedback.strip():decision['feedback'] = feedback.strip()
    if action == 'changes':
        if reason not in ('保真', '美工排版', '模特站位'):raise AgentError('请选择返修原因：保真、美工排版或模特站位。')
        generated = [r['slot_id'] for r in review['snapshot']['report']['ordered_outputs']]
        if slots is not None and (not isinstance(slots, list) or not slots or len(set(slots)) != len(slots)
                                  or any(slot not in generated for slot in slots)):
            raise AgentError('请选择需要返修的已生成图位。')
        decision['slots'] = {slot: reason for slot in (slots or generated)}
    elif slots is not None:raise AgentError('只有返修时可以选择图位。')
    validate_review_decision(store, ident, review['id'], decision)
    scheduler.enqueue(ident, 'image_set_decision', {'review_id': review['id'], 'decision': decision})
    return {'run_id': ident, 'action': action, 'skill_approved': False}
