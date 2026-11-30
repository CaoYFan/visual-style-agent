"""Frozen whole-stage forecasts, calibrated from paid facts before new work."""
from collections import defaultdict
import json
import re
from math import ceil
from pathlib import Path

from .domain import AgentError,NeedsInput
from .model_audit import budget_version,record
from .model_budget import nano,price
from .storage import digest

STAGES=('collection_analysis','distill','revise','eval','render')


def profile(config,task):
    vision={'visual_measure','observe','observe_collection','observe_palette','organize_collection','analyze_target','plan','evaluate','evaluate_style','evaluate_set'}
    if config.text_model and config.learning_optimization and task=='organize_collection':return config.text_model
    return (config.vision_model if task in vision else config.text_model) if config.text_model else config


def workload(store,job,config):
    from .frozen_platform import uses_frozen_handoff
    policy=config.learning_optimization;settings=policy.forecast
    frozen_request = store.db.execute("SELECT request FROM jobs WHERE id=?",(job,)).fetchone() if job else None
    store_rules=config.production_workflow_version==2 and (
        not frozen_request or json.loads(frozen_request[0]).get('store_skill_renderer_version')==2)
    if settings.workload:
        if not store_rules:return settings.workload
        distill=dict(settings.workload.get('distill',{}))
        distill['patch_style']=max(distill.get('patch_style',0),1+config.store_skill_autofix_rounds)
        return settings.workload | {'distill':distill}
    n=config.reference_count+1;dims=len(policy.dimensions)
    result={s:{} for s in STAGES}
    result['distill']={'observe':n,'initialize':1,'choose':n-1,'compare':n-1,'revise':n-1,'synthesize':dims,'author':dims}
    if store_rules:
        result['distill']['patch_style']=1+config.store_skill_autofix_rounds
    if uses_frozen_handoff(config):del result['distill']['choose']
    if config.platform_options.get('reference_rule_delta')==1:
        result['distill']['refine_style']=result['distill'].pop('revise')
    slot_bound=1
    if config.collection_design_version:
        manifest=config.platform_options.get('reference_manifest')
        collected=store.get(job,'reference_sets','complete')
        if not manifest and collected:
            from .storage import file_hash
            manifest=collected['manifest']
            if file_hash(Path(manifest))!=collected['sha256']:raise AgentError('Collected reference set changed before forecast')
        if not manifest:raise NeedsInput('learning_forecast_input','Freeze the full album manifest or supply a whole-stage workload before learning')
        document=json.loads(Path(manifest).read_text());products=document.get('products',[])
        if document.get('status')!='collected' or len(products)<n:raise NeedsInput('learning_forecast_input','Frozen forecast products are incomplete')
        counts=[]
        for product in products:
            path=Path(product['asset']).resolve()
            if not path.is_relative_to(Path(manifest).resolve().parent):raise AgentError('Forecast source escaped the frozen dataset')
            source=path.with_suffix('.source.json')
            if not source.is_file():raise NeedsInput('learning_forecast_input','Full album metadata missing for forecast')
            data=json.loads(source.read_text())
            if (data.get('collection_status')!='complete' or data.get('media_scope','full')!='full'
                or any(data.get(k) for k in ('missing_media','truncated_media','missing_modules','unresolved_detail_images'))):
                raise NeedsInput('learning_forecast_input','Incomplete album cannot be forecast as complete')
            from .learning_optimization import assert_training_isolation
            assert_training_isolation(config,{'product':product,'album':data})
            counts.append(len({r['sha256'] for r in data.get('gallery',[])}))
        # A future model choice cannot select a more expensive album than these
        # largest candidate counts. Occurrence duplicates do not add observations.
        if any(v==0 for v in counts):raise NeedsInput('learning_forecast_input','An empty album cannot be forecast as complete')
        batches=ceil(counts[0]/policy.batch_size)+sum(ceil(v/policy.batch_size) for v in sorted(counts[1:],reverse=True)[:n-1])
        result['collection_analysis']={'observe_collection':batches,'organize_collection':n}
        if config.image_set_version:
            seed_data=json.loads(Path(products[0]['asset']).with_suffix('.source.json').read_text())
            occurrences=seed_data.get('media_occurrences') or seed_data.get('gallery',[])
            from .platforms.contract import platform_notice
            product_count=sum(not(platform_notice(r, seed_data)
                or seed_data.get('collection_dataset_version')==1 and r.get('order_evidence')=='variant_binding'
                and r.get('role') in {'sku','skc'}) for r in occurrences)
            slot_bound=min(60,product_count)
            from .image_sets import PLAN_CHUNK_SIZE
            result['distill'].update(analyze_target=1,plan_set=ceil(product_count/PLAN_CHUNK_SIZE))
            if config.label_content:result['distill']['plan']=slot_bound
            result['eval']={'evaluate':slot_bound,'evaluate_style':slot_bound,'evaluate_set':1}
    if policy.eval_product_ids:
        count=len(set(policy.eval_product_ids))
        result['eval']={'plan':count,'evaluate_style':count,'eval_image':count}
    if not config.learning_only:result['render']={'render_image':slot_bound if config.image_set_version else config.output_count}
    return result


