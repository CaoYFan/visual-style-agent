"""Explicit bounded continuation; original calls, bills and caches are retained."""
from pathlib import Path

from .domain import AgentError
from .storage import canonical, digest


def configure_text_replacement(store,job,note):
    """Route unfinished frozen learning text stages to the already priced vision model."""
    from .frozen_platform import FROZEN_ADAPTER
    info=store.job(job)
    config=info['config'];original=config.get('text_model');fallback=config.get('vision_model')
    if (info['status']!='waiting_input' or not config.get('learning_only') or config.get('platform_adapter')!=FROZEN_ADAPTER
            or not config.get('learning_optimization') or not original or not fallback
            or original['model_id']==fallback['model_id']
            or fallback['model_id'] not in (config.get('model_budget') or {}).get('prices',{})):
        raise AgentError('Text replacement requires a paused frozen learning run and an already priced model')
    if info['reason'] not in {'model_error','stage_timeout','model_budget_unknown','model_budget_exceeded',
                               'model_call_overrun','model_output_truncated','model_switch'}:
        raise AgentError('The run must be waiting on a model issue before proposing a switch')
    if not isinstance(note,str) or not note.strip() or len(note)>1000:
        raise AgentError('Text replacement requires an explicit reason')
    value={'version':1,'original_model':original['model_id'],'profile':fallback,
           'original_config_retained':True,'note':note.strip()}
    prior=store.get(job,'model_text_replacement','current')
    if prior and prior!=value:raise AgentError('Text replacement is already frozen')
    with store.transaction():
        from .model_audit import record
        record(store,job,'model_text_replacement','current',value)
        proposal=model_switch_proposal(store,job,config,value)
        run=store.db.execute('SELECT status FROM runs WHERE id=?',(job,)).fetchone()
        if run and run['status']!='waiting_input':raise AgentError('The queue is already processing this run')
        store.db.execute("UPDATE jobs SET reason='model_switch' WHERE id=?",(job,))
        store.db.execute("UPDATE runs SET reason='model_switch' WHERE id=?",(job,))
        record(store,job,'waiting','current',{'reason':'model_switch','hash':proposal['hash'],
            'message':'请确认蒸馏模型变更和预计用量费用。'})
    return proposal


def model_switch_proposal(store,job,config,policy):
    import json
    from decimal import Decimal
    from .domain import ModelBudget
    from .model_audit import record
    from .model_budget import price
    key=digest(policy)
    prior=store.get(job,'model_switch','current')
    if prior and prior['hash']==key:return prior
    budget=ModelBudget.model_validate(config['model_budget'])
    before,after=policy['original_model'],policy['profile']['model_id']
    last=store.db.execute('SELECT reservation FROM model_calls WHERE job=? AND model=? ORDER BY rowid DESC LIMIT 1',(job,before)).fetchone()
    held=json.loads(last[0])['reserved'] if last else {}
    input_tokens=held.get('input_tokens',budget.per_request_input_tokens)
    output_tokens=budget.per_request_output_tokens or policy['profile']['provider_options'].get('max_tokens',4096)
    models=[{'model':name,'input_per_million':str(budget.prices[name].input_per_million),
             'output_per_million':str(budget.prices[name].output_per_million),
             'estimated_cost':str(Decimal(price(input_tokens,output_tokens,budget.prices[name]))/1_000_000_000)}
            for name in (before,after)]
    proposal={'hash':key,'models':models,'currency':budget.currency,'input_tokens':input_tokens,
              'output_tokens':output_tokens,'note':policy['note']}
    record(store,job,'model_switch','current',proposal)
    return proposal


def confirm_model_switch(store,job,hash_value):
    from .model_audit import record
    proposal=store.get(job,'model_switch','current')
    if not proposal or proposal['hash']!=hash_value:raise AgentError('模型变更已更新，请刷新后重试。')
    if store.get(job,'model_switch_confirmations',hash_value):return
    if (store.job(job)['status'],store.job(job)['reason'])!=('waiting_input','model_switch'):
        raise AgentError('该任务当前未等待确认模型变更。')
    record(store,job,'model_switch_confirmations',hash_value,proposal)
    store.db.execute('INSERT INTO events(job,stage,type,data) VALUES(?,?,?,?)',
                     (job,'recovery','model_switch_confirmed',canonical(proposal)))


