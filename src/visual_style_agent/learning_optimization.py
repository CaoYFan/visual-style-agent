"""Versioned, opt-in production learning policy; legacy jobs keep frozen inputs."""
from copy import deepcopy
from math import ceil

from .domain import AgentError,NeedsInput,TASK_SCHEMAS,Style
from .storage import digest

# The 20% retry-rate breaker only judges a stage after enough calls; one early
# retry (1/2=50%) must not pause a 295-image collection stage.
RETRY_RATE_MIN_REQUESTS=10
RETRY_RATE_LIMIT=0.2


def category(task,key=''):
    if task in {'visual_load','visual_answer','visual_grade','visual_boundary'}:return 'eval'
    if task in {'category_infer','visual_measure','observe_collection','observe_palette','organize_collection'}:return 'collection_analysis'
    if task in {'evaluate','evaluate_style','evaluate_set'}:return 'eval'
    if task=='generate':return 'render'
    if task=='refine_style' and key.startswith('round-') and '-revise-delta' in key:return 'distill'
    if key.startswith('skill-author-') and key.split('-')[2].isdigit() and int(key.split('-')[2])>1:return 'revise'
    if task=='patch_style' and key.startswith('visual-standard-'):return 'distill'
    if task=='patch_style' and key.startswith('store-'):
        import re
        if re.match(r'store-(?:consolidate|autofix-[12])-1-',key):return 'distill'
    if task in {'refine_style','patch_style'} or key.startswith(('learning-revise','learning-delta','learning-reobserve','learning-add-')):return 'revise'
    return 'distill'


def settings(config,task):
    policy=config.learning_optimization
    if not policy:return None
    if task in ('visual_review_plan','visual_inference','visual_cards') and task not in policy.stages:
        for prior in ('visual_author','author','synthesize'):
            if prior in policy.stages:return policy.stages[prior]
    if task not in policy.stages:raise AgentError('Missing production stage settings: '+task)
    return policy.stages[task]


def response_schema(task, *, store_rules=False, optimized=True):
    schema=deepcopy(TASK_SCHEMAS[task].model_json_schema())
    if not store_rules:
        # Keep paid checkpoints and original wire contracts byte-compatible.
        definition=schema.get('$defs',{}).get('Rule',{})
        fields=('topic','slot_role','condition','conditions','params')
        for field in fields:
            definition.get('properties',{}).pop(field,None)
        patch=schema.get('$defs',{}).get('RulePatch',{}).get('properties',{}).get('field',{})
        for choice in patch.get('anyOf',[]):
            if 'enum' in choice:choice['enum']=[v for v in choice['enum'] if v not in fields]
    if not optimized:return schema
    rule=schema.get('$defs',{}).get('Rule') or schema.get('$defs',{}).get('ObservedRule')
    if rule:
        for field,values in [('type',['visual_style','process_constraint']),('scope',['general','product_specific'])]:
            rule['properties'][field]={'type':'string','enum':values}
            if field not in rule['required']:rule['required'].append(field)
    return schema


def assert_training_isolation(config,payload):
    policy=config.learning_optimization
    if not policy:return
    forbidden_ids=set(policy.eval_product_ids);forbidden_hashes=set(policy.eval_source_hashes)
    def visit(value):
        if isinstance(value,dict):
            if any(value.get(k) in forbidden_ids for k in ('id','product_id')) or any(value.get(k) in forbidden_hashes for k in ('sha256','source_sha256')):
                raise AgentError('Evaluation holdout cannot be read by learning')
            for child in value.values():visit(child)
        elif isinstance(value,list):
            for child in value:visit(child)
    visit(payload)


