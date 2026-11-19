"""Explicit bounded continuation; original calls, bills and caches are retained."""
from .domain import AgentError
from .storage import digest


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