def output_retry(store,job,stage,input_hash,config,call):
    """Authorize one same-input retry for a known output breach within every frozen account."""
    import json
    from .domain import NeedsInput
    from .model_audit import record
    from .model_budget import ModelLedger
    error=NeedsInput('model_call_overrun','单次模型调用超出预留，自动重试已用完或当前额度无法覆盖重试。')
    ledger=ModelLedger(store)
    with store.transaction():
        row=store.db.execute('SELECT * FROM model_calls WHERE job=? AND id=?',(job,call)).fetchone()
        existing=store.get(job,'model_output_headroom',stage)
        if existing:
            if existing['source_call_id']!=call or existing['input_hash']!=input_hash:raise error
            return existing
        request=store.get(job,'model_request_inputs',call,{})
        if not row or row['status']!='overrun' or not row['receipt'] or row['stage']!=stage or request.get('input_hash')!=input_hash:
            raise error
        reservation=json.loads(row['reservation']);receipt=json.loads(row['receipt'])
        held=ledger.effective_reserved(job,call,reservation)
        output=receipt.get('completion_tokens',0)
        maximum=config.model_budget.per_request_output_tokens
        if not maximum or output<=held['output_tokens'] or receipt.get('prompt_tokens',0)>held['input_tokens']:
            raise error
        cap=min(2*output,maximum)
        total=ledger.total_tokens(job)
        if total['overrun'] or total['ceiling'] is not None and total['remaining']<held['input_tokens']+cap:
            raise error
        if any(store.db.execute('SELECT 1 FROM model_budget_accounts WHERE scope=? AND id=? AND used+reserved>ceiling',(scope,ident)).fetchone()
               for scope,ident in ledger.scopes(job)):
            raise error
        receipt={'source_call_id':call,'stage':stage,'input_hash':input_hash,'tokens':cap,
                 'actual_output':output,'reserved_output':held['output_tokens'],'model':row['model']}
        record(store,job,'model_output_headroom',stage,receipt)
        store.db.execute("UPDATE model_calls SET status='settled' WHERE job=? AND id=?",(job,call))
        store.db.execute('INSERT INTO events(job,stage,type,data) VALUES(?,?,?,?)',
                         (job,stage,'model_output_overrun_retry',canonical(receipt)))
    return receipt