def stage_usage(store,job,name):
    used={'tokens':0,'requests':0,'amount':0,'retry_calls':0}
    for row in store.db.execute('SELECT * FROM model_calls WHERE job=?',(job,)):
        meta=store.get(job,'model_call_details',row['id']) or {}
        if call_stage(store,row,meta)!=name:continue
        used['requests']+=1;used['retry_calls']+=int(meta.get('attempt',1)>1)
        if row['receipt']:
            import json
            from .model_audit import billed_amount
            receipt=json.loads(row['receipt']);used['tokens']+=receipt.get('prompt_tokens',0)+receipt.get('completion_tokens',0)
            used['amount']+=meta.get('cost',billed_amount(json.loads(row['reservation']),receipt,legacy=True))
        elif row['status']=='written_off':
            values=meta['writeoff'];used['tokens']+=values['input_tokens']+values['output_tokens'];used['amount']+=values['amount']
        else:
            import json
            held=json.loads(row['reservation'])['reserved'];used['tokens']+=held['input_tokens']+held['output_tokens'];used['amount']+=held['amount']
    return used


def call_stage(store,row,meta):
    if meta.get('budget_stage'):return meta['budget_stage']
    import json
    if json.loads(row['reservation']).get('kind')=='image_calls':return 'render'
    stage=store.db.execute('SELECT task FROM stages WHERE job=? AND key=?',(row['job'],row['stage'])).fetchone()
    return category(meta.get('task') or (stage['task'] if stage else ''),row['stage'])


