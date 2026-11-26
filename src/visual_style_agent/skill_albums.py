"""Project an approved Skill's archived carousel into a frozen main-image plan."""
from .domain import AgentError, ImageSetPlan, NeedsInput
from .intake import normalized
from .storage import digest, file_hash


ROLES = {'hero':'商品主视觉', 'worn':'上身版型', 'flatlay':'商品平铺', 'detail':'局部特点',
         'information':'商品信息', 'promotion':'商品展示', 'brand_story':'品牌展示'}


def album_skill(loaded):
    """Use measured frames whose own reference product supports transferable rules."""
    from .image_sets import transferable_recipes
    presentation = loaded.get('presentation') or {'version':2,'templates':[]}
    frames = list(presentation['templates'])
    captured = {(frame['product_id'],frame['source_sha256']) for frame in frames}
    for product in (loaded.get('collections') or {}).get('products', []):
        assets = {row['asset_id']:row for row in product['assets']}
        for row in product['design']['frames']:
            measured = row.get('presentation')
            asset = assets[row['asset_id']]
            key = (product['product_id'],asset['sha256'])
            if measured and key not in captured:
                frames.append(measured|{'product_id':product['product_id'],'source_sha256':asset['sha256'],
                                        'source_size':asset['size'],'album_resource':asset['resource'],
                                        'preview_sha256':asset['preview_sha256']})
                captured.add(key)
    existing = {recipe.get('source_asset_id') for recipe in transferable_recipes(loaded)}
    recipes = list(loaded['recipes'])
    for frame in frames:
        asset_id = frame['asset_id']
        role = (frame.get('classification') or {}).get('image_role')
        if asset_id in existing or not frame['garments'] or role not in {'hero','worn','flatlay','detail'}:
            continue
        rules = [r['id'] for r in loaded['style']['rules'] if r.get('scope')=='general'
                 and frame['product_id'] in r.get('evidence',[]) and r['dimension'] in {'layout','lighting'}]
        if rules:
            recipes.append({'id':'album-layout-'+digest(asset_id)[:16],'source_asset_id':asset_id,'rule_ids':rules,
                            'name':ROLES[role],'image_role':role,'fixed_relationships':{},
                            'prompt':'沿用该相册图位实测构图及光线，按目标品类适配。'})
    return loaded|{'recipes':recipes,'presentation':presentation|{'templates':frames}}


def albums(loaded):
    from .image_sets import GALLERY_ROLES, product_sequence, transferable_recipes
    refs = {row['id']:row for row in loaded['reference_index']}
    compiled = album_skill(loaded)
    templates = compiled['presentation']['templates']
    recipes = {row['source_asset_id']:row for row in reversed(transferable_recipes(compiled)) if row.get('source_asset_id')}
    result = []
    for product in (loaded.get('collections') or {}).get('products', []):
        ident = product['product_id']
        assets = {row['asset_id']:row for row in product['assets']}
        frames = {row['source_sha256']:row for row in templates if row['product_id']==ident}
        sequence, _ = product_sequence(product)
        slots = []
        for row in sequence:
            if row['source_role'] not in GALLERY_ROLES:
                continue
            asset = assets[row['asset_id']]
            frame = frames.get(asset['sha256'], {})
            recipe = recipes.get(frame.get('asset_id'))
            reason = ''
            classification = frame.get('classification') or {}
            if not frame or not recipe:
                reason = '该图位缺少同一来源图的已审核版式或可迁移配方。'
            elif row['role'] in {'information','promotion','care','brand_story','navigation','platform_notice'}:
                reason = '该图位需要对应的目标商品资料或独立信息版式。'
            elif any(model['facing']!='front' for model in frame['models']):
                reason = '当前商品只有正面原图，此图位需要其他视角或上身素材。'
            role = classification.get('image_role') or row['role']
            candidate = {'occurrence_id':row['occurrence_id'], 'product_id':ident, 'role':role,
                         'title':ROLES.get(row['role'],'相册图位'), 'source_order':row['order'],
                         'source':{'sha256':asset['preview_sha256'],'resource':asset['resource']},
                         'template_asset_id':frame.get('asset_id',''), 'recipe_id':recipe['id'] if recipe else '',
                         'blocked_reason':reason,
                         'elements':[{k:label[k] for k in ('kind','box','shape','hierarchy')} for label in frame.get('labels',[])]}
            slots.append(candidate)
        if slots:
            entry = {'id':ident, 'category':refs[ident]['category'], 'source_url':refs[ident].get('source_url'),
                     'design_sha256':product['design_sha256'], 'slots':slots}
            result.append(entry|{'sha256':digest(entry)})
    return result


def choose_album(candidates, category, ident=None):
    if ident is not None:
        selected = next((row for row in candidates if row['id']==ident), None)
        if not selected:
            raise AgentError('参考相册已变更，请刷新后重选。')
        return selected
    if not candidates:
        raise AgentError('此 Skill 没有可核实的主图相册。')
    category = normalized(category)
    return max(candidates, key=lambda row:(
        any(not slot['blocked_reason'] for slot in row['slots']),
        normalized(row['category'])==category,
        sum(not slot['blocked_reason'] for slot in row['slots'])))


