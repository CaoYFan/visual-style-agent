"""Idempotent expiry of unknown bills; never re-submit an uncertain request."""
import json
import math
from pathlib import Path
import subprocess
import time

from .domain import AgentError,AgentConfig,NeedsInput
from .model_audit import annotate,record,require_reconciled,writeoff
from .model_budget import ModelLedger
from .storage import canonical,digest,file_hash,run_lock,single_task_lock


def measure_input(config,model,context,image_count):
    policy=config.learning_optimization
    counter=policy.unknown_settlement.token_counters.get(model) if policy and policy.unknown_settlement else None
    if not counter:return None
    executable=Path(counter.command[0]).resolve()
    if not executable.is_file() or file_hash(executable)!=counter.executable_sha256:raise AgentError('Local token counter executable changed')
    raw=canonical(context)
    try:
        result=subprocess.run([str(executable),*counter.command[1:]],input=raw,text=True,capture_output=True,timeout=10)
        data=json.loads(result.stdout)
    except (OSError,ValueError,subprocess.TimeoutExpired) as error:raise AgentError('Local token counter failed') from error
    if result.returncode or not isinstance(data,dict) or type(data.get('tokens')) is not int or not 0<=data['tokens']<=1_000_000_000:
        raise AgentError('Invalid local tokenizer count')
    return {'tokens':data['tokens'],'model':model,'revision':counter.revision,'counter_sha256':counter.executable_sha256,
        'context_sha256':digest(context),'image_count':image_count,'basis':'local_text_tokenizer',
        'complete_input':image_count==0}


def output_p95(store,job,stage,model):
    values=[]
    for row in store.db.execute('SELECT id,receipt FROM model_calls WHERE job=? AND stage=? AND model=? AND receipt IS NOT NULL',(job,stage,model)):
        receipt=json.loads(row['receipt'])
        if type(receipt.get('completion_tokens')) is int:values.append(receipt['completion_tokens'])
    if not values:
        # Logical stages also cover different durable chunk IDs.
        own=next((r for r in store.records(job,'model_call_details') if r.get('sub_stage')==stage),{})
        for row in store.db.execute('SELECT id,receipt FROM model_calls WHERE job=? AND model=? AND receipt IS NOT NULL',(job,model)):
            meta=store.get(job,'model_call_details',row['id']) or {};receipt=json.loads(row['receipt'])
            if own.get('task') and meta.get('task')==own['task'] and type(receipt.get('completion_tokens')) is int:values.append(receipt['completion_tokens'])
    return sorted(values)[math.ceil(len(values)*0.95)-1] if values else None


def expire_unknowns(store,job,*,now=None):
    now=time.time() if now is None else now
    config=AgentConfig.model_validate(store.job(job)['config']);policy=config.learning_optimization
    if not policy or not policy.unknown_settlement:return {'closed':[],'reconciled':[],'blocked':[]}
    ledger=ModelLedger(store);result={'closed':[],'reconciled':[],'blocked':[]}
    require_reconciled(store,job)
    for row in store.db.execute("SELECT * FROM model_calls WHERE job=? AND status IN ('unknown','written_off') ORDER BY rowid",(job,)).fetchall():
        call=row['id'];details=store.get(job,'model_call_details',call) or {};observed=store.get(job,'model_usage_observations',call) or {}
        reservation=json.loads(row['reservation'])
        complete={'model','cost','billing_unit'} if reservation.get('kind')=='image_calls' else {'model','prompt_tokens','completion_tokens'}
        if complete<=set(observed) and observed['model']==row['model']:
            try:ledger.settle(job,call,observed,manual=True)
            except NeedsInput as error:
                if error.reason!='model_budget_unknown':raise
            else:result['reconciled'].append(call);continue
        if row['status']=='written_off':continue
        created=details.get('created_at')
        if created is None:
            result['blocked'].append({'call_id':call,'reason':'legacy_timestamp_missing'});continue
        if now-created<policy.unknown_ttl_seconds:continue
        if reservation.get('kind')=='image_calls':
            result['blocked'].append({'call_id':call,'reason':'image_supplier_receipt_required'});continue
        held=ledger.effective_reserved(job,call,reservation);measurement=details.get('input_measurement')
        if type(observed.get('prompt_tokens')) is int and observed.get('model')==row['model']:
            tokens=observed['prompt_tokens'];basis='supplier_prompt_tokens'
        elif measurement and measurement.get('complete_input'):
            saved=store.get(job,'model_request_inputs',call)
            if not saved or digest(saved.get('actual_context'))!=measurement['context_sha256']:raise AgentError('Saved tokenizer context changed')
            tokens=measurement['tokens'];basis='local_text_tokenizer'
        elif policy.unknown_settlement.input_fallback=='reservation_bound':
            tokens=held['input_tokens'];basis='conservative_reservation_bound'
        else:
            result['blocked'].append({'call_id':call,'reason':'exact_input_measurement_missing'});continue
        if tokens>held['input_tokens']:
            result['blocked'].append({'call_id':call,'reason':'measured_input_exceeds_hold'});continue
        # Persist the estimate basis in the same transaction as its journal entries.
        with store.transaction():
            annotate(store,job,call,writeoff_basis=basis,automatic_writeoff=True)
            writeoff(store,job,call,input_tokens=tokens,output_p95=output_p95(store,job,row['stage'],row['model']),
                note='Automatic unknown TTL expiry; estimated expense, not a supplier receipt',operator='ttl-maintenance',now=now,ttl_seconds=policy.unknown_ttl_seconds)
        result['closed'].append(call)
    record(store,job,'model_maintenance','latest',{'checked_at':now,**result})
    return result


def sweep(store,*,now=None):
    """Worker idle sweep; use executor locks so live calls are never expired."""
    results={}
    jobs=list(store.db.execute('SELECT id,config FROM jobs'))
    for row in jobs:
        policy=json.loads(row['config']).get('learning_optimization')
        if not policy or not policy.get('unknown_settlement'):continue
        managed=store.db.execute('SELECT 1 FROM runs WHERE id=?',(row['id'],)).fetchone()
        try:
            with (run_lock(store.root,row['id']) if managed else single_task_lock(store.root,reentrant=False)):
                with store.transaction():
                    # Kernel locks, not the stale DB status or a TTL alone,
                    # prove that no local executor still owns these grants.
                    changed=store.db.execute("UPDATE model_calls SET status='unknown' WHERE job=? AND status='reserved'",(row['id'],)).rowcount
                    if changed:store.db.execute("UPDATE jobs SET status='waiting_input',reason='model_recovery' WHERE id=? AND status='running'",(row['id'],))
                results[row['id']]=expire_unknowns(store,row['id'],now=now)
        except AgentError as error:
            if 'Another task is running' not in str(error):
                reason=error.reason if isinstance(error,NeedsInput) else str(error)
                results[row['id']]={'blocked':reason}
                store.event(row['id'],'budget','model_maintenance_blocked',{'reason':reason})
    return results