def check_stage_budget(store,job,config,task,key,input_tokens,output_tokens,*,attempt=1,model=None,visual_retry_parent=None):
    from .model_budget import nano,price
    policy=config.learning_optimization
    if not policy:return
    from .learning_forecast import ensure_forecast,check_burn
    forecast=ensure_forecast(store,job,config)
    name=category(task,key);cap=policy.budgets[name];usage=stage_usage(store,job,name)
    if forecast:
        check_burn(store,job,config,name)
        items=forecast['stages'][name]['items']
        if not any(item['task']==task for item in items):raise NeedsInput('learning_forecast_input','Task is not included in the frozen whole-stage forecast: '+task)
    profile=config.vision_model if task in {'observe','observe_collection','observe_palette','analyze_target','plan','evaluate','evaluate_style','evaluate_set'} else config.text_model
    model=model or (profile.model_id if profile else config.model_id)
    amount=price(input_tokens,output_tokens,config.model_budget.prices[model]) if config.model_budget else 0
    estimate={'stage':name,'input_tokens':input_tokens,'output_tokens':output_tokens,'amount':amount,'requests':1,
        'basis':'bounded_request_context_plus_stage_max_tokens','policy_sha256':digest(policy.model_dump()),
        'limits':cap.model_dump()}
    store.put(job,'learning_stage_estimates',digest({'key':key,'attempt':attempt}),estimate)
    if (not config.skill_main_only and not store.get(job,'pilot_token_grant','current') and usage['tokens']+input_tokens+output_tokens>cap.tokens
            or usage['requests']+1>cap.requests or usage['amount']+amount>nano(cap.amount)):
        raise NeedsInput('stage_budget_exceeded',name+' estimate exceeds its independent budget; an explicit stage grant is required')
    review=store.get(job,'stage_retry_rate_reviews',name)
    if review and attempt==2:grant_known_missing_checks(store,job,task,key)
    covered=0;scoped=False
    if review:
        details=store.records(job,'model_call_details')
        for grant in store.records(job,'stage_retry_correction_grants'):
            if grant['stage']!=name:continue
            used=[r for r in details if r.get('sub_stage')==grant['sub_stage'] and r.get('attempt')==grant['attempt'] and r.get('parent_call_id')==grant['parent_call_id']]
            if len(used)>1:raise AgentError('A scoped correction grant was consumed more than once')
            covered+=len(used)
            frozen=store.db.execute('SELECT input_hash FROM stages WHERE job=? AND key=?',(job,key)).fetchone()
            if not used and key==grant['sub_stage'] and attempt==grant['attempt'] and frozen and frozen['input_hash']==grant['input_hash']:scoped=True
    if review and config.production_workflow_version!=2 and usage['retry_calls']+int(attempt>1)>review['retry_calls']+covered+int(scoped):
        raise NeedsInput('stage_retry_rate',name+' received another protocol correction after the reviewed retry-rate stop')
    if config.production_workflow_version!=2 and usage['requests']>=RETRY_RATE_MIN_REQUESTS and usage['retry_calls']/usage['requests']>RETRY_RATE_LIMIT and not review:
        raise NeedsInput('stage_retry_rate',name+' retry rate exceeds 20%')
    stage_settings=settings(config,task)
    retries=[r for r in store.records(job,'model_call_details') if r.get('sub_stage')==key and r.get('attempt',1)>1]
    maximum=stage_settings.max_retries+1
    if task=='visual_measure' and visual_retry_parent:
        headroom=store.get(job,'visual_output_retry','current',{})
        latest=store.db.execute('SELECT id,status FROM model_calls WHERE job=? AND stage=? ORDER BY rowid DESC LIMIT 1',(job,key)).fetchone()
        lost=store.get(job,'visual_missing_response_retry',visual_retry_parent,{})
        reconciled=(latest and latest['status']=='written_off' and lost.get('stage')==key and lost.get('attempt')==attempt
                    and store.get(job,'model_manual_reconciliations',visual_retry_parent,{}).get('basis')=='reserved')
        if (headroom.get('model')!=model or output_tokens!=headroom.get('output_tokens') or not latest
                or latest['id']!=visual_retry_parent or (latest['status']!='settled' and not reconciled)):
            raise AgentError('截断重试与已结算的原图调用不一致')
        maximum=min(headroom['max_calls'],config.limits.stage_requests)
    if task=='visual_measure' and not visual_retry_parent and attempt==maximum+1:
        grant=store.get(job,'visual_measure_recovery','current',{})
        feedback=store.get(job,'model_validation_feedback',key,{})
        if grant.get('stage')==key and feedback.get('source_call')==grant['call_id'] and feedback['status']=='pending':
            latest=store.db.execute('SELECT id,status FROM model_calls WHERE job=? AND stage=? ORDER BY rowid DESC LIMIT 1',(job,key)).fetchone()
            if latest and latest['id']==grant['call_id'] and latest['status']=='settled' and feedback['input_hash']==grant['input_hash']:
                maximum=attempt
    if task=='refine_style' and attempt==maximum+1:
        grant=store.get(job,'pilot_rule_evidence_retry','current')
        if grant and grant['key']==key and grant['attempt']==attempt:
            latest=store.db.execute('SELECT id,status FROM model_calls WHERE job=? AND stage=? ORDER BY rowid DESC LIMIT 1',(job,key)).fetchone()
            frozen=store.db.execute('SELECT input_hash FROM stages WHERE job=? AND key=?',(job,key)).fetchone()
            if latest and latest['id']==grant['parent_call_id'] and latest['status']=='settled' and frozen and frozen['input_hash']==grant['input_hash']:
                maximum=attempt
    if attempt>maximum or sum(r.get('cost',0) for r in retries)>=nano(stage_settings.max_retry_cost) and retries:
        raise NeedsInput('stage_retry_exhausted','Stage retry count or retry cost exhausted')


def check_image_budget(store,job,config,key):
    """Image tools have their own stage hold, including direct Python execution."""
    from .learning_forecast import ensure_forecast,check_burn
    from .model_budget import nano
    forecast=ensure_forecast(store,job,config);check_burn(store,job,config,'render')
    if forecast and not any(r['task']=='render_image' for r in forecast['stages']['render']['items']):
        raise NeedsInput('learning_forecast_input','Image operation is missing from the whole-stage forecast')
    usage=stage_usage(store,job,'render');cap=config.learning_optimization.budgets['render'];amount=nano(config.image_budget.amount_per_operation)
    store.put(job,'learning_image_estimates',key,{'stage':'render','requests':1,'amount':amount,'basis':'explicit_image_operation_reservation','limits':cap.model_dump()})
    if usage['requests']+1>cap.requests or usage['amount']+amount>nano(cap.amount):
        raise NeedsInput('stage_budget_exceeded','render image reservation exceeds its independent budget')