def calibrated_unit(store,config,task):
    settings=config.learning_optimization.forecast
    if task in {'eval_image','render_image'}:
        amount=settings.eval_image_amount if task=='eval_image' else config.image_budget.amount_per_operation if config.image_budget else None
        if amount is None or nano(amount)==0:raise NeedsInput('learning_forecast_input','Explicit image unit cost required for '+task)
        return {'input_tokens':0,'output_tokens':0,'amount':nano(amount),'basis':'configured_image_cost','samples':0}
    selected=profile(config,task);rates=config.model_budget.prices.get(selected.model_id)
    if rates is None:raise NeedsInput('model_budget_unknown','Missing forecast price for '+selected.model_id)
    rows=[]
    # Restrict to the same execution mode, model, currency and frozen price.
    for row in store.db.execute('SELECT c.*,j.config FROM model_calls c JOIN jobs j ON j.id=c.job WHERE c.model=? AND c.receipt IS NOT NULL',(selected.model_id,)):
        source=json.loads(row['config']);reservation=json.loads(row['reservation']);receipt=json.loads(row['receipt'])
        if source['execution']!=config.execution or reservation['currency']!=config.model_budget.currency or digest(reservation['prices'])!=digest(rates.model_dump()):continue
        meta=store.get(row['job'],'model_call_details',row['id']) or {}
        actual_task=meta.get('task')
        if not actual_task:
            stage=store.db.execute('SELECT task FROM stages WHERE job=? AND key=?',(row['job'],row['stage'])).fetchone()
            actual_task=stage['task'] if stage else None
        if actual_task==task and {'prompt_tokens','completion_tokens'}<=set(receipt):rows.append((row,receipt))
    if config.image_set_version and task in {'evaluate','evaluate_style'}:
        groups={}
        for row,receipt in rows:
            match=re.match(r'generation-(\d+)-attempt-\d+-slot-(slot-\d+)-(?:evaluate|style)(?:-|$)',row['stage'])
            if not match:continue
            closed=store.get(row['job'],'image_set_outputs',match[2])
            if not closed or not closed['run_id'].startswith('generation-'+match[1]+'-attempt-'):continue
            groups.setdefault((row['job'],match[1],match[2]),[]).append((row,receipt))
        if len(groups)>=settings.minimum_samples:
            from .model_audit import billed_amount
            paid=[item for group in groups.values() for item in group];count=len(groups)
            return {'input_tokens':ceil(sum(r['prompt_tokens'] for _,r in paid)/count),'output_tokens':ceil(sum(r['completion_tokens'] for _,r in paid)/count),
                'amount':ceil(sum(billed_amount(json.loads(row['reservation']),r) for row,r in paid)/count),'calls_per_unit':ceil(len(paid)/count),
                'basis':'paid_history_finalized_slot_mean','samples':count,'paid_calls':len(paid),
                'sample_sha256':digest([{'job':r['job'],'call':r['id'],'receipt':receipt} for r,receipt in paid]),
                'model':selected.model_id,'price_version':digest(rates.model_dump())}
    if len(rows)>=settings.minimum_samples:
        ti=ceil(sum(r['prompt_tokens'] for _,r in rows)/len(rows));to=ceil(sum(r['completion_tokens'] for _,r in rows)/len(rows))
        from .model_audit import billed_amount
        amount=ceil(sum(billed_amount(json.loads(row['reservation']),r) for row,r in rows)/len(rows))
        count=2 if task=='generate' else 1
        return {'input_tokens':ti*count,'output_tokens':to*count,'amount':amount*count,'calls_per_unit':count,'basis':'paid_history_mean','samples':len(rows),
            'sample_sha256':digest([{'job':r['job'],'call':r['id'],'receipt':receipt} for r,receipt in rows]),'model':selected.model_id,'price_version':digest(rates.model_dump())}
    configured=settings.unit_estimates.get(task)
    if not configured and task in ('visual_review_plan','visual_inference','visual_cards'):
        configured=settings.unit_estimates.get('visual_author') or settings.unit_estimates.get('author')
    if not configured and task=='refine_style' and config.platform_options.get('reference_rule_delta')==1:
        configured=settings.unit_estimates.get('revise')
    if configured:
        ti=configured.input_tokens;to=configured.output_tokens;basis='configured_unit_estimate'
    elif task=='patch_style' and config.production_workflow_version==2 and settings.unit_estimates.get('synthesize'):
        # The store patch reads the compiled style without the source observations.
        # Use the configured compiler input estimate until enough paid patch calls exist.
        ti=settings.unit_estimates['synthesize'].input_tokens
        to=config.learning_optimization.stages['patch_style'].max_tokens
        basis='configured_synthesis_input_and_patch_output_cap'
    else:
        ti=config.model_budget.per_request_input_tokens
        to=config.learning_optimization.stages[task].max_tokens if task in config.learning_optimization.stages else 6144
        basis='conservative_request_ceiling'
    count=2 if task=='generate' else 1
    return {'input_tokens':ti*count,'output_tokens':to*count,'amount':price(ti,to,rates)*count,'calls_per_unit':count,'basis':basis,'samples':len(rows),
        'model':selected.model_id,'price_version':digest(rates.model_dump())}


