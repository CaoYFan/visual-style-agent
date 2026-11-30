"""Call-derived accounting, immutable journal and reproducible cost reports.

Amounts are integer nano-currency units. Reservations and expenses are separate:
release removes the *whole* hold, while settle/writeoff records the actual expense.
"""
from collections import Counter, defaultdict
import json
import time

from .domain import AgentError, NeedsInput, TokenPrice
from .storage import canonical, digest

KINDS=('input_tokens','output_tokens','amount')


def record(store,job,kind,key,value):
    with store.transaction():
        store.db.execute('INSERT INTO records VALUES(?,?,?,?) ON CONFLICT(job,kind,key) DO UPDATE SET data=excluded.data',
            (job,kind,key,canonical(value)))


def billed_amount(reservation,receipt,*,legacy=False):
    from .model_budget import nano, price
    quoted=0 if reservation.get('kind')=='image_calls' else price(receipt['prompt_tokens'],receipt['completion_tokens'],TokenPrice.model_validate(reservation['prices']))
    # Supplier cost is authoritative only when its unit matches the frozen policy.
    if 'cost' in receipt and receipt.get('billing_unit')==reservation['currency']:
        return max(quoted,nano(receipt['cost'])) if legacy else nano(receipt['cost'])
    return quoted


def entry(store,job,call,kind,amounts,*,reason=None,operator=None):
    if set(amounts)!=set(KINDS) or any(type(v) is not int for v in amounts.values()):raise AgentError('Invalid journal amounts')
    if kind!='adjustment' and any(v<0 for v in amounts.values()):raise AgentError('Negative journal entry')
    store.db.execute('INSERT INTO model_entries(job,call_id,kind,amounts,reason,operator) VALUES(?,?,?,?,?,?)',
        (job,call,kind,canonical(amounts),reason,operator))


def budget_version(store,job):
    row=store.db.execute('SELECT config FROM jobs WHERE id=?',(job,)).fetchone()
    if not row:row=store.db.execute('SELECT config FROM runs WHERE id=?',(job,)).fetchone()
    config=json.loads(row['config']) if row else {}
    accounts=[{k:r[k] for k in ('scope','id','kind','currency','ceiling')} for r in store.db.execute(
        "SELECT * FROM model_budget_accounts WHERE scope='run' AND id=? ORDER BY kind",(job,))]
    value={'total_token_limit':config.get('total_token_limit'),'requests':config.get('limits',{}).get('model_requests'),
        'accounts':accounts,'stages':config.get('learning_optimization',{}).get('budgets',{}) if config.get('learning_optimization') else {}}
    grant=store.get(job,'pilot_token_grant','current')
    if grant:value['pilot_token_grant']=grant
    ident=digest(value)
    if not store.get(job,'model_budget_versions',ident):record(store,job,'model_budget_versions',ident,value)
    return ident


def initialize(store,job):
    """Import legacy call facts once; never erase differences in account balances."""
    if store.get(job,'model_audit','initialized'):return
    from .model_budget import ModelLedger
    with store.transaction():
        if store.get(job,'model_audit','initialized'):return
        for row in store.db.execute('SELECT * FROM model_calls WHERE job=? ORDER BY rowid',(job,)).fetchall():
            reservation=json.loads(row['reservation']);held=ModelLedger(store).effective_reserved(job,row['id'],reservation)
            entry(store,job,row['id'],'reserve',held)
            details={'call_id':row['id'],'legacy':True,'estimated':False,'price_version':digest(reservation['prices']),
                'created_at':None,'budget_version_id':budget_version(store,job)}
            if row['receipt']:
                receipt=json.loads(row['receipt']);amount=billed_amount(reservation,receipt,legacy=True)
                actual={'input_tokens':receipt.get('prompt_tokens',0),'output_tokens':receipt.get('completion_tokens',0),'amount':amount}
                if reservation.get('kind')=='image_calls':actual.update(input_tokens=0,output_tokens=0)
                entry(store,job,row['id'],'settle',actual);entry(store,job,row['id'],'release',held)
                details.update(cost=amount,cost_basis='legacy_max_quote_supplier',settled_at=None)
            record(store,job,'model_call_details',row['id'],details)
        record(store,job,'model_audit','initialized',{'version':1,'imported_at':time.time()})