def album_plan(store, job, loaded, model, target, analysis, brief, target_size, canvas, request, root):
    from .image_sets import PLAN_CHUNK_SIZE, transferable_recipes, validate_main_plan
    from .skill_layers import fill_layers, preflight_layers

    album = choose_album(albums(loaded), request['product_category'], request['album_id'])
    if album['sha256']!=request['album_sha256']:
        raise AgentError('出图相册与冻结版本不符。')
    if request['target_sha256']!=target['sha256']:
        raise AgentError('目标商品与冻结的相册计划不符。')
    key = 'skill-main-album-v1'
    plan_input = digest({'version':1,'album':album,'target':target['sha256'],'analysis':analysis,
                         'request':request,'canvas':canvas,'brief':brief})
    prior = store.get(job,'image_set_plans',key)
    if prior and prior['input_hash']!=plan_input:
        raise AgentError('冻结的主图计划输入已变更。')
    for source in album['slots']:
        asset = source['source']
        path = (root/asset['resource']).resolve()
        if not path.is_relative_to(root.resolve()) or file_hash(path)!=asset['sha256']:
            raise AgentError('Frozen carousel reference changed')
        record={'occurrence_id':source['occurrence_id'],'sha256':asset['sha256'],'path':str(path)}
        store.put(job,'image_set_sources',source['occurrence_id'],record)
    if prior:
        return prior['plan']

    ready = [row for row in album['slots'] if not row['blocked_reason']]
    loaded = album_skill(loaded)
    templates = {row['asset_id']:row for row in loaded['presentation']['templates']}
    recipes = {row['id']:row for row in transferable_recipes(loaded)}
    adapted = {}
    for start in range(0,len(ready),PLAN_CHUNK_SIZE):
        sequence = ready[start:start+PLAN_CHUNK_SIZE]
        selected = [recipes[row['recipe_id']] for row in sequence]
        ids = {ident for recipe in selected for ident in recipe['rule_ids']}
        payload = {'skill_hash':loaded['sha256'],'source_product_id':album['id'],'sequence':sequence,
                   'templates':[templates[row['template_asset_id']] for row in sequence],'recipes':selected,
                   'style_rules':[rule for rule in loaded['style']['rules'] if rule['id'] in ids],
                   'main_slots_version':1,'album_mode':True,'target_analysis':analysis,'target_geometry':{'image_size':target_size},
                   'output_canvas':{'width':canvas[0],'height':canvas[1]},'target_views':['front'],'brief':brief}
        result=validate_main_plan(model(f'{key}-chunk-{start//PLAN_CHUNK_SIZE+1}','plan_set',payload),loaded,sequence,allow_blocked=True)
        adapted.update((slot['source_occurrence_ids'][0],slot) for slot in result['slots'])
    slots = []
    for position, source in enumerate(album['slots'],1):
        occurrence=source['occurrence_id']
        slot=adapted.get(occurrence) or {
            'title':source['title'],'source_occurrence_ids':[occurrence],'template_asset_id':source['template_asset_id'],
            'recipe_id':source['recipe_id'],'brief':'保留原相册图位。','required_target_views':['front'],
            'blocked_reason':source['blocked_reason'],'adaptation':'待补证后适配。'}
        slot.update(id=f'slot-{position:03d}',position=position)
        if not slot['blocked_reason']:
            frame=templates[slot['template_asset_id']]
            try:
                layers=fill_layers(frame,request,analysis,occurrence=occurrence,target=target)
                preflight_layers(layers,*canvas)
            except NeedsInput as error:
                slot['blocked_reason']=str(error)
            else:
                if layers:slot['overlay_layers']=layers
        slots.append(slot)
    plan = ImageSetPlan.model_validate({'is_mock':loaded['is_mock'],'source_product_id':album['id'],
                                       'album_sha256':album['sha256'],'slots':slots}).model_dump()
    store.put(job,'image_set_plans',key,{'input_hash':plan_input,'plan':plan,'skill_hash':loaded['sha256']})
    return plan


def failed_fidelity_evidence(store, job, stage, is_mock):
    """Expose a spent, settled QA contract failure for human review without claiming a pass."""
    pending=store.get(job,'model_validation_feedback',stage)
    if not pending or pending['status']!='pending':return None
    calls=store.db.execute('SELECT id,status,receipt FROM model_calls WHERE job=? AND stage=? ORDER BY rowid',(job,stage)).fetchall()
    if len(calls)<2 or any(call['status']!='settled' or not call['receipt'] for call in calls):return None
    if any((store.get(job,'model_call_details',call['id']) or {}).get('validation_result')!='failed' for call in calls[-2:]):return None
    return {'passed':False,'is_mock':is_mock,'issues':['自动保真质检未返回完整检查项，请人工对照原图。'],
            'findings':[],'checks':[], 'evidence_status':'invalid_model_response',
            'call_ids':[call['id'] for call in calls],'contract_error':pending['feedback']['error']}