def actual_usage(store,job,stage):
    from .learning_optimization import stage_usage,call_stage
    result=stage_usage(store,job,stage);spent=0;tokens=0;ti=0;to=0;completed=defaultdict(set)
    committed={r['key'] for r in store.db.execute("SELECT key FROM stages WHERE job=? AND status='succeeded'",(job,))}
    for row in store.db.execute('SELECT * FROM model_calls WHERE job=?',(job,)):
        meta=store.get(job,'model_call_details',row['id']) or {}
        if call_stage(store,row,meta)!=stage:continue
        if row['receipt']:
            receipt=json.loads(row['receipt']);ti+=receipt.get('prompt_tokens',0);to+=receipt.get('completion_tokens',0)
        elif row['status']=='written_off':ti+=meta['writeoff']['input_tokens'];to+=meta['writeoff']['output_tokens']
        else:
            from .model_budget import ModelLedger
            held=ModelLedger(store).effective_reserved(job,row['id'],json.loads(row['reservation']))
            ti+=held['input_tokens'];to+=held['output_tokens']
        if row['receipt'] or row['status']=='written_off':
            from .model_audit import billed_amount
            spent+=meta.get('cost',billed_amount(json.loads(row['reservation']),json.loads(row['receipt']),legacy=True) if row['receipt'] else meta['writeoff']['amount'])
            if row['receipt']:
                receipt=json.loads(row['receipt']);tokens+=receipt.get('prompt_tokens',0)+receipt.get('completion_tokens',0)
            else:tokens+=meta['writeoff']['input_tokens']+meta['writeoff']['output_tokens']
        if meta.get('task') and (meta.get('validation_result')=='passed' or row['stage'] in committed):
            key=meta.get('sub_stage',row['id'])
            # A repair spends more, but it does not complete another image slot.
            if meta['task'] in {'plan','evaluate','evaluate_style','render_image','generate'}:key=re.sub(r'-attempt-\d+-slot-','-slot-',key)
            completed[meta['task']].add(key)
    if store.job(job)['config'].get('image_set_version'):
        if stage=='render':
            for operation in store.records(job,'image_operations'):
                if operation['status']=='succeeded':completed['render_image'].add(re.sub(r'-attempt-\d+-slot-','-slot-',operation['stage']))
        if stage=='eval':
            for failure in store.records(job,'image_set_style_failures'):completed['evaluate_style'].add(re.sub(r'-attempt-\d+-slot-','-slot-',failure['stage']))
    return result|{'spent':spent,'actual_tokens':tokens,'input_tokens':ti,'output_tokens':to,'completed':{k:len(v) for k,v in completed.items()}}