def reconcile(store,job):
    initialize(store,job)
    from .model_budget import ModelLedger
    expected={k:0 for k in KINDS};held=expected.copy();journal=expected.copy();journal_held=expected.copy();problems=[]
    calls={r['id']:r for r in store.db.execute('SELECT * FROM model_calls WHERE job=?',(job,))}
    for call,row in calls.items():
        details=store.get(job,'model_call_details',call) or {}
        if row['receipt']:
            receipt=json.loads(row['receipt']);reservation=json.loads(row['reservation'])
            actual={'input_tokens':receipt.get('prompt_tokens',0),'output_tokens':receipt.get('completion_tokens',0),
                'amount':details.get('cost',billed_amount(reservation,receipt,legacy=True))}
            if reservation.get('kind')=='image_calls':actual.update(input_tokens=0,output_tokens=0)
            for k in KINDS:expected[k]+=actual[k]
        elif row['status'] in {'reserved','unknown'}:
            for k,v in ModelLedger(store).effective_reserved(job,call,json.loads(row['reservation'])).items():held[k]+=v
        elif row['status']=='written_off':
            for k,v in details['writeoff'].items():expected[k]+=v
    for row in store.db.execute('SELECT * FROM model_entries WHERE job=? ORDER BY id',(job,)):
        values=json.loads(row['amounts']);kind=row['kind']
        if row['call_id'] is not None and row['call_id'] not in calls:problems.append({'entry_id':row['id'],'error':'orphan_call'})
        for k,v in values.items():
            if kind in {'settle','unknown_writeoff','adjustment'}:journal[k]+=v
            if kind=='reserve':journal_held[k]+=v
            if kind=='release':journal_held[k]-=v
    accounts={r['kind']:r for r in store.db.execute("SELECT * FROM model_budget_accounts WHERE scope='run' AND id=?",(job,))}
    delta={k:{'journal':journal[k]-expected[k],'accounts':(accounts[k]['used'] if k in accounts else 0)-expected[k],
        'held_journal':journal_held[k]-held[k],'held_accounts':(accounts[k]['reserved'] if k in accounts else 0)-held[k]} for k in KINDS}
    ok=not problems and not any(v for row in delta.values() for v in row.values())
    return {'ok':ok,'spent':expected,'reserved':held,'differences':delta,'problems':problems}


def require_reconciled(store,job):
    result=reconcile(store,job)
    if not result['ok']:
        store.event(job,'budget','model_reconciliation_failed',result)
        raise NeedsInput('model_reconciliation_failed','Call facts, journal and accounts differ; inspect production-report before new calls')
    return result


def annotate(store,job,call,**values):
    prior=store.get(job,'model_call_details',call) or {}
    record(store,job,'model_call_details',call,prior|values)


def writeoff(store,job,call,*,input_tokens,output_p95=None,note,operator,now=None,ttl_seconds=86400,at_reserved=False):
    """Explicit estimated closure, never a fabricated supplier receipt.

    Input must be a measured tokenizer count supplied by reconciliation; byte
    estimates from the runtime are deliberately not passed off as tokenization.
    """
    from .model_budget import ModelLedger,price
    if not note.strip() or not operator.strip():raise AgentError('Writeoff requires reason and operator')
    now=time.time() if now is None else now
    initialize(store,job)
    with store.transaction():
        row=store.db.execute('SELECT * FROM model_calls WHERE job=? AND id=?',(job,call)).fetchone()
        if not row:raise AgentError('Unknown model call')
        details=store.get(job,'model_call_details',call)
        if row['status']=='written_off':return details
        if row['status']!='unknown' or row['receipt']:raise AgentError('Only unknown usage can be written off')
        created=details.get('created_at')
        reservation=json.loads(row['reservation'])
        if reservation.get('kind')=='image_calls':raise AgentError('Image calls require supplier reconciliation')
        held=ModelLedger(store).effective_reserved(job,call,reservation)
        if at_reserved:
            actual=held.copy()
        else:
            if created is None:raise AgentError('Legacy call lacks a verifiable timestamp; reconcile it explicitly')
            if now-created<ttl_seconds:raise AgentError('Unknown call has not reached TTL')
            cap=reservation.get('requested_tokens',{}).get('output_tokens',held['output_tokens'])
            if type(input_tokens) is not int or not 0<=input_tokens<=held['input_tokens']:raise AgentError('Invalid measured input count')
            if output_p95 is not None and (type(output_p95) is not int or output_p95<0):raise AgentError('Invalid stage output p95')
            output=min(cap,cap if output_p95 is None else output_p95)
            actual={'input_tokens':input_tokens,'output_tokens':output,'amount':price(input_tokens,output,TokenPrice.model_validate(reservation['prices']))}
        if any(actual[k]>held[k] for k in KINDS):raise AgentError('Estimated writeoff exceeds reservation')
        entry(store,job,call,'unknown_writeoff',actual,reason=note,operator=operator);entry(store,job,call,'release',held)
        for scope,ident in ModelLedger(store).scopes(job):
            for k,v in actual.items():store.db.execute('UPDATE model_budget_accounts SET used=used+?,reserved=reserved-? WHERE scope=? AND id=? AND kind=?',(v,held[k],scope,ident,k))
        annotate(store,job,call,estimated=True,cost=actual['amount'],writeoff=actual,settled_at=now,note=note,operator=operator)
        store.db.execute("UPDATE model_calls SET status='written_off' WHERE job=? AND id=?",(job,call))
        if at_reserved:
            audit={'call_id':call,'note':note,'estimated':True,'basis':'reserved','amounts':actual,'status':'written_off'}
            record(store,job,'model_manual_reconciliations',call,audit)
            store.db.execute('INSERT INTO events(job,stage,type,data) VALUES(?,?,?,?)',
                (job,row['stage'],'model_usage_estimated_from_reservation',canonical(audit)))
    require_reconciled(store,job)
    return store.get(job,'model_call_details',call)