def acknowledge_output_overrun(store,job,call,note,*,output_headroom=65536):
    """Accept a known per-call breach, without increasing any aggregate ceiling."""
    import json
    from .model_budget import ModelLedger
    if not isinstance(note,str) or not note.strip() or len(note)>1000:raise AgentError('Recovery requires an explicit reason')
    if store.job(job)['status']=='running':raise AgentError('Stop the local executor before reviewing usage')
    ledger=ModelLedger(store)
    with store.transaction():
        row=store.db.execute('SELECT * FROM model_calls WHERE job=? AND id=?',(job,call)).fetchone()
        prior=store.get(job,'model_overrun_reviews',call)
        if prior:return prior
        if not row or row['status']!='overrun' or not row['receipt']:raise AgentError('A known recorded overrun is required')
        receipt=json.loads(row['receipt']);reservation=json.loads(row['reservation'])
        if reservation.get('kind') or receipt['completion_tokens']<=ledger.effective_reserved(job,call,reservation)['output_tokens']:
            raise AgentError('Only a recorded text output overrun can use this recovery')
        if type(output_headroom) is not int or not max(1,receipt['completion_tokens']*5//4)<=output_headroom<=128000:
            raise AgentError('Output headroom must conservatively cover the recorded usage')
        if ledger.total_tokens(job)['overrun'] or any(store.db.execute('SELECT 1 FROM model_budget_accounts WHERE scope=? AND id=? AND used+reserved>ceiling',(s,i)).fetchone() for s,i in ledger.scopes(job)):
            raise AgentError('Aggregate budget exceeded; explicit budget increase is required')
        review={'call_id':call,'stage':row['stage'],'model':row['model'],'receipt_hash':digest(receipt),
            'reservation_hash':digest(reservation),'note':note,'original_status':'overrun','aggregate_caps_retained':True}
        from .model_audit import budget_version
        review['budget_version_id']=budget_version(store,job)
        store.put(job,'model_overrun_reviews',call,review)
        store.put(job,'model_output_headroom',row['model'],{'tokens':output_headroom,'reviewed_call':call,'note':note})
        store.db.execute("UPDATE model_calls SET status='settled' WHERE job=? AND id=?",(job,call))
    store.event(job,row['stage'],'model_output_overrun_acknowledged',review)
    return review


def configure_recovery(store,job,note,*,timeout_seconds=540,incomplete_response_call=None):
    if not isinstance(note,str) or not note.strip() or len(note)>1000:raise AgentError('Model recovery requires an explicit reason')
    config=store.job(job)['config']
    if not config.get('text_model') or not config.get('model_budget'):raise AgentError('Recovery requires paired models and a durable budget')
    if type(timeout_seconds) is not int or not config['limits']['timeout_seconds']<=timeout_seconds<=600:raise AgentError('Recovery timeout is outside the supported bound')
    if store.job(job)['status']=='running':raise AgentError('Stop the local executor before configuring recovery')
    with store.transaction():
        for row in store.db.execute("SELECT id,status FROM model_calls WHERE job=? AND status!='settled'",(job,)):
            if row['status']!='unknown' or not store.get(job,'model_usage_waivers',row['id']):
                raise AgentError('Unresolved calls require explicit continuation while retaining their reservations')
        value={'version':1,'revision':2 if incomplete_response_call else 1,'timeout_seconds':timeout_seconds,'note':note,
            'context_reservations':True,'original_config_retained':True}
        from .model_audit import budget_version
        value['budget_version_id']=budget_version(store,job)
        prior=store.get(job,'model_execution_recovery','current')
        if incomplete_response_call:
            import json
            row=store.db.execute('SELECT * FROM model_calls WHERE job=? AND id=?',(job,incomplete_response_call)).fetchone()
            response=store.get(job,'provider_responses',incomplete_response_call)
            if not row or row['status']!='settled' or not store.get(job,'model_overrun_reviews',incomplete_response_call) or not response or response['stage']!=row['stage'] or response['model']!=row['model']:
                raise AgentError('Reasoning recovery requires a reviewed incomplete paid response')
            try:json.loads(response['text'])
            except ValueError:pass
            else:raise AgentError('Complete JSON must use the existing response recovery')
            value['incomplete_response_call']=incomplete_response_call
            if not prior or prior['revision'] not in {1,2}:raise AgentError('Initial execution recovery must be frozen first')
            store.put(job,'model_response_rejections',incomplete_response_call,{'stage':row['stage'],'response_hash':digest(response),'reason':'incomplete_json','bill_retained':True})
        if prior and prior!=value and not (prior['revision']==1 and incomplete_response_call):raise AgentError('Execution recovery is already frozen')
        if prior:store.put(job,'model_execution_recovery',str(prior['revision']),prior)
        store.put(job,'model_execution_recovery',str(value['revision']),value)
        store.put(job,'model_execution_recovery','current',value)
    store.event(job,'recovery','model_execution_recovery_configured',value)
    return value


def configure_compact_learning(store,job,call,note):
    """Version a bounded retry after a paid empty/incomplete compiler reply."""
    import json
    if not isinstance(note,str) or not note.strip() or len(note)>1000:raise AgentError('Recovery requires an explicit reason')
    config=store.job(job)['config']
    if store.job(job)['status']=='running':raise AgentError('Stop the local executor before configuring recovery')
    if not config.get('learning_only') or not config.get('learning_images'):raise AgentError('Compact compilation requires visual learning evidence')
    with store.transaction():
        prior=store.get(job,'model_execution_recovery','current')
        if not prior or prior['revision'] not in {2,3}:raise AgentError('Previous bounded recovery must be retained')
        row=store.db.execute('SELECT * FROM model_calls WHERE job=? AND id=?',(job,call)).fetchone()
        saved=store.get(job,'provider_responses',call)
        if not row or row['status']!='settled' or not row['receipt'] or not saved or saved['stage']!=row['stage'] or saved['model']!=row['model']:
            raise AgentError('A paid compiler response with a known receipt is required')
        try:json.loads(saved['text'])
        except ValueError:pass
        else:raise AgentError('A complete response cannot be discarded for recompilation')
        for other in store.db.execute("SELECT id,status FROM model_calls WHERE job=? AND status!='settled'",(job,)):
            if other['status']!='unknown' or not store.get(job,'model_usage_waivers',other['id']):raise AgentError('Unresolved usage requires explicit continuation')
        value={**{k:v for k,v in prior.items() if k!='incomplete_response_call'},'revision':3,'note':note,'compact_learning':True,'source_call':call}
        if prior['revision']==3 and prior!=value:raise AgentError('Execution recovery is already frozen')
        store.put(job,'model_execution_recovery',str(prior['revision']),prior)
        store.put(job,'model_execution_recovery','3',value);store.put(job,'model_execution_recovery','current',value)
        store.put(job,'model_response_rejections',call,{'stage':row['stage'],'response_hash':digest(saved),'reason':'empty_or_incomplete_json','bill_retained':True})
    store.event(job,'recovery','compact_learning_recovery_configured',value)
    return value


def authorize_rule_evidence_retry(store,job,key,note):
    """Grant one additional call on the failed pilot delta and its exact paid input."""
    import json
    from .model_audit import record,require_reconciled
    with store.transaction():
        prior=store.get(job,'pilot_rule_evidence_retry','current')
        if prior:
            if prior['key']!=key or prior['note']!=note:raise AgentError('A different rule retry is already frozen')
            return prior
        info=store.job(job)
        binding=info['request'].get('pilot_admission')
        if (not note.strip() or not binding or binding.get('platform')!='vip' or not info['config'].get('learning_only')
                or (info['status'],info['reason'])!=('failed','Refinement cites unknown evidence')):
            raise AgentError('Rule retry requires a failed evidence check on a frozen VIP pilot')
        require_reconciled(store,job)
        stage=store.db.execute('SELECT task,input_hash FROM stages WHERE job=? AND key=?',(job,key)).fetchone()
        calls=store.db.execute('SELECT id,status,receipt FROM model_calls WHERE job=? AND stage=? ORDER BY rowid',(job,key)).fetchall()
        pending=store.get(job,'model_validation_feedback',key)
        max_retries=info['config']['learning_optimization']['stages']['refine_style']['max_retries']
        if (not stage or stage['task']!='refine_style' or len(calls)!=max_retries+1
                or any(r['status']!='settled' or not r['receipt'] for r in calls)
                or not pending or pending['input_hash']!=stage['input_hash'] or pending['status']!='pending'
                or pending['feedback']['error']!=info['reason']):
            raise AgentError('The failed retry and its input must match the settled calls')
        parent=calls[-1]['id']
        request=store.get(job,'model_request_inputs',parent)
        if request['input_hash']!=stage['input_hash'] or request['payload']['compilation_contract']['purpose']!='round_style_delta':
            raise AgentError('Evidence retry is outside the frozen reference round')
        ids=[row['product_id'] for row in request['payload']['observations']]
        grant={'key':key,'parent_call_id':parent,'attempt':len(calls)+1,'input_hash':stage['input_hash'],
               'binding':binding,'product_ids':ids,'note':note}
        record(store,job,'model_validation_feedback_history',digest(pending),pending)
        message='规则 evidence 数组只能逐字复制这些商品 ID：'+json.dumps(ids,ensure_ascii=False)+'。描述、框坐标和图片编号只写在 instruction 或 rationale。修改已有规则时保留旧证据，并引用当前商品。'
        record(store,job,'model_validation_feedback',key,pending|{'feedback':pending['feedback']|{'error':message}})
        record(store,job,'pilot_rule_evidence_retry','current',grant)
        store.db.execute('INSERT INTO events(job,stage,type,data) VALUES(?,?,?,?)',(job,key,'rule_evidence_retry_authorized',canonical(grant)))
        return grant


def resume_visual_measurement(scheduler,job,call,note):
    """Authorize one schema correction after a settled measurement stopped the distiller."""
    import json
    from pydantic import ValidationError
    from .domain import VisualMeasure
    from .model_audit import record
    store=scheduler.store
    if not isinstance(note,str) or not note.strip():raise AgentError('需要明确的模型纠正授权')
    with store.transaction():
        run=scheduler.run(job)
        prior=store.get(job,'visual_measure_recovery','current')
        if prior and prior['call_id']==call:return prior
        row=store.db.execute("SELECT * FROM model_calls WHERE job=? ORDER BY rowid DESC LIMIT 1",(job,)).fetchone()
        details=store.get(job,'model_call_details',call,{})
        response=store.get(job,'provider_responses',call,{})
        inputs=store.get(job,'model_request_inputs',call,{})
        stopped=run['status']=='failed' or (run['status'],run['reason'])==('waiting_input','model_output_invalid')
        if (run['snapshot'].get('stage_owner')!='distill' or not stopped
                or not row or row['id']!=call or row['status']!='settled' or not row['receipt']
                or details.get('task')!='visual_measure' or details.get('validation_result')!='failed'
                or response.get('stop_reason')!='stop' or response.get('stage')!=row['stage'] or response.get('model')!=row['model']
                or store.db.execute("SELECT 1 FROM model_calls WHERE job=? AND status!='settled'",(job,)).fetchone()):
            raise AgentError('仅可恢复已结算且未通过结构校验的视觉测量')
        stage=store.db.execute("SELECT input_hash,status FROM stages WHERE job=? AND key=?",(job,row['stage'])).fetchone()
        if not stage or stage['status']=='succeeded' or stage['input_hash']!=inputs.get('input_hash'):
            raise AgentError('视觉测量输入与原调用不一致')
        config=store.job(job)['config']
        attempt=details.get('attempt',0)
        if not 1<=attempt<config['limits']['stage_requests']:
            raise AgentError('视觉测量已达到该图组的调用上限')
        result=json.loads(response['text'])
        try:VisualMeasure.model_validate(result)
        except ValidationError as error:failure=str(error)[:2000]
        else:raise AgentError('已结算的测量符合现有格式，无需纠正')
        grant={'call_id':call,'stage':row['stage'],'input_hash':stage['input_hash'],'response_sha256':digest(response),
               'prior_reason':run['reason'],'validation_error':failure,'note':note}
        pending=store.get(job,'model_validation_feedback',row['stage'])
        if pending:record(store,job,'model_validation_feedback_history',digest(pending),pending)
        if prior:record(store,job,'visual_measure_recovery',prior['call_id'],prior)
        record(store,job,'visual_measure_recovery','current',grant)
        record(store,job,'model_validation_feedback',row['stage'],{'input_hash':stage['input_hash'],'source_call':call,
            'status':'pending','feedback':{'error':failure+'。逐帧核对原图，使用紧凑 JSON 和 schema 允许的枚举。','previous_result':result}})
        store.db.execute("UPDATE runs SET status='queued',reason=NULL,next_run_at=0,command=NULL WHERE id=?",(job,))
        store.db.execute("INSERT INTO events(job,stage,type,data) VALUES(?,?,?,?)",(job,row['stage'],'visual_measure_recovery_authorized',canonical(grant)))
        return grant


def authorize_visual_output_retry(scheduler,job,call,output_tokens,note):
    """Allow bounded retries of truncated visual measurements in this distillation run."""
    from .model_audit import record
    from .pi_runtime import output_truncated
    store=scheduler.store
    if not isinstance(note,str) or not note.strip():raise AgentError('需要记录截断重试的授权')
    with store.transaction():
        run=scheduler.run(job)
        prior=store.get(job,'visual_output_retry','current')
        if prior:
            if prior['source_call']==call and prior['output_tokens']==output_tokens:return prior
            raise AgentError('本次蒸馏的截断重试额度已冻结')
        cfg=run['config']
        row=store.db.execute('SELECT * FROM model_calls WHERE job=? ORDER BY rowid DESC LIMIT 1',(job,)).fetchone()
        details=store.get(job,'model_call_details',call,{})
        saved=store.get(job,'provider_responses',call,{})
        if (run['snapshot'].get('stage_owner')!='distill' or (run['status'],run['reason'])!=('waiting_input','model_output_truncated')
                or not row or row['id']!=call or row['status']!='settled' or not row['receipt'] or details.get('task')!='visual_measure'
                or saved.get('stage')!=row['stage'] or saved.get('model')!=cfg['vision_model']['model_id'] or not output_truncated(saved)
                or store.db.execute("SELECT 1 FROM model_calls WHERE job=? AND status!='settled'",(job,)).fetchone()):
            raise AgentError('截断重试需要已结算的同一视觉测量和冻结的原图')
        call_limit=min(3,cfg['limits']['stage_requests'])
        wire_limit=cfg['vision_model']['provider_options']['max_tokens']
        if (type(output_tokens) is not int or not details['max_tokens']<output_tokens<=min(wire_limit,cfg['model_budget']['per_request_output_tokens'])
                or not 1<=details['attempt']<call_limit):
            raise AgentError('该图组的输出或重试次数超出可授权范围')
        grant={'source_call':call,'output_tokens':output_tokens,'max_calls':call_limit,
               'model':saved['model'],'source_response_hash':digest(saved),'note':note}
        record(store,job,'visual_output_retry','current',grant)
        store.db.execute("UPDATE runs SET status='queued',reason=NULL,next_run_at=0,command=NULL WHERE id=?",(job,))
        store.db.execute("INSERT INTO events(job,stage,type,data) VALUES(?,?,?,?)",(job,row['stage'],'visual_output_retry_authorized',canonical(grant)))
        return grant


def resume_rule_revision(scheduler,job,note):
    """Start a fresh rule candidate using the same verified measurements and budget."""
    import json
    from .model_audit import record
    store=scheduler.store
    with store.transaction():
        run=scheduler.run(job)
        if not note.strip() or run['snapshot'].get('stage_owner')!='distill' or (run['status'],run['reason'])!=('waiting_input','store_skill_quality'):
            raise AgentError('新规则版本需要已停在质量检查的蒸馏任务')
        prev=store.get(job,'visual_rule_revision','current')
        revision=prev['revision'] if prev else run['snapshot']['revision']
        lint=store.get(job,'store_skill_lint',str(revision))
        if not lint or not lint['errors']:raise AgentError('缺少该候选版本的质量检查记录')
        cached={}
        for row in store.db.execute("SELECT key,result FROM stages WHERE job=? AND task='visual_measure' AND status='succeeded'",(job,)):
            response=json.loads(row['result'])
            if 'frames' in response:cached[row['key']]=digest(response)
        if not cached:raise AgentError('缺少可复用的实测图组')
        value={'revision':revision+1,'collection':run['snapshot']['collection']['sha256'],'note':note,
               'measurements':cached,'previous_lint':lint,'rule_feedback':[r for r in lint['issues'] if r['code']!='source_copy']}
        record(store,job,'visual_rule_revision',str(revision+1),value)
        record(store,job,'visual_rule_revision','current',value)
        store.db.execute("UPDATE runs SET status='queued',reason=NULL,next_run_at=0,command=NULL WHERE id=?",(job,))
        store.db.execute("INSERT INTO events(job,stage,type,data) VALUES(?,?,?,?)",(job,'distill','rule_revision_authorized',canonical({'revision':revision+1,'note':note})))
        return value

def rejected_autofix(store,job,key):
    """Authenticate the corrected response and reproduce its semantic failure locally."""
    import json
    from .learning_quality import apply_patch
    stage=store.db.execute('SELECT input_hash,task,status FROM stages WHERE job=? AND key=?',(job,key)).fetchone()
    if not stage or stage['task']!='patch_style' or stage['status']=='succeeded':return
    call=store.db.execute('SELECT * FROM model_calls WHERE job=? AND stage=? ORDER BY rowid DESC LIMIT 1',(job,key)).fetchone()
    if not call or call['status']!='settled' or not call['receipt']:return
    meta=store.get(job,'model_call_details',call['id'],{})
    request=store.get(job,'model_request_inputs',call['id'],{})
    response=store.get(job,'provider_responses',call['id'],{})
    if (meta.get('attempt',0)<2 or meta.get('validation_result')!='failed' or meta.get('sub_stage')!=key
            or request.get('input_hash')!=stage['input_hash'] or response.get('stage')!=key
            or response.get('model')!=call['model'] or response.get('stop_reason')!='stop'):return
    previous=store.db.execute("SELECT 1 FROM model_calls WHERE job=? AND id=? AND stage=? AND status='settled' AND receipt IS NOT NULL",
                              (job,meta.get('parent_call_id'),key)).fetchone()
    if not previous:return
    payload=request['payload']
    if 'validation_style' in request:payload=payload | {'style':request['validation_style']}
    if payload.get('consolidation_groups'):return
    try:patch=json.loads(response['text'])
    except ValueError:return
    try:apply_patch(payload['style'],patch,[{'id':i} for i in payload['style']['support_products']],payload['feedback_items'])
    except (AgentError,ValueError) as exc:
        message=str(exc)[:1000]
        if message==meta.get('validation_error'):
            return {'key':key,'call_id':call['id'],'input_hash':stage['input_hash'],'response_sha256':digest(response),
                    'style_sha256':digest(payload['style']),'feedback_sha256':digest(payload['feedback_items']),'error':message}


def resume_visual_autofix(scheduler,job):
    """Resume one terminal distillation at a paid, rejected quality patch."""
    import json
    from .model_audit import record,require_reconciled
    store=scheduler.store
    with store.transaction():
        run=scheduler.run(job)
        prior=store.get(job,'visual_autofix_recovery','current')
        if prior and run['status']!='failed':return prior
        snap=run['snapshot'] or {}
        if snap.get('stage_owner')!='distill' or run['status']!='failed':
            raise AgentError('需要已在自动修正规则时失败的蒸馏任务')
        row=store.db.execute("SELECT stage,id,status FROM model_calls WHERE job=? ORDER BY rowid DESC LIMIT 1",(job,)).fetchone()
        rendering=False
        if row and row['stage'].startswith('visual-standard-store-autofix-'):
            rejected=rejected_autofix(store,job,row['stage'])
            if not rejected or rejected['error']!=run['reason']:raise AgentError('任务失败与已结算的无效补丁不匹配')
            if prior and prior['rejected']==rejected:raise AgentError('此失败回执已经恢复过')
        elif prior and not prior.get('render_cached') and row and row['status']=='settled':
            cached=store.db.execute("SELECT result,input_hash FROM stages WHERE job=? AND key=? AND task='visual_author' AND status='succeeded'",
                                    (job,row['stage'])).fetchone()
            request=store.get(job,'model_request_inputs',row['id'],{})
            if not cached or cached['input_hash']!=request.get('input_hash'):raise AgentError('写作阶段缺少可重放的回执')
            refs=[r['reference'] for r in request['payload']['references']]
            cards=[r['reference'] for r in json.loads(cached['result'])['cards']]
            bound=[]
            for ref in cards:
                matches=[path for path in refs if Path(path).stem==ref]
                bound.append(matches[0] if len(matches)==1 and ref not in refs else ref)
            changed={repr(a) for a,b in zip(cards,bound) if a!=b}
            if run['reason'] not in changed or sorted(bound)!=sorted(refs):
                raise AgentError('写作失败与冻结参考图的短名不匹配')
            rejected=prior['rejected']
            rendering=True
        else:raise AgentError('缺少可恢复的已结算补丁或写作回执')
        busy=store.db.execute("""SELECT 1 FROM runs WHERE id!=? AND json_extract(snapshot,'$.collection_run')=?
            AND json_extract(snapshot,'$.stage_owner') IN ('distill','acceptance') AND
            (created_at>? OR status IN ('queued','running','waiting_input'))""",(job,snap['collection_run'],run['created_at'])).fetchone()
        if busy:raise AgentError('该谱系已有后续或进行中的任务')
        require_reconciled(store,job)
        if store.db.execute("SELECT 1 FROM model_calls WHERE job=? AND status IN ('unknown','reserved','overrun')",(job,)).fetchone():
            raise AgentError('任务仍有待对账的模型调用')
        rules={r['key']:digest(json.loads(r['result'])) for r in store.db.execute("""SELECT key,result FROM stages
            WHERE job=? AND status='succeeded' AND task IN ('visual_rules','visual_style_rules','visual_measure')""",(job,))}
        grant={'job':job,'rejected':rejected,'cached':rules,'collection':snap['collection']['sha256']}
        if rendering:
            grant['render_cached']={r['key']:digest(json.loads(r['result'])) for r in store.db.execute(
                "SELECT key,result FROM stages WHERE job=? AND status='succeeded'",(job,))}
        record(store,job,'visual_autofix_recovery','current',grant)
        store.db.execute("UPDATE runs SET status='queued',reason=NULL,next_run_at=0,command=NULL WHERE id=?",(job,))
        store.db.execute("INSERT INTO events(job,stage,type,data) VALUES(?,?,?,?)",(job,rejected['key'],'visual_autofix_resumed',canonical(grant)))
        return grant