def run(runtime,key,task,payload):
    """Split only new compiler work; individual chunks use normal paid checkpoints."""
    if task not in {'synthesize','author'} or payload.get('optimization_chunk'):
        return runtime._run(key,task,payload)
    from .learning_compilation import compilation_context
    context=compilation_context(runtime.store,runtime.job,task,payload)
    pieces=[]
    for dimension in runtime.config.learning_optimization.dimensions:
        chunk=deepcopy(context);chunk['optimization_chunk']=dimension
        chunk['style']['rules']=[r for r in chunk['style']['rules'] if r['dimension']==dimension]
        chunk['compilation_contract']['instruction']+=' 本次仅生成'+dimension+'维度，视觉规则至少2条；配方仅2-3条。规则ID用'+dimension+'前缀防止跨块冲突，不输出其他维度。'
        chunk['compilation_contract']['dimension']=dimension
        if task=='synthesize' and payload.get('store_rule_contract'):
            chunk['compilation_contract']['instruction']+=' '+payload['store_rule_contract']['instruction']
        chunk_key=key+'-chunk-'+dimension
        try:piece=runtime.run(chunk_key,task,chunk)
        except NeedsInput as error:
            if 'stage_output_truncated' not in str(error):raise
            parts=[]
            for index in (1,2):
                smaller=deepcopy(chunk);smaller['optimization_part']=index
                smaller['compilation_contract']['instruction']+=f' 输出曾截断，现在只返回第{index}部分的一条规则或一个配方；ID后缀使用part{index}。'
                parts.append(runtime.run(chunk_key+f'-part-{index}',task,smaller))
            piece=parts[0]
            if task=='synthesize':piece=piece|{'rules':parts[0]['rules']+parts[1]['rules']}
            else:piece=piece|{'recipes':parts[0]['recipes']+parts[1]['recipes']}
        pieces.append(piece)
    if task=='synthesize':
        rules=[];ids=set();instructions=set()
        for dimension,piece in zip(runtime.config.learning_optimization.dimensions,pieces):
            for rule in piece['rules']:
                if rule['dimension']!=dimension:raise AgentError('Compiler chunk returned another dimension')
                if rule['id'] in ids or (not payload.get('store_rule_contract') and rule['instruction'].strip() in instructions):raise AgentError('Compiler chunks contain duplicate rule IDs or instructions')
                ids.add(rule['id']);instructions.add(rule['instruction'].strip());rules.append(rule)
        result=deepcopy(payload['style']);result['rules']=rules
        result['missing_dimensions']=sorted({'product','lighting','layout','detail','outfit'}-{r['dimension'] for r in rules})
        result['missing_layers']=sorted({'brand_visual','category','task_recipe'}-{r['layer'] for r in rules})
        return Style.model_validate(result).model_dump()
    recipes=[];ids=set()
    for piece in pieces:
        for recipe in piece['recipes']:
            if recipe['id'] in ids:raise AgentError('Duplicate recipe ID across compiler chunks')
            ids.add(recipe['id']);recipes.append(recipe)
    return {'name':pieces[0]['name'],'instructions':'\n\n'.join(dict.fromkeys(p['instructions'] for p in pieces)),
        'recipes':recipes,'is_mock':pieces[0]['is_mock']}