def report(store,job):
    initialize(store,job)
    from .learning_forecast import forecast_report
    groups=defaultdict(lambda:{'calls':0,'input_tokens':0,'output_tokens':0,'cost':0,'input_mean':0})
    images=Counter();image_stages=defaultdict(Counter);unknown=[];calls=[]
    for row in store.db.execute('SELECT * FROM model_calls WHERE job=? ORDER BY rowid',(job,)):
        details=store.get(job,'model_call_details',row['id']) or {};receipt=json.loads(row['receipt']) if row['receipt'] else {}
        stage=details.get('stage',row['stage']);attempt=details.get('attempt',1);g=groups[(stage,row['model'],attempt)]
        g['calls']+=1;g['input_tokens']+=receipt.get('prompt_tokens',0);g['output_tokens']+=receipt.get('completion_tokens',0);g['cost']+=details.get('cost',0)
        for asset in details.get('asset_ids',[]):
            if asset is not None:images[asset]+=1;image_stages[asset][stage]+=1
        if row['status'] in {'unknown','reserved'}:unknown.append({'call_id':row['id'],'status':row['status'],'created_at':details.get('created_at')})
        calls.append({'call_id':row['id'],'stage':row['stage'],'model':row['model'],'status':row['status'],**details})
    return {'job':job,'reconciliation':reconcile(store,job),
        'stage_model_attempt':[{'stage':s,'model':m,'attempt':a,**v,'input_mean':v['input_tokens']/v['calls']} for (s,m,a),v in groups.items()],
        'image_sends':dict(images),'image_stage_sends':{k:dict(v) for k,v in image_stages.items()},
        'mean_image_sends':sum(images.values())/len(images) if images else None,'unknown':unknown,'calls':calls,
        'quality':store.records(job,'learning_quality'),'evaluation':store.records(job,'learning_evaluations'),
        'stage_estimates':store.records(job,'learning_stage_estimates'),'forecast':forecast_report(store,job),
        'maintenance':store.get(job,'model_maintenance','latest'),
        'estimated_expenses':{'calls':[c['call_id'] for c in calls if c.get('estimated') and 'cost' in c],
            'amount':sum(c['cost'] for c in calls if c.get('estimated') and 'cost' in c)},'cost_unit':'nano_currency',
        'legacy_image_coverage_complete':not any(c.get('legacy') and not c.get('asset_ids') for c in calls)}


