"""Durable reservations and settlement. Unknown outcomes retain their reservations."""
from decimal import Decimal, ROUND_CEILING
import json

from .domain import AgentConfig,AgentError, NeedsInput, CostLimits, TokenPrice
from .storage import canonical, digest


def nano(value):
    result=int((Decimal(value)*1_000_000_000).to_integral_value(rounding=ROUND_CEILING))
    if not 0<=result<9_000_000_000_000_000_000:raise AgentError('Model monetary value exceeds ledger bounds')
    return result


def price(tokens_in,tokens_out,rates):
    return nano((Decimal(tokens_in)*Decimal(rates.input_per_million)+Decimal(tokens_out)*Decimal(rates.output_per_million))/1_000_000)


def increase_execution_limits(store,job,*,total_token_limit,model_requests,note,amount=None):
    """Explicit standalone allowance increase; never resume work or reset a ledger."""
    if not isinstance(note,str) or not note.strip() or len(note)>1000:raise AgentError('Budget increase requires an authorization note')
    action={'total_token_limit':total_token_limit,'model_requests':model_requests,'note':note}
    if amount is not None:action['amount']=str(amount)
    key=digest(action)
    with store.transaction():
        store.check_cancel(job)
        info=store.job(job)
        if info['status']=='running':raise AgentError('Stop the active executor before increasing limits')
        if store.db.execute('SELECT 1 FROM runs WHERE id=?',(job,)).fetchone() or store.db.execute('SELECT 1 FROM production_round_members WHERE job=?',(job,)).fetchone():
            raise AgentError('Use the owning managed or production-round budget policy')
        prior=store.get(job,'execution_budget_changes',key)
        if prior:return prior
        before=info['config'];updated=json.loads(canonical(before))
        if (type(total_token_limit) is not int or type(model_requests) is not int
            or before.get('total_token_limit') is None or total_token_limit<before['total_token_limit']
            or model_requests<before['limits']['model_requests']
            or (total_token_limit,model_requests)==(before['total_token_limit'],before['limits']['model_requests'])):
            raise AgentError('Execution ceilings must increase explicitly without reducing any limit')
        updated['total_token_limit']=total_token_limit;updated['limits']['model_requests']=model_requests
        if amount is not None:
            if not before.get('model_budget') or nano(amount)<=nano(before['model_budget']['run']['amount']):raise AgentError('Monetary allowance must explicitly increase')
            updated['model_budget']['run']['amount']=str(amount)
        AgentConfig.model_validate(updated)
        receipt={'before':{'total_token_limit':before['total_token_limit'],'model_requests':before['limits']['model_requests']},
            'after':{'total_token_limit':total_token_limit,'model_requests':model_requests},'note':note,
            'config_before':before,'monetary_policy_unchanged':amount is None,'usage_and_unknown_reservations_retained':True}
        if amount is not None:
            receipt['after']['amount']=str(amount)
            store.db.execute("UPDATE model_budget_accounts SET ceiling=? WHERE scope='run' AND id=? AND kind='amount'",(nano(amount),job))
        store.db.execute('UPDATE jobs SET config=? WHERE id=?',(canonical(updated),job))
        store.db.execute('INSERT INTO records VALUES(?,?,?,?)',(job,'execution_budget_changes',key,canonical(receipt)))
        store.db.execute('INSERT INTO events(job,stage,type,data) VALUES(?,?,?,?)',
            (job,'budget','execution_limits_increased',canonical(receipt)))
    return receipt