def local_repair(task,result,payload):
    """L1 repairs never invent facts; L2 retains the valid part for a narrow retry."""
    value=deepcopy(result);repairs=[];failed=[]
    if task=='evaluate' and isinstance(value,dict) and isinstance(value.get('issues'),list):
        import json
        for index,issue in enumerate(value['issues']):
            if isinstance(issue,dict):
                value['issues'][index]=json.dumps(issue,ensure_ascii=False,sort_keys=True,separators=(',',':'))
                repairs.append({'field':'issues:'+str(index),'action':'serialize_issue_object_losslessly'})
    if task not in {'observe_collection','observe_palette'} or not isinstance(value,dict) or not isinstance(value.get('frames'),list):
        return value,repairs,failed
    expected={f['asset_id'] for f in payload['frames']};seen=set();rows=[]
    frame_schema=TASK_SCHEMAS[task].model_fields['frames'].annotation.__args__[0]
    for row in value['frames']:
        if not isinstance(row,dict):continue
        ident=row.get('asset_id')
        if ident not in expected or ident in seen:repairs.append({'asset_id':ident,'action':'drop_unknown_or_duplicate'});continue
        if (task=='observe_collection' and row.get('product_scope') in ('other_product','non_product')
                and (row.get('colors') or row.get('is_color_card')) and isinstance(row.get('uncertain'),list)):
            row['uncertain'].append('模型将画面判为非目标商品，该画面的配色不计入目标商品色卡。')
            row.update(colors=[],is_color_card=False,arrangement='',multiple_variants=None)
            repairs.append({'asset_id':ident,'action':'discard_non_target_color_claim'})
        presentation=row.get('presentation')
        if isinstance(presentation,dict) and isinstance(presentation.get('labels'),list):
            for index,label in enumerate(presentation['labels']):
                # These describe a frame or typographic hierarchy, never a label's function.
                if isinstance(label,dict) and label.get('kind') in ('infographic','fine_print'):
                    repairs.append({'asset_id':ident,'label':index,'action':'use_other_label_kind','original':label['kind']})
                    label['kind']='other'
        if 'arrangement' not in row and len(row.get('colors',[]))<=1:row['arrangement']='';repairs.append({'asset_id':ident,'action':'default_arrangement'})
        if row.get('role') in {'closeup','close-up','close_up'}:row['role']='detail';repairs.append({'asset_id':ident,'action':'normalize_role'})
        try:frame_schema.model_validate(row)
        except ValueError:failed.append(ident);continue
        candidates=payload.get('color_candidates')
        if candidates is not None and set(row.get('colors',[]))-set(candidates):failed.append(ident);continue
        seen.add(ident);rows.append(row)
    value['frames']=rows
    failed=list(dict.fromkeys(failed+sorted(expected-seen)))
    return value,repairs,failed


def narrow_payload(payload,failed):
    if payload.get('repair_asset_ids'):
        raise NeedsInput('model_output_invalid','局部修复仍未通过结构校验：'+', '.join(failed))
    value=deepcopy(payload);ids=set(failed)
    value['frames']=[f for f in value['frames'] if f['asset_id'] in ids]
    for field in ('source_previews','source_crops'):
        if field in value:value[field]=[f for f in value[field] if f['asset_id'] in ids]
    if 'carousel_layout_assets' in value:
        value['carousel_layout_assets']=[ident for ident in value['carousel_layout_assets'] if ident in ids]
    value['repair_asset_ids']=failed
    return value


def observation_cache_key(config,task,payload,profile):
    if task!='observe_collection' or not payload.get('source_previews') or len(payload['frames'])!=1:return None
    frame=payload['frames'][0]
    # Product metadata and the identity reference are necessary inputs: equal
    # bytes in an unrelated product cannot reuse a target-identity judgement.
    return digest({'source':frame['source_sha256'],'schema':response_schema(task),'model':profile.model_id,
        'provider':profile.provider_module,'options':profile.provider_options,'prompt_version':__import__('hashlib').sha256((__import__('pathlib').Path(__file__).resolve().parents[2]/'services/pi-runner/stage-contract.mjs').read_bytes()).hexdigest(),
        'product_identity':payload.get('product_identity'),'reference':payload.get('product_reference',{}).get('source_sha256'),
        'color_candidates':payload.get('color_candidates'),'execution':config.execution,'preview_hashes':[a['sha256'] for a in payload.get('source_previews',[])]})


