"""Explicit bounded continuation; original calls, bills and caches are retained."""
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