class ModelLedger:
    def __init__(self,store):
        self.store=store;self.db=store.db

    def scopes(self,job):
        run=self.db.execute('SELECT task_id,batch_id FROM runs WHERE id=?',(job,)).fetchone()
        member=self.db.execute('SELECT round_id FROM production_round_members WHERE job=?',(job,)).fetchone()
        return [('run',job)]+([('task',run['task_id']),('batch',run['batch_id'])] if run else [])+([('round',member['round_id'])] if member else [])

    def attach_round(self,job,parent=None):
        config=self.store.job(job)['config']
        if not config.get('controlled_production'):return
        member=self.db.execute('SELECT round_id FROM production_round_members WHERE job=?',(parent or '',)).fetchone()
        if parent and not member:raise AgentError('A budget parent must belong to a controlled production round in this database')
        ident=member['round_id'] if member else job
        with self.store.transaction():
            self.db.execute('INSERT OR IGNORE INTO production_rounds VALUES(?,?)',(ident,canonical(config)))
            original=json.loads(self.db.execute('SELECT config FROM production_rounds WHERE id=?',(ident,)).fetchone()[0])
            if config['model_budget']['currency']!=original['model_budget']['currency']:raise AgentError('Round currency cannot change')
            self.db.execute('INSERT OR IGNORE INTO production_round_members VALUES(?,?)',(job,ident))

    def validate_parent(self,parent,config):
        if not parent:return
        member=self.db.execute('SELECT round_id FROM production_round_members WHERE job=?',(parent,)).fetchone()
        if not member or not config.controlled_production:raise AgentError('Controlled budget parent is unavailable')
        original=json.loads(self.db.execute('SELECT config FROM production_rounds WHERE id=?',(member[0],)).fetchone()[0])
        if config.model_budget.currency!=original['model_budget']['currency']:raise AgentError('Round currency cannot change')

    def scope_limits(self,scope,ident,policy):
        if scope!='round':return getattr(policy,scope)
        config=json.loads(self.db.execute('SELECT config FROM production_rounds WHERE id=?',(ident,)).fetchone()[0])
        return CostLimits.model_validate(config['model_budget']['run'])

    def round_count(self,job,category):
        member=self.db.execute('SELECT round_id FROM production_round_members WHERE job=?',(job,)).fetchone()
        if not member:return
        config=json.loads(self.db.execute('SELECT config FROM production_rounds WHERE id=?',(member[0],)).fetchone()[0])
        count=self.db.execute('SELECT COALESCE(SUM(used),0) FROM counters JOIN production_round_members ON counters.job=production_round_members.job WHERE round_id=? AND kind=?',(member[0],category)).fetchone()[0]
        if count>=config['limits'][category]:raise NeedsInput('model_budget_exceeded','Shared production-round request/image count exhausted')

    def consume_image(self,job,limit):
        with self.store.transaction():
            self.round_count(job,'image_calls')
            self.store.consume(job,'image_calls',limit)

    def total_tokens(self,job):
        row=self.db.execute('SELECT config FROM jobs WHERE id=?',(job,)).fetchone()
        if not row:row=self.db.execute('SELECT config FROM runs WHERE id=?',(job,)).fetchone()
        limit=json.loads(row['config']).get('total_token_limit') if row else None
        # Older jobs retain their frozen policy; never invent or reset historical usage.
        rows=self.db.execute("SELECT used,reserved FROM model_budget_accounts WHERE scope='run' AND id=? AND kind IN ('input_tokens','output_tokens')",(job,)).fetchall()
        used=sum(r['used'] for r in rows);reserved=sum(r['reserved'] for r in rows)
        member=self.db.execute('SELECT round_id FROM production_round_members WHERE job=?',(job,)).fetchone()
        if member:
            config=json.loads(self.db.execute('SELECT config FROM production_rounds WHERE id=?',(member[0],)).fetchone()[0])
            rows=self.db.execute("SELECT used,reserved FROM model_budget_accounts WHERE scope='round' AND id=? AND kind IN ('input_tokens','output_tokens')",(member[0],)).fetchall()
            group_used=sum(r['used'] for r in rows);group_reserved=sum(r['reserved'] for r in rows)
            return {'ceiling':config['total_token_limit'],'used':group_used,'reserved':group_reserved,'round_id':member[0],
                'remaining':max(0,min(config['total_token_limit']-group_used-group_reserved,limit-used-reserved)),
                'overrun':group_used+group_reserved>config['total_token_limit'] or used+reserved>limit}
        return {'ceiling':limit,'used':used,'reserved':reserved,
                'remaining':max(0,limit-used-reserved) if limit is not None else None,
                'overrun':limit is not None and used+reserved>limit}

    def effective_reserved(self,job,call,reservation):
        reviewed=self.store.get(job,'model_reservation_reviews',call)
        if not reviewed:return reservation['reserved']
        if reviewed['original_reservation_hash']!=digest(reservation):raise AgentError('Reviewed reservation identity changed')
        return reviewed['reserved']

    def review_unknown_context(self,job,call,body,note):
        """Bound a legacy first text request from its reconstructed, frozen input.

        This is a reservation review, never a supplier usage receipt. Only the
        first compare request is reconstructible without a saved conversation.
        """
        from . import model_audit
        model_audit.initialize(self.store,job)
        if not isinstance(note,str) or not note.strip():raise AgentError('Reservation review needs an explicit continuation reason')
        row=self.db.execute('SELECT * FROM model_calls WHERE job=? AND id=?',(job,call)).fetchone()
        if not row or row['status']!='unknown' or row['receipt'] is not None or call.rsplit(':',1)[-1]!='1':
            raise AgentError('Only a finished unknown first request can be reconstructed')
        reservation=json.loads(row['reservation'])
        stage=self.db.execute('SELECT * FROM stages WHERE job=? AND key=?',(job,row['stage'])).fetchone()
        if not stage or stage['task']!='compare' or stage['status']=='succeeded':raise AgentError('Legacy request reconstruction requires an unfinished compare stage')
        config=self.store.job(job)['config'];profile=config.get('text_model')
        if (not profile or not isinstance(body,dict) or body.get('model')!=row['model'] or row['model']!=profile['model_id'] or
            body.get('max_tokens')!=profile['provider_options'].get('max_tokens',4096) or body.get('max_tokens')>reservation['reserved']['output_tokens']):
            raise AgentError('Reconstructed provider/model/output ceiling differs')
        messages=body.get('messages',[])
        if len(messages)!=2 or [m.get('role') for m in messages]!=['system','user']:raise AgentError('Reconstruction must contain the original first request only')
        content=messages[1].get('content')
        if isinstance(content,list):
            if len(content)!=1 or content[0].get('type')!='text':raise AgentError('Legacy reconstruction cannot estimate image inputs')
            content=content[0].get('text')
        try:envelope=json.loads(content)
        except (TypeError,ValueError) as error:raise AgentError('Invalid reconstructed stage envelope') from error
        if set(envelope)!={'payload','image_resources'} or envelope['image_resources']!=[]:raise AgentError('Reconstructed stage envelope differs')
        identity={'task':'compare','payload':envelope['payload'],'model':profile['model_id'],'provider':profile['provider_module'],
            'execution':config['execution'],'workflow_version':4,'model_role':'text'}
        if profile['provider_options']:identity['provider_options']=profile['provider_options']
        if digest(identity)!=stage['input_hash']:
            # JSON.stringify represents integral floats as integers. Compare
            # the wire payload with the original checkpoint values, then verify
            # the unchanged original hash (rather than rewriting that hash).
            import re
            match=re.fullmatch(r'round-(\d+)-compare',row['stage'])
            original=None
            if match:
                index=int(match[1])
                previous=self.db.execute('SELECT data FROM rounds WHERE job=? AND idx=?',(job,index-1)).fetchone() if index>1 else None
                seed=self.store.get(job,'seed_learning','seed') if index==1 else None
                observation=self.db.execute('SELECT result FROM stages WHERE job=? AND key=? AND status=\'succeeded\'',(job,f'round-{index}-observe')).fetchone()
                if observation and (previous or seed):
                    original={'style':json.loads(previous['data'])['output_style'] if previous else seed['style'],'observation':json.loads(observation['result'])}
            def normalize(value):
                if isinstance(value,float) and value.is_integer():return int(value)
                if isinstance(value,dict):return {k:normalize(v) for k,v in value.items()}
                if isinstance(value,list):return [normalize(v) for v in value]
                return value
            if original is None or digest(normalize(original))!=digest(normalize(envelope['payload'])):
                raise AgentError('Reconstructed request does not match the frozen stage input')
            identity['payload']=original
            if digest(identity)!=stage['input_hash']:raise AgentError('Original checkpoint input identity differs')
        from pathlib import Path
        import subprocess
        from .domain import TASK_SCHEMAS
        module=(Path(__file__).resolve().parents[2]/'services/pi-runner/stage-contract.mjs').as_uri()
        script='import {stagePrompt} from '+json.dumps(module)+';let s="";for await (const c of process.stdin)s+=c;const d=JSON.parse(s);process.stdout.write(JSON.stringify(stagePrompt("compare",d.schema,d.payload)));'
        rendered=subprocess.run(['node','--input-type=module','-e',script],input=canonical({'schema':TASK_SCHEMAS['compare'].model_json_schema(),'payload':envelope['payload']}),capture_output=True,text=True,timeout=10)
        if rendered.returncode or messages[0].get('content')!=json.loads(rendered.stdout):raise AgentError('Reconstructed system instructions differ')
        if body.get('stream')!=profile['provider_options'].get('stream',False):raise AgentError('Reconstructed stream setting differs')
        for key in ('reasoning_effort','thinking','response_format'):
            if body.get(key)!=profile['provider_options'].get(key):raise AgentError('Reconstructed provider settings differ')
        raw=json.dumps(body,ensure_ascii=False,separators=(',',':')).encode()
        import hashlib
        # UTF-8 bytes already conservatively cover text tokens. Keep substantial
        # additional headroom for provider framing; preserve the full output cap.
        bound=min(reservation['reserved']['input_tokens'],len(raw)*3+65536)
        amounts={'input_tokens':bound,'output_tokens':reservation['reserved']['output_tokens'],
            'amount':price(bound,reservation['reserved']['output_tokens'],TokenPrice.model_validate(reservation['prices']))}
        review={'original_reservation_hash':digest(reservation),'stage_input_hash':stage['input_hash'],
            'body_sha256':hashlib.sha256(raw).hexdigest(),'body_bytes':len(raw),'reserved':amounts,'note':note,
            'basis':'reconstructed_first_text_request_with_3x_UTF8_bytes_plus_65536_headroom',
            'actual_usage_known':False,'original_reserved':reservation['reserved']}
        with self.store.transaction():
            prior=self.store.get(job,'model_reservation_reviews',call)
            if prior:
                if prior!=review:raise AgentError('Conflicting reservation review')
                return prior
            for scope,ident in self.scopes(job):
                for kind,value in amounts.items():
                    before=reservation['reserved'][kind]
                    account=self.db.execute('SELECT reserved FROM model_budget_accounts WHERE scope=? AND id=? AND kind=?',(scope,ident,kind)).fetchone()
                    if not account or account['reserved']<before:raise AgentError('Reservation accounts cannot be reconciled')
                    self.db.execute('UPDATE model_budget_accounts SET reserved=reserved+? WHERE scope=? AND id=? AND kind=?',(value-before,scope,ident,kind))
            self.store.put(job,'model_reservation_reviews',call,review)
            model_audit.entry(self.store,job,call,'release',{k:reservation['reserved'][k]-v for k,v in amounts.items()})
        self.store.event(job,row['stage'],'unknown_reservation_reviewed',{'call_id':call,**review})
        return review

    def reserve(self,job,call,stage,model,input_estimate,output_cap,policy,limits,*,image_amount=None,context_mode=False):
        from . import model_audit
        model_audit.require_reconciled(self.store,job)
        if image_amount is None and (type(input_estimate) is not int or input_estimate<0 or input_estimate>policy.per_request_input_tokens or type(output_cap) is not int or not 1<=output_cap<=128000):
            raise NeedsInput('model_budget_exceeded','Model request context/output exceeds its reservation bounds')
        if image_amount is None and model not in policy.prices:raise NeedsInput('model_budget_unknown','No explicit price for the selected model')
        if image_amount is None and policy.per_request_output_tokens is not None and output_cap>policy.per_request_output_tokens:
            raise NeedsInput('model_budget_exceeded','Output reservation exceeds the configured per-request ceiling')
        amounts={'input_tokens':policy.per_request_input_tokens,'output_tokens':output_cap,'amount':price(policy.per_request_input_tokens,output_cap,policy.prices[model])} if image_amount is None else {'input_tokens':0,'output_tokens':0,'amount':nano(image_amount)}
        identity={'stage':stage,'model':model,'currency':policy.currency,'prices':policy.prices[model].model_dump() if image_amount is None else {},'reserved':amounts}
        if image_amount is None:identity['requested_tokens']={'input_tokens':policy.per_request_input_tokens,'output_tokens':output_cap}
        if context_mode and image_amount is None:
            headroom=self.store.get(job,'model_output_headroom',model)
            if headroom:
                if not self.store.get(job,'model_overrun_reviews',headroom['reviewed_call']) or type(headroom['tokens']) is not int or not output_cap<=headroom['tokens']<=128000:
                    raise AgentError('Invalid reviewed output headroom')
                amounts['output_tokens']=headroom['tokens']
                identity['output_headroom']=headroom
            amounts['input_tokens']=min(policy.per_request_input_tokens,input_estimate+max(4096,(input_estimate+3)//4))
            amounts['amount']=price(amounts['input_tokens'],amounts['output_tokens'],policy.prices[model])
            identity['context_bound']={'version':1,'input_estimate':input_estimate}
        if image_amount is not None:identity['kind']='image_calls'
        # Creating accounts is not a grant. Keep their initial limits visible even when the first grant is denied.
        with self.store.transaction():
            for scope,ident in self.scopes(job):
                cap=self.scope_limits(scope,ident,policy)
                for kind,ceiling in {'input_tokens':cap.input_tokens,'output_tokens':cap.output_tokens,'amount':nano(cap.amount)}.items():
                    self.db.execute('INSERT OR IGNORE INTO model_budget_accounts VALUES(?,?,?,?,?,0,0)',(scope,ident,kind,policy.currency,ceiling))
        with self.store.transaction():
            self.store.check_cancel(job)
            prior=self.db.execute('SELECT * FROM model_calls WHERE job=? AND id=?',(job,call)).fetchone()
            if prior:
                previous=json.loads(prior['reservation'])
                if (image_amount is not None and previous!=identity) or (image_amount is None and
                    {k:v for k,v in previous.items() if k!='reserved'}!={k:v for k,v in identity.items() if k!='reserved'}):
                    raise AgentError('Model reservation identity conflict')
                raise NeedsInput('model_budget_unknown','A previously granted model call cannot be replayed')
            member=self.db.execute('SELECT round_id FROM production_round_members WHERE job=?',(job,)).fetchone()
            jobs=[r[0] for r in self.db.execute('SELECT job FROM production_round_members WHERE round_id=?',(member[0],))] if member else [job]
            calls=[dict(r) for sibling in jobs for r in self.db.execute('SELECT job,id,status FROM model_calls WHERE job=?',(sibling,))]
            if any(r['status']=='overrun' for r in calls):
                raise NeedsInput('model_budget_exceeded','Explicitly increase the budget after the recorded overrun')
            unresolved=[r for r in calls if r['status'] in {'reserved','unknown'}]
            if any(row['status']=='reserved' or not self.store.get(row['job'],'model_usage_waivers',row['id']) for row in unresolved):
                raise NeedsInput('model_budget_unknown','Reconcile the previous model outcome before making another call')
            total=self.total_tokens(job)
            if total['ceiling'] is not None and image_amount is None:
                available=total['remaining']-amounts['output_tokens']
                if available<input_estimate or available<0:
                    raise NeedsInput('model_budget_exceeded','Run total input plus output token reservation exceeds the frozen limit')
                # Near the ceiling, reserve at most the remaining input capacity.
                # The conservative current context estimate must fit that grant.
                amounts['input_tokens']=min(amounts['input_tokens'],available)
                amounts['amount']=price(amounts['input_tokens'],amounts['output_tokens'],policy.prices[model])
            if total['ceiling'] is not None and total['used']+total['reserved']+amounts['input_tokens']+amounts['output_tokens']>total['ceiling']:
                raise NeedsInput('model_budget_exceeded','Run total input plus output token reservation exceeds the frozen limit')
            for scope,ident in self.scopes(job):
                for kind,value in amounts.items():
                    account=self.db.execute('SELECT * FROM model_budget_accounts WHERE scope=? AND id=? AND kind=?',(scope,ident,kind)).fetchone()
                    if account['currency']!=policy.currency:raise AgentError('Budget currency cannot change')
                    if account['used']+account['reserved']+value>account['ceiling']:
                        raise NeedsInput('model_budget_exceeded',f'{scope} {kind} reservation exceeds remaining budget')
            category='model_requests' if image_amount is None else 'image_calls'
            self.round_count(job,category)
            self.store.consume(job,category,getattr(limits,category),stage if image_amount is None else None,limits.stage_requests if image_amount is None else None)
            self.db.execute('INSERT INTO model_calls VALUES(?,?,?,?,?,?,?)',(job,call,stage,model,'reserved',canonical(identity),None))
            model_audit.entry(self.store,job,call,'reserve',amounts)
            model_audit.annotate(self.store,job,call,call_id=call,created_at=__import__('time').time(),
                price_version=digest(identity['prices']),budget_version_id=model_audit.budget_version(self.store,job),estimated=False)
            for scope,ident in self.scopes(job):
                for kind,value in amounts.items():self.db.execute('UPDATE model_budget_accounts SET reserved=reserved+? WHERE scope=? AND id=? AND kind=?',(value,scope,ident,kind))
        self.store.event(job,stage,'model_budget_reserved',{'call_id':call,'model':model,'currency':policy.currency,'reserved':amounts})

    def settle(self,job,call,receipt,*,manual=False):
        from . import model_audit
        model_audit.initialize(self.store,job)
        from .relay import validated_usage
        try:receipt=validated_usage(receipt)
        except AgentError:
            # Invalid provider metadata is an unknown bill, never a free or successful call.
            receipt={}
        previous=self.db.execute('SELECT status FROM model_calls WHERE job=? AND id=?',(job,call)).fetchone()
        if manual and previous and previous['status']=='written_off':
            return model_audit.reconcile_written_off(self.store,job,call,receipt)
        problem=None
        with self.store.transaction():
            row=self.db.execute('SELECT * FROM model_calls WHERE job=? AND id=?',(job,call)).fetchone()
            if not row:raise AgentError('Unknown model reservation')
            reservation=json.loads(row['reservation'])
            held=self.effective_reserved(job,call,reservation)
            self.db.execute('INSERT INTO records VALUES(?,?,?,?) ON CONFLICT(job,kind,key) DO UPDATE SET data=excluded.data',
                (job,'model_usage_observations',call,canonical(receipt)))
            if row['receipt']:
                if json.loads(row['receipt'])!=receipt:raise AgentError('Conflicting repeated model usage receipt')
                return row['status']
            if row['status']=='written_off':raise AgentError('Written-off usage requires an explicit adjustment, not a second settlement')
            image=reservation.get('kind')=='image_calls'
            complete=all(k in receipt for k in (['cost','billing_unit'] if image else ['prompt_tokens','completion_tokens'])) and receipt.get('model')==row['model']
            compatible='cost' not in receipt or receipt.get('billing_unit')==reservation['currency']
            amount=None
            if complete and compatible:
                try:
                    amount=model_audit.billed_amount(reservation,receipt)
                except AgentError:complete=False
            if not complete or not compatible:
                self.db.execute("UPDATE model_calls SET status='unknown' WHERE job=? AND id=?",(job,call))
                problem='model_budget_unknown'
            else:
                actual={'input_tokens':0 if image else receipt['prompt_tokens'],'output_tokens':0 if image else receipt['completion_tokens'],'amount':amount}
                over=any(actual[k]>held[k] for k in actual)
                for scope,ident in self.scopes(job):
                    for kind,value in actual.items():
                        self.db.execute('UPDATE model_budget_accounts SET reserved=reserved-?,used=used+? WHERE scope=? AND id=? AND kind=?',(held[kind],value,scope,ident,kind))
                    over=over or bool(self.db.execute('SELECT 1 FROM model_budget_accounts WHERE scope=? AND id=? AND used+reserved>ceiling',(scope,ident)).fetchone())
                over=over or self.total_tokens(job)['overrun']
                status='overrun' if over else 'settled'
                self.db.execute('UPDATE model_calls SET status=?,receipt=? WHERE job=? AND id=?',(status,canonical(receipt),job,call))
                model_audit.entry(self.store,job,call,'settle',actual)
                model_audit.entry(self.store,job,call,'release',held)
                model_audit.annotate(self.store,job,call,cost=amount,
                    input_tokens=actual['input_tokens'],output_tokens=actual['output_tokens'],cached_tokens=receipt.get('cached_tokens',0),
                    cost_basis='supplier' if 'cost' in receipt else 'token_price',settled_at=__import__('time').time(),estimated='cost' not in receipt)
                if over:problem='model_budget_exceeded'
            # Billing facts commit even when execution must stop.
        self.store.event(job,row['stage'],'model_budget_settled',{'call_id':call,'status':problem or 'settled','manual':manual})
        model_audit.require_reconciled(self.store,job)
        if problem:raise NeedsInput(problem,'Model usage is unknown or exceeds its reserved budget; execution paused')
        return 'settled'

    def snapshot(self,job):
        result={'total_tokens':self.total_tokens(job),
                'accounts':[dict(r) for scope,ident in self.scopes(job) for r in self.db.execute('SELECT * FROM model_budget_accounts WHERE scope=? AND id=? ORDER BY kind',(scope,ident))],
                'calls':[dict(r)|{'reservation':json.loads(r['reservation']),'receipt':json.loads(r['receipt']) if r['receipt'] else None,
                    'observed_receipt':self.store.get(job,'model_usage_observations',r['id']),
                    'reservation_review':self.store.get(job,'model_reservation_reviews',r['id']),
                    'overrun_review':self.store.get(job,'model_overrun_reviews',r['id']),
                    'continuation':self.store.get(job,'model_usage_waivers',r['id'])} for r in self.db.execute('SELECT * FROM model_calls WHERE job=? ORDER BY rowid',(job,))]}
        member=self.db.execute('SELECT round_id FROM production_round_members WHERE job=?',(job,)).fetchone()
        if member:
            result['round']={'id':member[0],'members':[r[0] for r in self.db.execute('SELECT job FROM production_round_members WHERE round_id=? ORDER BY job',(member[0],))],
                'unresolved_calls':[dict(r) for r in self.db.execute("SELECT model_calls.job,id,status,model FROM model_calls JOIN production_round_members ON model_calls.job=production_round_members.job WHERE round_id=? AND status!='settled'",(member[0],))]}
        return result

    def allow_unknown(self,job,call,note):
        if not isinstance(note,str) or not note.strip() or len(note)>1000:raise AgentError('Explicit continuation reason is required')
        with self.store.transaction():
            row=self.db.execute('SELECT status FROM model_calls WHERE job=? AND id=?',(job,call)).fetchone()
            if not row or row['status']!='unknown':raise AgentError('Only a finished call with unknown usage can be waived')
            prior=self.store.get(job,'model_usage_waivers',call)
            value={'call_id':call,'note':note,'reservation_retained':True}
            if prior:
                if prior!=value:raise AgentError('Conflicting continuation authorization')
                return
            self.store.put(job,'model_usage_waivers',call,value)
        self.store.event(job,'budget','unknown_usage_continuation',value)

    def increase(self,job,scope,limits):
        if scope not in {'run','task','batch'} or scope not in dict(self.scopes(job)):raise AgentError('Unknown model budget scope')
        ident=dict(self.scopes(job))[scope]
        cap=CostLimits.model_validate(limits)
        values={'input_tokens':cap.input_tokens,'output_tokens':cap.output_tokens,'amount':nano(cap.amount)}
        action_key=digest({'scope':scope,'id':ident,'limits':values})
        with self.store.transaction():
            if self.store.get(job,'model_budget_changes',action_key):return
            prior=list(self.db.execute('SELECT * FROM model_budget_accounts WHERE scope=? AND id=?',(scope,ident)))
            if len(prior)!=3 or any(values[r['kind']]<r['ceiling'] for r in prior) or all(values[r['kind']]==r['ceiling'] for r in prior):
                raise AgentError('Model budget ceilings must increase without resetting usage')
            for kind,value in values.items():self.db.execute('UPDATE model_budget_accounts SET ceiling=? WHERE scope=? AND id=? AND kind=?',(value,scope,ident,kind))
            # Explicit increase resolves an overrun only once every affected scope has headroom.
            safe=not self.total_tokens(job)['overrun'] and all(not self.db.execute('SELECT 1 FROM model_budget_accounts WHERE scope=? AND id=? AND used+reserved>ceiling',(s,i)).fetchone() for s,i in self.scopes(job))
            if safe:self.db.execute("UPDATE model_calls SET status='settled' WHERE job=? AND status='overrun'",(job,))
            self.db.execute('INSERT INTO records VALUES(?,?,?,?)',(job,'model_budget_changes',action_key,canonical({'scope':scope,'id':ident,'limits':values})))
        self.store.event(job,'budget','model_budget_increased',{'scope':scope,'id':ident,'limits':values})