def authorize_missing_checks(store,job,*,reason,operator):
    from .model_audit import require_reconciled,record
    info=store.job(job)
    if info['status']!='waiting_input' or info['reason']!='stage_retry_rate' or not info['config'].get('image_set_version') or not store.get(job,'stage_retry_rate_reviews','eval'):
        raise AgentError('Missing-check policy requires this paused, reviewed image-set incident')
    if not reason.strip() or not operator.strip():raise AgentError('Missing-check policy needs explicit authorization and operator')
    require_reconciled(store,job)
    value={'version':1,'stage':'eval','task':'evaluate','allowed_missing_aspects':['markings','text'],'maximum_attempt':2,
        'require_valid_partial_checks':True,'total_token_limit':info['config']['total_token_limit'],'reason':reason,'operator':operator}
    prior=store.get(job,'stage_missing_check_policies','eval')
    if prior and prior!=value:raise AgentError('The missing-check authorization is already frozen')
    record(store,job,'stage_missing_check_policies','eval',value)
    return value


def grant_known_missing_checks(store,job,task,key):
    """An explicit policy can cover only omitted marking/text checks, once."""
    policy=store.get(job,'stage_missing_check_policies','eval')
    if not policy or task!='evaluate':return None
    calls=store.db.execute('SELECT * FROM model_calls WHERE job=? AND stage=? ORDER BY rowid',(job,key)).fetchall()
    pending=store.get(job,'model_validation_feedback',key)
    frozen=store.db.execute('SELECT input_hash FROM stages WHERE job=? AND key=?',(job,key)).fetchone()
    if len(calls)!=1 or calls[0]['status']!='settled' or not calls[0]['receipt'] or not pending or pending['status']!='pending' or not frozen or pending['input_hash']!=frozen['input_hash']:return None
    meta=store.get(job,'model_call_details',calls[0]['id']) or {}
    if meta.get('task')!='evaluate' or meta.get('budget_stage')!='eval' or meta.get('validation_result')!='failed':return None
    request=store.get(job,'model_request_inputs',calls[0]['id']) or {};payload=request.get('payload',{});contract=payload.get('quality_contract');previous=pending.get('feedback',{}).get('previous_result')
    if not contract or contract['output_count']!=1 or not isinstance(previous,dict) or not isinstance(previous.get('checks'),list):return None
    info=store.job(job);target=info['request'].get('target_hash')
    if not target or policy['total_token_limit']!=info['config']['total_token_limit'] or any(v['source_sha256']!=target for v in contract['views'] if v['role']=='target'):return None
    if request.get('input_hash')!=frozen['input_hash'] or previous.get('is_mock')!=(info['config']['execution']=='mock'):return None
    expected={(0,aspect) for aspect in contract['aspects']};received={(r.get('output_index'),r.get('aspect')) for r in previous['checks'] if isinstance(r,dict)};missing=expected-received
    if not missing or not {aspect for _,aspect in missing}<=set(policy['allowed_missing_aspects']) or len(received)!=len(previous['checks']) or not received<=expected:return None
    from .validation import validate_evaluation
    try:
        validate_evaluation(previous,payload['plan'],contract|{'aspects':[a for a in contract['aspects'] if (0,a) in received]},force_evidence=True,allow_planned_crops=True,brief=payload.get('brief',''))
    except (AgentError,ValueError,KeyError):return None
    ident=digest({'stage':key,'parent':calls[0]['id'],'input_hash':frozen['input_hash']})
    existing=store.get(job,'stage_retry_correction_grants',ident)
    if existing:return existing
    from .model_audit import record
    record(store,job,'model_validation_feedback_history',digest(pending),pending)
    pending=deepcopy(pending);pending['feedback']['error']+=' Missing required check pairs: '+__import__('json').dumps(sorted(missing))+'. Return all required checks using the actual pixels. An absent or unreadable mark/text still needs an explicit evidence-based check; do not omit it or invent content.'
    store.put(job,'model_validation_feedback',key,pending)
    value={'stage':'eval','sub_stage':key,'parent_call_id':calls[0]['id'],'input_hash':frozen['input_hash'],'attempt':2,
        'additional_retries_allowed':1,'reason':policy['reason'],'operator':policy['operator'],'policy_sha256':digest(policy),
        'missing_checks':[list(pair) for pair in sorted(missing)],'total_token_limit':policy['total_token_limit']}
    record(store,job,'stage_retry_correction_grants',ident,value)
    return value