def correct_supplier_cost(store,job,call,*,reason,operator):
    """Manual correction of legacy max(quote, supplier) accounting, once per call."""
    if not reason.strip() or not operator.strip():raise AgentError('Adjustment requires reason and operator')
    from .model_budget import ModelLedger
    initialize(store,job)
    with store.transaction():
        prior=store.get(job,'model_cost_adjustments',call)
        if prior:return prior
        row=store.db.execute('SELECT * FROM model_calls WHERE job=? AND id=?',(job,call)).fetchone()
        if not row or not row['receipt']:raise AgentError('Adjustment needs a known supplier receipt')
        reservation=json.loads(row['reservation']);receipt=json.loads(row['receipt'])
        if 'cost' not in receipt or receipt.get('billing_unit')!=reservation['currency']:raise AgentError('Supplier cost and matching unit are required')
        details=store.get(job,'model_call_details',call);actual=billed_amount(reservation,receipt);delta=actual-details['cost']
        amounts={'input_tokens':0,'output_tokens':0,'amount':delta}
        entry(store,job,call,'adjustment',amounts,reason=reason,operator=operator)
        for scope,ident in ModelLedger(store).scopes(job):
            store.db.execute("UPDATE model_budget_accounts SET used=used+? WHERE scope=? AND id=? AND kind='amount'",(delta,scope,ident))
        annotate(store,job,call,cost=actual,cost_basis='supplier',estimated=False)
        value={'call_id':call,'before':details['cost'],'after':actual,'delta':delta,'reason':reason,'operator':operator}
        record(store,job,'model_cost_adjustments',call,value)
    require_reconciled(store,job)
    return value


def mark_unknown(store,job,stage):
    with store.transaction():
        store.db.execute("UPDATE model_calls SET status='unknown' WHERE job=? AND stage=? AND status='reserved'",(job,stage))


def reconcile_written_off(store,job,call,receipt,*,note=None):
    """Replace an estimate with a late actual bill through a signed adjustment."""
    from .model_budget import ModelLedger
    from .relay import validated_usage
    receipt=validated_usage(receipt);ledger=ModelLedger(store)
    with store.transaction():
        row=store.db.execute('SELECT * FROM model_calls WHERE job=? AND id=?',(job,call)).fetchone()
        if not row or row['status']!='written_off':raise AgentError('Late reconciliation needs a written-off call')
        reservation=json.loads(row['reservation']);details=store.get(job,'model_call_details',call)
        if receipt.get('model')!=row['model'] or not {'prompt_tokens','completion_tokens'}<=set(receipt):raise AgentError('Complete actual token usage required')
        if 'cost' in receipt and receipt.get('billing_unit')!=reservation['currency']:raise AgentError('Late receipt currency differs')
        actual={'input_tokens':receipt['prompt_tokens'],'output_tokens':receipt['completion_tokens'],'amount':billed_amount(reservation,receipt)}
        delta={k:actual[k]-details['writeoff'][k] for k in KINDS}
        entry(store,job,call,'adjustment',delta,reason='Late supplier receipt replaces automatic/manual estimate',operator='supplier-reconciliation')
        for scope,ident in ledger.scopes(job):
            for k,v in delta.items():store.db.execute('UPDATE model_budget_accounts SET used=used+? WHERE scope=? AND id=? AND kind=?',(v,scope,ident,k))
        over=ledger.total_tokens(job)['overrun'] or any(store.db.execute('SELECT 1 FROM model_budget_accounts WHERE scope=? AND id=? AND used+reserved>ceiling',(s,i)).fetchone() for s,i in ledger.scopes(job))
        status='overrun' if over else 'settled'
        store.db.execute('UPDATE model_calls SET status=?,receipt=? WHERE job=? AND id=?',(status,canonical(receipt),job,call))
        annotate(store,job,call,cost=actual['amount'],input_tokens=actual['input_tokens'],output_tokens=actual['output_tokens'],
            estimated='cost' not in receipt,cost_basis='late_supplier' if 'cost' in receipt else 'late_actual_tokens',settled_at=time.time())
        record(store,job,'model_writeoff_reconciliations',call,{'actual':actual,'adjustment':delta,'original_estimate':details['writeoff']})
        if note:
            audit={'call_id':call,'note':note,'receipt':receipt,'previous_status':'written_off','status':status}
            record(store,job,'model_manual_reconciliations',call,audit)
            store.db.execute('INSERT INTO events(job,stage,type,data) VALUES(?,?,?,?)',
                (job,row['stage'],'model_usage_manually_reconciled',canonical(audit)))
    require_reconciled(store,job)
    if over:raise NeedsInput('model_budget_exceeded','Late actual usage exceeded the aggregate budget; billing facts retained')
    return status