def ensure_forecast(store,job,config,*,work=None):
    policy=config.learning_optimization
    if not policy or not policy.forecast:return None
    from .model_audit import require_reconciled
    require_reconciled(store,job)
    saved_work=store.get(job,'learning_forecast_work','current')
    work=work if work is not None else saved_work.get('planning_workload',saved_work['workload']) if saved_work else workload(store,job,config)
    ident=digest({'forecast_version':2,'budget_version_id':budget_version(store,job),'workload':work,'policy':policy.forecast.model_dump()})
    prior=store.get(job,'learning_forecasts',ident)
    if prior:
        if not prior['approved_to_start']:raise NeedsInput('stage_forecast_exceeded','Whole-stage forecast exceeds its frozen budget; inspect learning_forecasts')
        return prior
    stages={};violations=[]
    token_grant=store.get(job,'pilot_token_grant','current')
    for name in STAGES:
        usage=actual_usage(store,job,name);items=[];totals={'tokens':usage['tokens'],'requests':usage['requests'],'amount':usage['amount']}
        ti=usage['input_tokens'];to=usage['output_tokens']
        for task,units in work.get(name,{}).items():
            if not units:continue
            unit=calibrated_unit(store,config,task);remaining=max(0,units-usage['completed'].get(task,0))
            calls=ceil(remaining*policy.forecast.retry_factor)
            requests=calls*unit.get('calls_per_unit',1)
            items.append({'task':task,'planned_units':units,'remaining_units':remaining,'requests_with_retries':requests,'unit':unit})
            totals['tokens']+=calls*(unit['input_tokens']+unit['output_tokens']);totals['requests']+=requests;totals['amount']+=calls*unit['amount']
            ti+=calls*unit['input_tokens'];to+=calls*unit['output_tokens']
        cap=policy.budgets[name];exceeded=[k for k,limit in [('tokens',cap.tokens),('requests',cap.requests),('amount',nano(cap.amount))] if totals[k]>limit and (k!='tokens' or not token_grant)]
        if exceeded:violations.append({'stage':name,'exceeded':exceeded})
        stages[name]={'estimate':totals,'estimated_input_tokens':ti,'estimated_output_tokens':to,'used_at_forecast':usage,'items':items,'limits':cap.model_dump()}
    combined={k:sum(stages[s]['estimate'][k] for s in STAGES) for k in ('tokens','requests','amount')}
    amount_account=store.db.execute("SELECT ceiling FROM model_budget_accounts WHERE scope='run' AND id=? AND kind='amount'",(job,)).fetchone()
    run_limits={'tokens':config.total_token_limit,'requests':config.limits.model_requests,
        'amount':amount_account['ceiling'] if amount_account else nano(config.model_budget.run.amount)}
    exceeded=[k for k in combined if combined[k]>run_limits[k] and (k!='tokens' or not token_grant)]
    for kind in ('input_tokens','output_tokens'):
        account=store.db.execute("SELECT ceiling FROM model_budget_accounts WHERE scope='run' AND id=? AND kind=?",(job,kind)).fetchone()
        ceiling=account['ceiling'] if account else getattr(config.model_budget.run,kind)
        if not token_grant and sum(stages[s]['estimated_'+kind] for s in STAGES)>ceiling:exceeded.append(kind)
    if exceeded:violations.append({'stage':'run','exceeded':exceeded})
    value={'id':ident,'forecast_version':2,'budget_version_id':budget_version(store,job),'workload':work,'stages':stages,
        'approved_to_start':not violations,'violations':violations,'retry_factor':policy.forecast.retry_factor,
        'run_estimate':combined,'run_limits':run_limits}
    record(store,job,'learning_forecasts',ident,value);record(store,job,'learning_forecast_active','current',{'id':ident})
    if violations:raise NeedsInput('stage_forecast_exceeded','Whole-stage forecast exceeds budget before execution: '+', '.join(v['stage'] for v in violations))
    return value