def review_retry_rate(store,job,name,*,reason,operator,correction_stage=None):
    """Review a stopped incident or one exact correction; never reset history."""
    from .model_audit import require_reconciled,record
    if name not in {'collection_analysis','distill','revise','eval','render'} or not reason.strip() or not operator.strip():raise AgentError('Retry-rate review requires a stage, reason and operator')
    info=store.job(job)
    if info['status']!='waiting_input' or info['reason']!='stage_retry_rate':raise AgentError('Retry-rate review requires the paused incident')
    require_reconciled(store,job);usage=stage_usage(store,job,name)
    if correction_stage:
        if not store.get(job,'stage_retry_rate_reviews',name):raise AgentError('A scoped correction requires the original reviewed incident')
        calls=store.db.execute('SELECT * FROM model_calls WHERE job=? AND stage=? ORDER BY rowid',(job,correction_stage)).fetchall()
        pending=store.get(job,'model_validation_feedback',correction_stage)
        frozen=store.db.execute('SELECT input_hash FROM stages WHERE job=? AND key=?',(job,correction_stage)).fetchone()
        if len(calls)!=1 or calls[0]['status']!='settled' or not calls[0]['receipt'] or not pending or pending['status']!='pending' or not frozen or pending['input_hash']!=frozen['input_hash']:
            raise AgentError('A scoped correction requires one settled invalid answer and its unchanged input')
        meta=store.get(job,'model_call_details',calls[0]['id'])
        if not meta or meta.get('budget_stage')!=name or meta.get('validation_result')!='failed':raise AgentError('Correction is not bound to this stage failure')
        request=store.get(job,'model_request_inputs',calls[0]['id']) or {}
        contract=request.get('payload',{}).get('quality_contract')
        if contract and pending.get('feedback',{}).get('previous_result'):
            expected={(i,aspect) for i in range(contract['output_count']) for aspect in contract['aspects']}
            received={(c.get('output_index'),c.get('aspect')) for c in pending['feedback']['previous_result'].get('checks',[])}
            missing=sorted(expected-received)
            if missing and 'Missing required check pairs:' not in pending['feedback']['error']:
                record(store,job,'model_validation_feedback_history',digest(pending),pending)
                pending=deepcopy(pending)
                pending['feedback']['error']+=' Missing required check pairs: '+__import__('json').dumps(missing)+'. Return the complete JSON with all required checks; independently inspect the actual pixels for the missing aspects. Do not invent their observations.'
                store.put(job,'model_validation_feedback',correction_stage,pending)
        value={'stage':name,'sub_stage':correction_stage,'parent_call_id':calls[0]['id'],'input_hash':frozen['input_hash'],'attempt':2,
            'additional_retries_allowed':1,'reason':reason,'operator':operator,'total_token_limit':info['config']['total_token_limit']}
        key=digest({'stage':correction_stage,'parent':calls[0]['id'],'input_hash':frozen['input_hash']})
        prior=store.get(job,'stage_retry_correction_grants',key)
        if prior and prior!=value:raise AgentError('The scoped correction grant changed')
        record(store,job,'stage_retry_correction_grants',key,value)
        return value
    if usage['requests']<RETRY_RATE_MIN_REQUESTS or usage['retry_calls']/usage['requests']<=RETRY_RATE_LIMIT:raise AgentError('This stage has no retry-rate incident to review')
    calls=[r for r in store.records(job,'model_call_details') if r.get('budget_stage')==name]
    value={'stage':name,'requests':usage['requests'],'retry_calls':usage['retry_calls'],'call_ids':sorted(r['call_id'] for r in calls),
        'reason':reason,'operator':operator,'additional_retries_allowed':0,'total_token_limit':info['config']['total_token_limit']}
    prior=store.get(job,'stage_retry_rate_reviews',name)
    if prior and prior!=value:raise AgentError('A retry-rate incident is already reviewed; a further correction remains blocked')
    record(store,job,'stage_retry_rate_reviews',name,value)
    return value


def increase_stage_budget(store,job,name,limits,*,reason,operator,remaining_work):
    from .domain import LearningStageBudget,AgentConfig
    from .model_audit import budget_version,record
    if not all(isinstance(v,str) and v.strip() for v in (reason,operator,remaining_work)):raise AgentError('Stage grant requires reason, operator and remaining work estimate')
    with store.transaction():
        info=store.job(job)
        if info['status']=='running':raise AgentError('Stop the executor before a stage grant')
        config=deepcopy(info['config']);policy=config.get('learning_optimization')
        if not policy or name not in policy['budgets']:raise AgentError('Unknown learning budget stage')
        old=policy['budgets'][name];new=LearningStageBudget.model_validate(limits).model_dump()
        from .model_budget import nano
        if new['tokens']<old['tokens'] or new['requests']<old['requests'] or nano(new['amount'])<nano(old['amount']) or new==old:raise AgentError('Stage grant must increase ceilings without reducing another limit')
        before=budget_version(store,job);policy['budgets'][name]=new;AgentConfig.model_validate(config)
        store.db.execute('UPDATE jobs SET config=? WHERE id=?',(__import__('json').dumps(config),job))
        # Managed runs must retain the same frozen production policy on restore.
        store.db.execute('UPDATE runs SET config=? WHERE id=?',(__import__('json').dumps(config),job))
        after=budget_version(store,job)
        result={'stage':name,'before_version_id':before,'budget_version_id':after,'before':old,'after':new,
            'reason':reason,'operator':operator,'remaining_work':remaining_work,'used':stage_usage(store,job,name)}
        record(store,job,'learning_stage_grants',after,result)
    return result


def authorize_relook(store,job,config,key,payload):
    """Explicit pixel reinspection is bounded per parent stage and input scope."""
    reason=payload.get('re_look_reason');ids=payload.get('re_look_asset_ids')
    scope=payload.get('re_look_scope_asset_ids');stage=payload.get('re_look_stage')
    if not isinstance(reason,str) or not reason.strip() or not isinstance(ids,list) or not ids or not isinstance(scope,list) or not scope or not isinstance(stage,str) or not stage:
        raise AgentError('Re-look needs reason, exact asset IDs, parent stage and its frozen asset scope')
    actual={r['asset_id'] for r in payload.get('source_previews',[])}
    if actual!=set(ids) or not set(ids)<=set(scope):raise AgentError('Re-look image scope differs')
    parents=[r['call_id'] for r in store.records(job,'model_call_details') if r.get('sub_stage')==stage]
    parent_scopes=[]
    for call in parents:
        request=store.get(job,'model_request_inputs',call)
        if request:
            frames=request['payload'].get('frames',request['payload'].get('design',{}).get('frames',[]))
            parent_scopes.append({f['asset_id'] for f in frames})
    if set(scope) not in parent_scopes:raise AgentError('Re-look scope must match a recorded parent request')
    prior=store.get(job,'learning_relooks',key)
    value={'stage':stage,'scope':sorted(set(scope)),'asset_ids':sorted(actual),'reason':reason}
    if prior:
        if prior!=value:raise AgentError('Re-look identity changed')
        return
    records=[r for r in store.records(job,'learning_relooks') if r['stage']==stage]
    if any(r['scope']!=value['scope'] for r in records):raise AgentError('Re-look parent stage scope changed')
    if sum(len(r['asset_ids']) for r in records)+len(actual)>ceil(len(set(scope))*config.learning_optimization.re_look_ratio):
        store.event(job,key,'relook_quota_exceeded',{'stage':stage,'asset_ids':ids})
        raise NeedsInput('relook_quota','Re-look quota exhausted; continue using durable text observations')
    store.put(job,'learning_relooks',key,value)