def start_estimate(store,config):
    """Read-only whole-run estimate shown at the authorized start gate. Records nothing,
    reserves nothing and calls no model; the frozen forecast is still enforced at run time."""
    policy=config.learning_optimization
    if not policy or not policy.forecast or not config.model_budget:return None
    from decimal import Decimal
    work=workload(store,None,config);stages={};total={'tokens':0,'requests':0,'amount':0}
    for name in STAGES:
        summary={'tokens':0,'requests':0,'amount':0}
        for task,units in work.get(name,{}).items():
            if not units:continue
            unit=calibrated_unit(store,config,task);calls=ceil(units*policy.forecast.retry_factor)
            summary['tokens']+=calls*(unit['input_tokens']+unit['output_tokens'])
            summary['requests']+=calls*unit.get('calls_per_unit',1);summary['amount']+=calls*unit['amount']
        stages[name]=summary
        for key in total:total[key]+=summary[key]
    amount=lambda value:str((Decimal(value)/1_000_000_000).quantize(Decimal('0.0001')))
    limits={'tokens':config.total_token_limit,'requests':config.limits.model_requests,'amount':nano(config.model_budget.run.amount)}
    return {'currency':config.model_budget.currency,'retry_factor':policy.forecast.retry_factor,
        'stages':{k:v|{'amount':amount(v['amount'])} for k,v in stages.items() if v['requests']},
        'total':total|{'amount':amount(total['amount'])},'limits':limits|{'amount':amount(limits['amount'])},
        'within_limits':all(total[k]<=limits[k] for k in total),
        'note':'估算值，含重试系数；实际以供应商账单为准，运行中超出冻结预测会自动暂停。'}


def check_burn(store,job,config,stage):
    if not config.learning_optimization or not config.learning_optimization.forecast:return
    active=store.get(job,'learning_forecast_active','current')
    if not active:raise NeedsInput('learning_forecast_input','A whole-stage forecast is required before calls')
    forecast=store.get(job,'learning_forecasts',active['id']);estimate=forecast['stages'][stage]['estimate']['amount']
    actual=actual_usage(store,job,stage)['spent']
    if actual*2>estimate*3:
        record(store,job,'learning_forecast_alerts',active['id']+':'+stage,{'stage':stage,'actual':actual,'estimate':estimate,'threshold':1.5})
        raise NeedsInput('stage_cost_deviation',stage+' actual cost exceeds 150% of the frozen whole-stage forecast')


def forecast_report(store,job):
    active=store.get(job,'learning_forecast_active','current')
    if not active:return None
    value=store.get(job,'learning_forecasts',active['id'])
    return value|{'comparison':{s:{'estimated':value['stages'][s]['estimate'],
        'actual':actual_usage(store,job,s),
        'amount_error_ratio':(actual_usage(store,job,s)['spent']/value['stages'][s]['estimate']['amount']-1) if value['stages'][s]['estimate']['amount'] else None} for s in STAGES}}


def extend_revision_work(store,job,config,revision,*,refresh_count=0,added_products=()):
    policy=config.learning_optimization
    if not policy or not policy.forecast:return
    saved=store.get(job,'learning_forecast_revisions',str(revision))
    if saved:
        record(store,job,'learning_forecast_work','current',saved)
        return ensure_forecast(store,job,config)
    from copy import deepcopy
    previous=store.get(job,'learning_forecast_work','current')
    work=deepcopy(previous['workload'] if previous else workload(store,job,config))
    tasks=work.setdefault('revise',{})
    for task,count in [('patch_style',1),('author',len(policy.dimensions)),('observe',refresh_count+len(added_products)),('compare',len(added_products)),('revise',len(added_products))]:
        if count:tasks[task]=tasks.get(task,0)+count
    if config.production_workflow_version==2 and store.job(job)['request'].get('store_skill_renderer_version')==2:
        tasks['patch_style']+=1+config.store_skill_autofix_rounds
    if added_products and config.collection_design_version:
        manifest=config.platform_options.get('reference_manifest')
        if not manifest:raise NeedsInput('learning_forecast_input','Freeze added reference albums before predicting revision cost')
        products=json.loads(Path(manifest).read_text())['products'];by_id={p['id']:p for p in products}
        counts=[]
        for ident in added_products:
            if ident not in by_id:raise NeedsInput('learning_forecast_input','Added product is outside the frozen forecast manifest')
            source=Path(by_id[ident]['asset']).with_suffix('.source.json');data=json.loads(source.read_text())
            counts.append(ceil(len({r['sha256'] for r in data['gallery']})/policy.batch_size))
        albums=work.setdefault('collection_analysis',{})
        albums['observe_collection']=albums.get('observe_collection',0)+sum(counts)
        albums['organize_collection']=albums.get('organize_collection',0)+len(added_products)
    value={'revision':revision,'workload':work}
    record(store,job,'learning_forecast_revisions',str(revision),value)
    record(store,job,'learning_forecast_work','current',value)
    return ensure_forecast(store,job,config)
