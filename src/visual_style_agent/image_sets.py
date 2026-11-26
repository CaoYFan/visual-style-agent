"""One-job image-set production: fixed skill, per-slot receipts and set-wide QA."""
from io import BytesIO
from copy import deepcopy
import json
from math import ceil
from pathlib import Path
import zipfile
import hashlib
import re
import time

from PIL import Image,ImageDraw,ImageOps

from .domain import AgentError,NeedsInput,ImageSetPlan,ImageSetEvaluation
from .storage import canonical,digest,file_hash,atomic_write,write_json

PLAN_CHUNK_SIZE=4


def source_album(loaded):
    products=loaded.get('collections',{}).get('products',[])
    if not products:raise NeedsInput('image_set_evidence','Whole-set production requires a bundled full reference album')
    return next((p for p in products if p['product_id']=='seed'),products[0])


def product_sequence(source):
    from .tmall_browser import PLATFORM_NOTICE_IMAGE
    sequence=source['design']['sequence']
    excluded=[r['occurrence_id'] for r in sequence if r.get('source_role')=='notice' and PLATFORM_NOTICE_IMAGE in r.get('source_url','')]
    supplemental=set(source.get('variant_inventory',{}).get('supplemental_occurrence_ids',[]))
    return [r for r in sequence if r['occurrence_id'] not in supplemental and r['occurrence_id'] not in excluded],excluded


def transferable_recipes(loaded):
    if loaded.get('is_mock'):return loaded['recipes']
    rules={r['id']:r for r in loaded['style']['rules']};templates={t['asset_id']:t for t in loaded['presentation']['templates']};result=[]
    for recipe in loaded['recipes']:
        frame=templates.get(recipe.get('source_asset_id'))
        if not frame or not frame.get('garments') or (frame.get('classification') or {}).get('image_role') not in {'hero','worn','flatlay','detail'}:continue
        selected=[r for r in recipe['rule_ids'] if rules[r]['scope']=='general']
        if selected:result.append(recipe|{'rule_ids':selected,'excluded_product_specific_rule_ids':[r for r in recipe['rule_ids'] if r not in selected]})
    return result


MAIN_IMAGE_ROLES = {
    'hero': '商品主视觉',
    'flatlay': '商品平铺图',
    'occupancy': '品牌占位图',
    'worn': '上身版型图',
    'split': '上身与局部特点图',
    'feature': '可见部位特点图',
}


def main_image_candidates(loaded):
    """Choose at most one evidenced layout per purpose, each backed by a distinct template."""
    templates = {row['asset_id']: row for row in (loaded.get('presentation') or {}).get('templates', [])}
    if not templates:
        raise NeedsInput('image_set_evidence', '此 Skill 缺少已蒸馏的视觉模板。')
    by_role = {role: [] for role in MAIN_IMAGE_ROLES}
    for recipe in transferable_recipes(loaded):
        frame = templates.get(recipe.get('source_asset_id'))
        if not frame or not frame['garments']:
            continue
        role = (frame.get('classification') or {}).get('image_role')
        models = frame['models']
        if role == 'hero' and not models:
            relationships = recipe.get('fixed_relationships', {})
            if frame['labels'] and any('left_vertical' in str(value) or 'right_vertical' in str(value)
                                       for value in relationships.values()):
                role = 'occupancy'
        elif role == 'worn' and len(models) == 1 and models[0]['facing'] == 'front':
            if len(frame['garments']) > 1 and 'detail' in frame['classification'].get('core', []):
                role = 'split'
        elif role == 'detail' and not models:
            role = 'feature'
        elif role != 'flatlay' or models:
            continue
        by_role[role].append((recipe, frame))
    selected = []
    used = set()
    for role, candidates in by_role.items():
        # A single-product reference transfers the full-garment layout most directly.
        if role in {'hero', 'flatlay'}:
            candidates.sort(key=lambda pair: len(pair[1]['garments']))
        for recipe, frame in candidates:
            if frame['asset_id'] in used:
                continue
            used.add(frame['asset_id'])
            selected.append({'occurrence_id': 'skill-main:' + frame['asset_id'], 'role': role,
                             'title': MAIN_IMAGE_ROLES[role], 'template_asset_id': frame['asset_id'],
                             'recipe_id': recipe['id'], 'product_id': frame['product_id']})
            break
    if not selected:
        raise NeedsInput('image_set_evidence', '此 Skill 缺少可迁移到商品主图的图位配方。')
    return selected


def validate_main_plan(value, loaded, sequence, *, allow_blocked=False):
    from .presentation import validate_plan as validate_presentation
    plan = ImageSetPlan.model_validate(value).model_dump()
    if (plan['is_mock'] != loaded['is_mock'] or plan['source_product_id'] != sequence[0]['product_id']
            or plan['excluded_platform_occurrences'] or len(plan['slots']) != len(sequence)
            or len({slot['id'] for slot in plan['slots']}) != len(sequence)):
        raise AgentError('Main-image plan differs from its approved template sequence')
    for position, (slot, source) in enumerate(zip(plan['slots'], sequence), 1):
        if (slot['position'] != position or slot['source_occurrence_ids'] != [source['occurrence_id']]
                or slot['template_asset_id'] != source['template_asset_id'] or slot['recipe_id'] != source['recipe_id']
                or slot['required_target_views'] != ['front']):
            raise AgentError('Main-image slot changed its approved template, recipe, or front-view boundary')
        slot['title'] = source['title']
        slot.pop('overlay_layers',None)
        if slot['blocked_reason']:
            continue
        layout = slot['presentation']
        if not layout and loaded['is_mock']:
            continue
        layout = validate_presentation(layout, loaded['presentation'], [])
        expects_model = source['role'] in {'worn', 'split'}
        if (layout['source_asset_id'] != slot['template_asset_id'] or len(layout['models']) != int(expects_model)
                or any(m['facing'] != 'front' for m in layout['models'])):
            raise AgentError('Main-image slot changed model placement or requested an unsupported view')
        if source['role'] in {'hero', 'flatlay', 'occupancy'} and len(layout['garments']) != 1:
            raise AgentError('Single-product main image cannot add garment variants')
        if source['role'] == 'split' and len(layout['garments']) < 2:
            raise AgentError('Split main image must retain its separate feature panel')
        slot['presentation'] = layout
    if not allow_blocked and all(slot['blocked_reason'] for slot in plan['slots']):
        raise NeedsInput('image_set_evidence', '当前原图没有足够的可见证据执行此 Skill 的主图图位。')
    return plan


def create_main_plan(store, job, loaded, model, target, analysis, brief, target_size, canvas):
    legacy = store.get(job, 'image_set_plans', 'skill-main-v1')
    if legacy:
        if legacy['skill_hash'] != loaded['sha256']:
            raise AgentError('Frozen main-image Skill changed')
        return legacy['plan']
    sequence = main_image_candidates(loaded)
    template_ids = {row['template_asset_id'] for row in sequence}
    recipe_ids = {row['recipe_id'] for row in sequence}
    recipes = [r for r in transferable_recipes(loaded) if r['id'] in recipe_ids]
    rule_ids = {rule for recipe in recipes for rule in recipe['rule_ids']}
    payload = {'skill_hash': loaded['sha256'], 'source_product_id': sequence[0]['product_id'], 'sequence': sequence,
               'templates': [t for t in loaded['presentation']['templates'] if t['asset_id'] in template_ids],
               'recipes': recipes, 'style_rules': [r for r in loaded['style']['rules'] if r['id'] in rule_ids],
               'main_slots_version': 1, 'target_analysis': analysis, 'target_sha256': target['sha256'],
               'target_geometry': {'image_size': target_size}, 'output_canvas': {'width': canvas[0], 'height': canvas[1]},
               'target_views': ['front'], 'target_color_count': 1, 'brief': brief}
    key = 'skill-main-v2'
    input_hash = digest(payload)
    saved = store.get(job, 'image_set_plans', key)
    if saved:
        if saved['input_hash'] != input_hash:
            raise AgentError('Frozen main-image plan inputs changed')
        return validate_main_plan(saved['plan'], loaded, sequence)
    plan = validate_main_plan(model(key, 'plan_set', payload), loaded, sequence)
    store.put(job, 'image_set_plans', key, {'input_hash': input_hash, 'plan': plan, 'skill_hash': loaded['sha256']})
    return plan


def validate_plan(value,loaded,occurrence_ids=None):
    plan=ImageSetPlan.model_validate(value).model_dump();source=source_album(loaded)
    sequence,excluded=product_sequence(source);expected=[r['occurrence_id'] for r in sequence]
    if occurrence_ids is None and plan['excluded_platform_occurrences']!=excluded:raise AgentError('Set plan must explicitly account for exact platform-only notices')
    if occurrence_ids is not None and plan['excluded_platform_occurrences'] not in ([],excluded):raise AgentError('A model chunk cannot exclude product occurrences')
    if occurrence_ids is not None:
        if not set(occurrence_ids)<=set(expected):raise AgentError('Set plan chunk includes unknown source occurrences')
        expected=[i for i in expected if i in set(occurrence_ids)]
    if plan['source_product_id']!=source['product_id']:raise AgentError('Image-set source album differs')
    slots=plan['slots'];ids=[s['id'] for s in slots];refs=[i for s in slots for i in s['source_occurrence_ids']]
    if len(ids)!=len(set(ids)) or [s['position'] for s in slots]!=list(range(1,len(slots)+1)):raise AgentError('Image-set IDs and ordered positions must be unique and contiguous')
    if len(refs)!=len(set(refs)) or set(refs)!=set(expected):raise AgentError('Image-set plan must cover every source occurrence exactly once, including blocked modules')
    order={ident:i for i,ident in enumerate(expected)}
    if [order[i] for i in refs]!=sorted(order[i] for i in refs):raise AgentError('Image-set plan changed the frozen source order')
    templates={t['asset_id']:t for t in loaded.get('presentation',{}).get('templates',[])}
    recipes={r.get('id'):r for r in loaded['recipes']}
    eligible={r['id'] for r in transferable_recipes(loaded)} if not plan['is_mock'] else set(recipes)
    for slot in slots:
        if slot['blocked_reason']:continue
        if slot['template_asset_id'] not in templates or slot['recipe_id'] not in recipes:raise AgentError('Every executable slot needs a real learned template and recipe')
        if slot['recipe_id'] not in eligible:raise AgentError('Selected recipe has no authorized transferable rules or visible garment template')
        if recipes[slot['recipe_id']].get('source_asset_id')!=slot['template_asset_id']:raise AgentError('Slot recipe and actual reference template differ')
        if not plan['is_mock'] and slot['presentation'] is None:raise AgentError('Every executable real slot needs its adapted output presentation')
        if slot['presentation'] is not None:
            from .presentation import validate_plan as validate_presentation
            slot['presentation']=validate_presentation(slot['presentation'],loaded['presentation'],[])
            if slot['presentation']['source_asset_id']!=slot['template_asset_id']:raise AgentError('Slot layout uses another source template')
            if any(m['facing'] in {'back','side'} for m in slot['presentation']['models']):
                slot['blocked_reason']='Only a front target image was supplied; planned back/side garment structure cannot be verified'
        if set(slot['required_target_views'])-{'front'}:
            slot['blocked_reason']='Only a front target image was supplied; back/side structure cannot be verified'
    return plan


BATCHES=('gallery','detail')
BATCH_LABELS={'gallery':'主图','detail':'详情图'}
BATCH_REVIEW='image_batch_review'
GALLERY_ROLES={'main','gallery'}


def batch_split(sequence):
    """Split the frozen album order into the leading main-image run and the rest.

    The split is decided by the frozen ``source_role`` and order, never by a model. Main images
    after the first detail image stay in the detail batch so the order is never rearranged.
    Returns {} when there is nothing to split (no main images, or nothing after them).
    """
    count=0
    for row in sequence:
        if row.get('source_role') not in GALLERY_ROLES:break
        count+=1
    if not 0<count<len(sequence):return {}
    return {'gallery':sequence[:count],'detail':sequence[count:]}


def plan_batches(loaded):
    return batch_split(product_sequence(source_album(loaded))[0])


def plan_records(store,job):
    """Registered base plans: a legacy whole-set plan, or the cumulative plan after each planned batch."""
    rows=store.records(job,'image_set_plans')
    result=[r['plan'] for r in rows if not r.get('batch')]
    batched={r['batch']:r for r in rows if r.get('batch')}
    slots=[]
    for name in BATCHES:
        row=batched.pop(name,None)
        if not row:break
        own=row['plan']['slots']
        if [s['position'] for s in own]!=list(range(len(slots)+1,len(slots)+len(own)+1)):raise AgentError('Batch plan does not continue the previous batch')
        slots=slots+own
        result.append(row['plan']|{'slots':slots})
    if batched:raise AgentError('A later image batch was planned before an earlier one')
    return result


def current_plan(store,job):
    plans=plan_records(store,job)
    return plans[-1] if plans else None


def register_sources(store,job,loaded,root):
    """Record the materialized source-album preview of each occurrence, for side-by-side review."""
    source=source_album(loaded);assets={a['asset_id']:a for a in source['assets']}
    for row in product_sequence(source)[0]:
        asset=assets[row['asset_id']];path=(Path(root)/asset['resource']).resolve()
        if not path.is_relative_to(Path(root).resolve()) or file_hash(path)!=asset['preview_sha256']:raise AgentError('Source album preview changed')
        value={'occurrence_id':row['occurrence_id'],'asset_id':row['asset_id'],'sha256':asset['preview_sha256'],'path':str(path)}
        if store.get(job,'image_set_sources',row['occurrence_id'])!=value:store.put(job,'image_set_sources',row['occurrence_id'],value)


def create_plan(store,job,loaded,model,analysis,brief,*,target_geometry=None,canvas=None,batch=None):
    source=source_album(loaded)
    sequence,excluded=product_sequence(source)
    whole=sequence;previous=[]
    if batch is not None:
        batches=batch_split(sequence)
        if batch not in batches:raise AgentError('This album has no such image batch')
        sequence=batches[batch]
        earlier=BATCHES[:BATCHES.index(batch)]
        rows={r['batch']:r for r in store.records(job,'image_set_plans') if r.get('batch')}
        if any(name not in rows for name in earlier):raise AgentError('Plan the earlier image batch first')
        previous=[s for name in earlier for s in rows[name]['plan']['slots']]
    recipes=transferable_recipes(loaded);template_ids={r['source_asset_id'] for r in recipes};rule_ids={i for r in recipes for i in r['rule_ids']}
    if not recipes:raise NeedsInput('image_set_evidence','No transferable recipe is available for the distinct target product')
    payload={'skill_hash':loaded['sha256'],'source_product_id':source['product_id'],'sequence':sequence,'excluded_platform_occurrences':excluded,
        'frames':source['design']['frames'],'structure':source['design'].get('structure'),
        'templates':[{k:t[k] for k in ('asset_id','product_id','classification','garments','models','labels') if k in t} for t in loaded['presentation']['templates'] if t['asset_id'] in template_ids],
        'recipes':recipes,'style_rules':[r for r in loaded['style']['rules'] if r['id'] in rule_ids],
        'target_analysis':analysis,'target_geometry':target_geometry,'output_canvas':canvas,'target_views':['front'],'target_color_count':1,'brief':brief,
        'contract':'Cover every supplied occurrence in order exactly once. Merge only adjacent occurrences with an explicit adaptation. Keep unsupported information and unobserved target back/side as blocked slots. Source garment attributes are not target facts. Reference colors map to the single observed target color. Each executable slot MUST include presentation: source_asset_id, garments, models, labels=[], adaptations. These are FINAL output-normalized coordinates adapted to the target product and output canvas, not a literal copy of source coordinates. Pants occupy the natural lower body, not the sweatshirt upper body. Preserve target garment proportions and account for source/target/canvas aspect ratios. Explain occupancy, pose, crop and label changes in adaptations. No source text or logos.'}
    sizes={r['asset_id']:r.get('source_size') for receipt in loaded['learning_evidence']['visual_inputs'].values() for r in receipt['images']}
    payload['templates']=[t|{'source_image_size':sizes.get(t['asset_id'])} for t in payload['templates']]
    key='image-set-plan-'+loaded['sha256'][:16]
    if batch is not None:
        key+='-'+batch
        payload|={'batch':batch,'previous_slots_sha256':digest(previous)}
    batch_ids=[r['occurrence_id'] for r in sequence]
    covered=[r['occurrence_id'] for r in whole][:whole.index(sequence[-1])+1] if batch is not None else None

    def cumulative(own):
        # Each batch covers exactly its own frozen slice; the whole set is checked once every batch exists.
        plan=own|{'slots':previous+own['slots']}
        ids=[i for s in plan['slots'] for i in s['source_occurrence_ids']]
        if ids!=covered:raise AgentError('Image batches changed the frozen source order')
        return validate_plan(plan,loaded,None if set(ids)=={r['occurrence_id'] for r in whole} else ids)

    saved=store.get(job,'image_set_plans',key)
    if saved:
        if saved['input_hash']!=digest(payload):raise AgentError('Frozen image-set plan input changed')
        return cumulative(saved['plan']) if batch is not None else validate_plan(saved['plan'],loaded)
    slots=[]
    for index in range(0,len(sequence),PLAN_CHUNK_SIZE):
        rows=sequence[index:index+PLAN_CHUNK_SIZE]
        chunk=payload|{'sequence':rows,'occurrence_ids':[r['occurrence_id'] for r in rows]}
        result=validate_plan(model(key+'-chunk-'+str(index//PLAN_CHUNK_SIZE+1),'plan_set',chunk),loaded,chunk['occurrence_ids'])
        if result['is_mock']!=loaded['is_mock']:raise AgentError('Set chunk provenance differs')
        for slot in result['slots']:
            slots.append(slot|{'id':'slot-'+str(len(slots)+1).zfill(3),'position':len(slots)+1})
    header={'is_mock':loaded['is_mock'],'source_product_id':source['product_id'],'excluded_platform_occurrences':excluded}
    if batch is None:
        plan=validate_plan(header|{'slots':slots},loaded)
        if plan['is_mock']!=loaded['is_mock']:raise AgentError('Image-set plan provenance differs')
        store.put(job,'image_set_plans',key,{'input_hash':digest(payload),'plan':plan,'skill_hash':loaded['sha256']})
        return plan
    own=validate_plan(header|{'slots':slots},loaded,batch_ids)
    if own['is_mock']!=loaded['is_mock']:raise AgentError('Image-set plan provenance differs')
    offset=len(previous)
    own['slots']=[s|{'id':'slot-'+str(offset+s['position']).zfill(3),'position':offset+s['position']} for s in own['slots']]
    plan=cumulative(own)
    store.put(job,'image_set_plans',key,{'input_hash':digest(payload),'plan':own,'skill_hash':loaded['sha256'],'batch':batch})
    return plan


def request_front_adaptation(store,job,instruction):
    """Freeze the user's replacement instruction against this target and plan."""
    info=store.job(job);plans=store.records(job,'image_set_plans')
    if not info['config'].get('image_set_version') or len(plans)!=1 or not instruction.strip():raise AgentError('A frozen image set and explicit replacement instruction are required')
    if plans[0].get('batch'):raise AgentError('Front-visible replacement is not available for a batched image set')
    plan=plans[0]['plan']
    if not any(s['blocked_reason'] for s in plan['slots']):raise AgentError('There are no blocked source modules to replace')
    value={'version':1,'source_plan_sha256':digest(plan),'target_sha256':info['request']['target_hash'],
        'instruction':instruction.strip(),'replacement_scope':'front_visible_only','operator':'user'}
    saved=store.get(job,'image_set_adaptation_requests','current')
    if saved and saved!=value:raise AgentError('The frozen image-set adaptation request changed')
    store.put(job,'image_set_adaptation_requests','current',value)
    return value


def adapt_blocked_plan(store,job,loaded,plan,model,analysis,target,config):
    """Replace only blocked modules; preserve all paid output bindings and order."""
    request=store.get(job,'image_set_adaptation_requests','current')
    if not request:return plan
    if request['target_sha256']!=target['sha256']:raise AgentError('Adaptation belongs to a different target')
    key=digest(request);saved=store.get(job,'image_set_plan_adaptations',key)
    if saved:
        if digest(plan) not in {saved['source_plan_sha256'],saved['output_plan_sha256']}:raise AgentError('Adaptation belongs to a different frozen plan')
        return validate_plan(registered_plan(store,job,saved['output_plan_sha256']),loaded)
    if request['source_plan_sha256']!=digest(plan):raise AgentError('Adaptation source plan changed')
    blocked=[s for s in plan['slots'] if s['blocked_reason']]
    if not blocked:return plan
    prepare_adaptation_forecast(store,job,config)
    source=source_album(loaded);sequence,_=product_sequence(source);by_occurrence={r['occurrence_id']:r for r in sequence}
    recipes=transferable_recipes(loaded);template_ids={r['source_asset_id'] for r in recipes};rule_ids={i for r in recipes for i in r['rule_ids']}
    with Image.open(target['path']) as image:target_size=list(image.size)
    payload={'skill_hash':loaded['sha256'],'source_product_id':source['product_id'],'adaptation_request':request,
        'templates':[{k:t[k] for k in ('asset_id','product_id','classification','garments','models','labels') if k in t} for t in loaded['presentation']['templates'] if t['asset_id'] in template_ids],
        'recipes':recipes,'style_rules':[r for r in loaded['style']['rules'] if r['id'] in rule_ids],
        'target_analysis':analysis,'target_geometry':{'image_size':target_size},'output_canvas':{'width':config.width,'height':config.height},
        'target_views':['front'],'target_color_count':1,
        'contract':'The user explicitly REPLACED the unsupported modules, not approved inventing their original facts. For EACH supplied original slot create exactly one front-visible replacement module, e.g. silhouette, waistband, visible seams, pockets or hem. Preserve occurrence IDs and supplied order; do not merge slots. Original back views, size charts, promotions and material claims are no longer requested content. Keep the learned visual language, exact recipe/template binding, but adapt it to the observed trousers. Only front garment construction; models facing front. No text, logos, measurements or inferred material facts. Each executable slot needs presentation with final normalized garments/models geometry, labels=[], adaptations explaining the replacement and canvas/target framing. The Chinese brief is the executable prompt. Keep uncertainty explicit; block only if even a front-visible replacement cannot be evidenced.'}
    replacements={}
    for offset in range(0,len(blocked),PLAN_CHUNK_SIZE):
        original=blocked[offset:offset+PLAN_CHUNK_SIZE];occurrences=[i for s in original for i in s['source_occurrence_ids']]
        chunk=payload|{'sequence':[by_occurrence[i] for i in occurrences],'occurrence_ids':occurrences,'original_blocked_slots':original}
        value=validate_plan(model('image-set-adapt-'+key[:16]+'-chunk-'+str(offset//PLAN_CHUNK_SIZE+1),'plan_set',chunk),loaded,occurrences)
        if value['is_mock']!=plan['is_mock'] or len(value['slots'])!=len(original):raise AgentError('Replacement provenance or slot count changed')
        for before,after in zip(original,value['slots']):
            if before['source_occurrence_ids']!=after['source_occurrence_ids']:raise AgentError('A replacement moved or merged source modules')
            replacements[before['id']]=after|{'id':before['id'],'position':before['position']}
    result=validate_plan(plan|{'slots':[replacements.get(s['id'],s) for s in plan['slots']]},loaded)
    receipt={'request_sha256':key,'request':request,'source_plan_sha256':digest(plan),'output_plan_sha256':digest(result),'plan':result,
        'changes':[{'slot_id':s['id'],'before':s,'after':replacements[s['id']]} for s in blocked]}
    store.put(job,'image_set_plan_adaptations',key,receipt)
    return result


def prepare_adaptation_forecast(store,job,config):
    request=store.get(job,'image_set_adaptation_requests','current')
    if not request or not config.learning_optimization or not config.learning_optimization.forecast:return None
    from .learning_forecast import workload,ensure_forecast
    plan=registered_plan(store,job,request['source_plan_sha256']);key=digest(request)
    if request['target_sha256']!=store.job(job)['request']['target_hash']:raise AgentError('Adaptation forecast belongs to another target')
    extension=store.get(job,'image_set_forecast_extensions',key)
    if not extension:
        previous=store.get(job,'learning_forecast_work','current')
        work=deepcopy(previous['workload'] if previous else workload(store,job,config))
        tasks=work.setdefault('distill',{});tasks['plan_set']=tasks.get('plan_set',0)+ceil(sum(bool(s['blocked_reason']) for s in plan['slots'])/PLAN_CHUNK_SIZE)
        extension={'adaptation_request_sha256':key,'workload':work}
        store.put(job,'image_set_forecast_extensions',key,extension)
    store.put(job,'learning_forecast_work','current',extension)
    return ensure_forecast(store,job,config)


def front_pocket_pose(plan,analysis):
    """Restate an authorized front pocket crop; never attest side construction."""
    facts=analysis.get('facts',[])
    if not any(re.search(r'hands?.*pockets?|手.*(?:插|放).*口袋',f,re.I) for f in facts):return plan,[]
    result=deepcopy(plan);changes=[]
    for slot in result['slots']:
        presentation=slot.get('presentation') or {};models=presentation.get('models',[])
        if not slot['blocked_reason'].startswith('Only a front target image') or slot['required_target_views']!=['front'] or not re.search(r'口袋|pocket',slot['brief'],re.I):continue
        if not models or any(m['facing'] not in {'front','side'} for m in models):continue
        side=[m for m in models if m['facing']=='side']
        if not side or any('侧向入镜' not in m['pose'] for m in side):continue
        before=deepcopy(slot)
        for model in side:model.update(facing='front',pose=model['pose'].replace('侧向入镜','正面入镜'))
        reason='用户已确认仅用正面可证实内容替换；已观察到插袋动作，改为正面口袋局部，不主张侧后结构。'
        slot.update(blocked_reason='',title='正面口袋局部',adaptation=slot['adaptation']+' '+reason,brief=slot['brief']+' 必须正面取景，不展示侧面或背面结构。')
        presentation['adaptations'].append(reason);changes.append({'slot_id':slot['id'],'before':before,'after':deepcopy(slot)})
    return result,changes


def normalize_front_pocket_plan(store,job,loaded,plan,analysis):
    request=store.get(job,'image_set_adaptation_requests','current')
    if not request or request['replacement_scope']!='front_visible_only':return plan
    result,changes=front_pocket_pose(plan,analysis)
    if not changes:return plan
    key=digest({'request':request,'parent_plan':digest(plan),'policy':'front_pocket_pose_v1'})
    prior=store.get(job,'image_set_plan_adaptations',key)
    if prior:
        if prior['normalization']['analysis_sha256']!=digest(analysis):raise AgentError('Front view normalization evidence changed')
        return validate_plan(registered_plan(store,job,prior['output_plan_sha256']),loaded)
    for row in changes:
        if store.get(job,'image_set_outputs',row['slot_id']) or any(op['stage'].endswith('-slot-'+row['slot_id']+'-image') for op in store.records(job,'image_operations')):
            raise AgentError('Cannot change a paid image slot while normalizing its view')
    result=validate_plan(result,loaded);base=registered_plan(store,job,request['source_plan_sha256'])
    receipt={'request_sha256':digest(request),'request':request,'source_plan_sha256':digest(base),'output_plan_sha256':digest(result),'plan':result,
        'changes':[{'slot_id':s['id'],'before':s,'after':next(r for r in result['slots'] if r['id']==s['id'])} for s in base['slots'] if s['blocked_reason']],
        'normalization':{'version':1,'parent_plan_sha256':digest(plan),'analysis':analysis,'analysis_sha256':digest(analysis),'changes':changes}}
    store.put(job,'image_set_plan_adaptations',key,receipt)
    return registered_plan(store,job,digest(result))


def registered_plan(store,job,sha256):
    """Resolve a base or audited replacement plan for independent pixel QA."""
    bases=plan_records(store,job)
    plans=[p for p in bases if digest(p)==sha256]
    receipts=store.records(job,'image_set_plan_adaptations')
    for receipt in receipts:
        if receipt['output_plan_sha256']!=sha256:continue
        request=store.get(job,'image_set_adaptation_requests','current')
        source=next((p for p in bases if digest(p)==receipt['source_plan_sha256']),None)
        if not source or request!=receipt['request'] or digest(request)!=receipt['request_sha256'] or request['source_plan_sha256']!=digest(source) or request['target_sha256']!=store.job(job)['request']['target_hash']:
            raise AgentError('Adapted plan request or source binding changed')
        changes=receipt['changes'];ids=[r['slot_id'] for r in changes];by_id={s['id']:s for s in source['slots']}
        if len(ids)!=len(set(ids)) or set(ids)!={s['id'] for s in source['slots'] if s['blocked_reason']}:raise AgentError('Adaptation must account for exactly the blocked modules')
        for row in changes:
            before=by_id[row['slot_id']];after=row['after']
            if row['before']!=before or any(after[k]!=before[k] for k in ('id','position','source_occurrence_ids')):raise AgentError('Adaptation changed a completed module or its source order')
        after={r['slot_id']:r['after'] for r in changes};rebuilt=source|{'slots':[after.get(s['id'],s) for s in source['slots']]}
        if rebuilt!=receipt['plan'] or digest(rebuilt)!=sha256:raise AgentError('Adapted plan receipt changed')
        normalization=receipt.get('normalization')
        if normalization:
            if normalization['version']!=1:raise AgentError('Unsupported front view normalization version')
            parent=next((r for r in receipts if not r.get('normalization') and r['output_plan_sha256']==normalization['parent_plan_sha256']),None)
            if not parent or digest(normalization['analysis'])!=normalization['analysis_sha256']:raise AgentError('Front view normalization parent or evidence changed')
            original=registered_plan(store,job,parent['output_plan_sha256']);expected,edits=front_pocket_pose(original,normalization['analysis'])
            if expected!=rebuilt or edits!=normalization['changes']:raise AgentError('Front view normalization changed unrelated slots or facts')
        plans.append(rebuilt)
    if len(plans)!=1:raise AgentError('Set plan is not uniquely registered')
    return plans[0]


def bind_slot(loaded,slot,root):
    frame=next(t for t in loaded['presentation']['templates'] if t['asset_id']==slot['template_asset_id'])
    if frame.get('album_resource'):
        resource, sha=frame['album_resource'], frame['preview_sha256']
    else:
        receipt=loaded['learning_evidence']['visual_inputs'][frame['product_id']]
        row=next(r for r in receipt['images'] if r['asset_id']==frame['asset_id'])
        resource, sha=row['full_preview'], row['full_preview_sha256']
    path=(root/resource).resolve()
    if not path.is_relative_to(root.resolve()) or file_hash(path)!=sha:raise AgentError('Image-set template pixels changed')
    reference={'id':frame['asset_id'],'path':str(path),'sha256':sha}
    recipe=next(r for r in transferable_recipes(loaded) if r['id']==slot['recipe_id'])
    bounded={k:v for k,v in loaded.items() if k not in {'collections','learning_evidence','presentation_previews'}}
    bounded.update(instructions='按固定skill的当前配方与规则执行；目标事实优先。仅迁移可见呈现关系，不推断目标未见的结构、材质或文字。',
        style=loaded['style']|{'rules':[r for r in loaded['style']['rules'] if r['id'] in recipe['rule_ids']]},recipes=[recipe],
        presentation={'version':2,'templates':[frame]},reference_images=[reference])
    return bounded,reference


def generation_plan(loaded,slot,analysis,width,height,repair=None):
    """Compile the model-authored set brief and measured layout, without a new call."""
    from .domain import Plan
    from .presentation import validate_plan as validate_presentation
    frame=loaded['presentation']['templates'][0];recipe=loaded['recipes'][0]
    layout=slot.get('presentation')
    if layout is None:
        if not loaded['is_mock']:raise AgentError('A real image slot is missing its adapted layout')
        layout={'source_asset_id':frame['asset_id'],'garments':frame['garments'],'models':frame['models'],'labels':[],
            'adaptations':[slot['adaptation'],'Mock layout only; not real quality evidence.']}
    layout={**layout,'adaptations':layout['adaptations']+['Only the observed target color and construction may be used. Omit all source labels, logos, claims and unapproved text.']}
    layout=validate_presentation(layout,loaded['presentation'],[])
    prompt=slot['brief']+'\n明确适配：'+slot['adaptation']+'\n目标已知事实：'+json.dumps(analysis,ensure_ascii=False)
    if slot['source_occurrence_ids'][0].startswith('skill-main:') or '#' in slot['source_occurrence_ids'][0] and slot.get('overlay_layers'):
        prompt+='\n图位与参考：'+slot['title']+'，参考图仅用于排版、光影、背景和姿态。第一张输入图是商品身份和结构的依据。'
        prompt+='\n已蒸馏配方的视觉关系（按本图位适配后执行）：'+json.dumps(recipe.get('fixed_relationships',{}),ensure_ascii=False)
        prompt+='\n适用的品牌视觉规则：'+'；'.join(r['instruction'] for r in loaded['style']['rules'])
        prompt+='\n保留原图可见的商品结构、原色及自身标记。构图以本图位实际测量及适配后的框为准。保留构图中的信息锚位与视觉层级，但只用留白或已观察到的局部图像表达，禁止抄来源文字、标志、性能和材质，不填未授权文案。'
    elif slot['source_occurrence_ids'][0].startswith('main-variant-'):
        prompt+='\n商品正面原图是唯一商品依据。保留目标自身可见的织标、刺绣、图案和领纹。禁止添加广告文字、装饰或来源商品的标记。'
    else:
        prompt+='\n只迁移当前配方的视觉呈现，不转移参考商品的品牌、材质、结构或性能事实。不添加标签、文字、标识或未知背面结构。'
    if repair:prompt+='\n依据上次实际图片检查修复：'+json.dumps(repair,ensure_ascii=False)
    if slot.get('overlay_layers'):
        prompt+='\n只生成底图，保留目标商品自身标识。文字、角标、卡片、色块、示意图与标志由程序叠加。为图层预留区域：'+json.dumps([r['box'] for r in slot['overlay_layers']],ensure_ascii=False)
    return Plan.model_validate({'prompt':prompt,'rule_ids':recipe['rule_ids'],'width':width,'height':height,'count':1,
        'is_mock':loaded['is_mock'],'presentation':layout}).model_dump()


def check_slot_style(store,job,stage,payload,model):
    """A settled, exhausted QA contract failure fails this slot, not its siblings."""
    prior=store.get(job,'image_set_style_failures',stage)
    if prior:
        if prior['payload_sha256']!=digest(payload):raise AgentError('Failed style check input changed')
        return None,prior
    calls=store.db.execute('SELECT * FROM model_calls WHERE job=? AND stage=? ORDER BY rowid',(job,stage)).fetchall()
    pending=store.get(job,'model_validation_feedback',stage)
    def missing_recommendation():
        saved=store.get(job,'model_validation_feedback',stage)
        if not saved or saved['status']!='pending' or saved.get('feedback',{}).get('error')!='Style mismatch requires a repair':return False
        from .domain import StyleEvaluation
        try:value=StyleEvaluation.model_validate(saved['feedback']['previous_result']).model_dump()
        except ValueError:return False
        findings=value['findings'];dimensions=[r['dimension'] for r in findings]
        return len(dimensions)==len(set(dimensions)) and set(dimensions)==set(payload['style_card']['weights']) and any(r['status']=='mismatch' and not r['repair'].strip() for r in findings)
    exhausted=len(calls)>=2 and pending and pending['status']=='pending' and all(
        (store.get(job,'model_call_details',r['id']) or {}).get('validation_result')=='failed' for r in calls[-2:])
    declined=missing_recommendation();exhausted=exhausted or declined
    error='Style mismatches were reported without actionable repair recommendations; retain the failed result and decline another correction.' if declined else None
    if not exhausted:
        try:return model(stage,'evaluate_style',payload),None
        except NeedsInput as failure:
            if failure.reason=='stage_retry_rate' and missing_recommendation():declined=True
            elif failure.reason!='quality_evidence':raise
            error=str(failure)
        calls=store.db.execute('SELECT * FROM model_calls WHERE job=? AND stage=? ORDER BY rowid',(job,stage)).fetchall()
    if not calls or any(r['status']!='settled' or not r['receipt'] for r in calls):raise NeedsInput('quality_evidence','Style QA has an unsettled request; reconcile before continuing')
    for call in calls:
        request=store.get(job,'model_request_inputs',call['id'])
        if not request or digest(request['payload'])!=digest(payload):raise AgentError('Failed style response belongs to another input')
    raw=store.get(job,'provider_responses',calls[-1]['id'])
    failure={'stage':stage,'reason':'model_contract_invalid','message':error or 'Style QA contract was invalid after one bounded correction',
        'payload_sha256':digest(payload),'call_ids':[r['id'] for r in calls],'raw_response':raw,'correction_declined':declined}
    store.put(job,'image_set_style_failures',stage,failure)
    return None,failure


def freeze_slot_style_payload(store,job,stage,payload):
    """Keep paid scorecards exact; new cards explicitly check label absence."""
    def shared(value):
        value=deepcopy(value);card=value['style_card']
        for field in ('weights','label_policy','model_policy','target_product_facts','transfer_scope'):card.pop(field,None)
        return value
    saved=store.get(job,'image_set_style_payloads',stage)
    if saved:
        if digest(saved['payload'])!=saved['sha256']:raise AgentError('Frozen style-QA payload changed')
        if digest(shared(saved['payload']))!=digest(shared(payload)):raise AgentError('Frozen style-QA evidence changed')
        return saved['payload']
    call=store.db.execute('SELECT id FROM model_calls WHERE job=? AND stage=? ORDER BY rowid LIMIT 1',(job,stage)).fetchone()
    previous=store.get(job,'model_request_inputs',call['id']) if call else None
    frozen=previous['payload'] if previous else payload
    if digest(shared(frozen))!=digest(shared(payload)):raise AgentError('Paid style-QA evidence changed')
    store.put(job,'image_set_style_payloads',stage,{'version':1 if previous else 2,'payload':frozen,'sha256':digest(frozen)})
    return frozen


def record_slot(store,job,slot,run,revision=None):
    verify_run(store,job,run)
    existing=store.get(job,'image_set_outputs',slot['id'])
    passed=slot_passed(run)
    result={'slot':slot,'run_id':run['id'],'skill_hash':run['skill_hash'],'outputs':run['outputs'],
        'passed':passed,'fidelity':run['evaluation'],'style':run.get('style_evaluation')}
    if revision is not None:result['revision']=revision
    if existing and existing!=result and (revision is None or revision<=existing.get('revision',1)):
        raise AgentError('Image-set slot output changed without a versioned repair')
    store.put(job,'image_set_outputs',slot['id'],result)
    return result


def slot_passed(run):
    findings=(run.get('style_evaluation') or {}).get('findings',[])
    return bool(run['evaluation']['passed']) and bool(findings) and all(f['status']=='match' for f in findings)


def verify_run(store,job,run):
    if not isinstance(run,dict) or not run.get('id'):raise AgentError('Image-set generation record is missing')
    saved=store.get(job,'generation_runs',run['id'])
    receipt=store.get(job,'image_operations',run['id']+'-image')
    request=store.job(job)['request']
    base_outputs=run.get('base_outputs') if run.get('album_composition_id') else run['outputs']
    if saved!=run or not receipt or receipt['status']!='succeeded' or receipt.get('result',{}).get('outputs')!=base_outputs:
        raise AgentError('Image-set output lacks its exact successful image-tool receipt')
    if run.get('album_composition_id'):
        layer_receipt=store.get(job,'album_compositions',run['album_composition_id'])
        if not layer_receipt or layer_receipt!=run.get('overlay_receipt') or layer_receipt['base']!=base_outputs or layer_receipt['outputs']!=run['outputs']:
            raise AgentError('Image-set output lacks the matching album composition receipt')
    payload=receipt.get('payload',{})
    if payload.get('loaded_hash')!=run['skill_hash'] or payload.get('target_asset',{}).get('sha256')!=request.get('target_hash'):
        raise AgentError('Image-set tool receipt belongs to another target or skill')


def overview(store,job,plan,target):
    records={r['slot']['id']:r for r in store.records(job,'image_set_outputs')}
    rows=[];seen=set();issues=[]
    for slot in plan['slots']:
        row=records.get(slot['id'])
        if slot['blocked_reason']:issues.append({'slot_id':slot['id'],'reason':slot['blocked_reason']});continue
        if not row:issues.append({'slot_id':slot['id'],'reason':'missing output'});continue
        if row['slot']!=slot:raise AgentError('Image-set slot binding changed')
        run=store.get(job,'generation_runs',row['run_id']);verify_run(store,job,run)
        if row['passed']!=slot_passed(run):raise AgentError('Image-set pass flag differs from its independent checks')
        if len(row['outputs'])!=1:raise AgentError('An image-set slot must contain exactly one verified output')
        asset=row['outputs'][0]
        if file_hash(Path(asset['path']))!=asset['sha256']:raise AgentError('Image-set output pixels changed')
        if asset['sha256'] in seen:issues.append({'slot_id':slot['id'],'reason':'duplicate output pixels'})
        seen.add(asset['sha256'])
        if not row['passed']:issues.append({'slot_id':slot['id'],'reason':'single-image fidelity or style did not pass'})
        rows.append({'slot_id':slot['id'],'position':slot['position'],'title':slot['title'],'asset':asset,'run_id':row['run_id']})
    if set(records)-{s['id'] for s in plan['slots']}:raise AgentError('Unplanned image-set output')
    tile=160;cols=6;entries=[('TARGET',target)]+[(r['slot_id'],r['asset']) for r in rows]
    sheet=Image.new('RGB',(cols*tile,((len(entries)+cols-1)//cols)*(tile+24)),'white');draw=ImageDraw.Draw(sheet)
    for i,(label,asset) in enumerate(entries):
        if file_hash(Path(asset['path']))!=asset['sha256']:raise AgentError('Image-set overview source changed')
        with Image.open(asset['path']) as im:thumb=ImageOps.contain(im.convert('RGB'),(tile,tile))
        x=(i%cols)*tile;y=(i//cols)*(tile+24);sheet.paste(thumb,(x,y+24));draw.text((x+3,y+4),label,fill='black')
    data=BytesIO();sheet.save(data,format='JPEG',quality=90)
    path=store.root/'jobs'/job/'image-set'/'overview.jpg';atomic_write(path,data.getvalue())
    return {'plan_sha256':digest(plan),'rows':rows,'issues':issues,'sheet':{'path':str(path),'sha256':file_hash(path)},
        'image_bindings':[{'asset_id':label,'sha256':asset['sha256']} for label,asset in entries],
        'review_contract':{'expected_checks':len(rows)*4,'aspects':['coverage','order','style_consistency','product_consistency'],
            'instruction':'Return every slot/aspect pair exactly once. Keep each observation concise: at most 12 English words or 20 Chinese characters. Assess only visible pixels; unreadable details are uncertain. If issues is nonempty, passed must be false even if all overview checks match. No numeric scores or human approval.'}}


def validate_group(value,payload):
    result=ImageSetEvaluation.model_validate(value).model_dump();ids={r['slot_id'] for r in payload['rows']};pairs=[]
    for check in result['checks']:
        if check['slot_id'] not in ids or not set(check['evidence_asset_ids'])<={'TARGET'}|ids:raise AgentError('Set quality cites unknown pixels')
        if check['slot_id'] not in check['evidence_asset_ids']:raise AgentError('Set quality must cite that slot actual pixels')
        pairs.append((check['slot_id'],check['aspect']))
    expected={(ident,aspect) for ident in ids for aspect in ('coverage','order','style_consistency','product_consistency')}
    if len(pairs)!=len(set(pairs)) or set(pairs)!=expected:raise AgentError('Set quality must cover every output and all four set dimensions')
    passed=not payload['issues'] and bool(ids) and all(c['status']=='match' for c in result['checks'])
    if result['passed']!=passed:raise AgentError('Set quality pass flag conflicts with defects or missing slots')
    return result


def finish(store,job,plan,target,model):
    payload=overview(store,job,plan,target)
    if payload['rows']:
        result=validate_group(model('image-set-evaluate-'+digest(payload)[:16],'evaluate_set',payload),payload)
    else:result={'is_mock':plan['is_mock'],'passed':False,'checks':[]}
    if result['is_mock']!=plan['is_mock']:raise AgentError('Set quality provenance differs')
    report={'plan':plan,'overview':payload,'evaluation':result,'complete':result['passed'],
        'ordered_outputs':[{'slot_id':r['slot_id'],'position':r['position'],**r['asset']} for r in payload['rows']],
        'human_accepted':False,'adaptations':store.records(job,'image_set_plan_adaptations')}
    store.put(job,'image_set_reports','current',report)
    write_json(store.root/'jobs'/job/'image-set'/'report.json',report)
    return report


def checked_report(store,job,report):
    request=store.job(job)['request'];target={'path':request['target'],'sha256':request['target_hash']}
    plan=registered_plan(store,job,report['overview']['plan_sha256'])
    if digest(overview(store,job,plan,target))!=digest(report['overview']):raise AgentError('Export differs from the checked image set')
    expected=[{'slot_id':r['slot_id'],'position':r['position'],**r['asset']} for r in report['overview']['rows']]
    if report['ordered_outputs']!=expected:raise AgentError('Export order or pixels differ from the checked image set')
    return target


def create_set_review(store,job,report,revision,skill_hash,skill,batch=None):
    ident=f'image-set-batch-{batch["name"]}-{revision}' if batch else f'image-set-review-{revision}'
    snapshot={'id':ident,'job':job,'revision':revision,'skill_hash':skill_hash,'report':report,'store_skill':skill}
    if batch:snapshot['batch']=batch
    row={'id':ident,'hash':digest(snapshot),'snapshot':snapshot}
    prior=store.get(job,'image_set_reviews',ident)
    if prior and prior!=row:raise AgentError('Immutable image-set review changed')
    if not prior:store.put(job,'image_set_reviews',ident,row)
    return row


def review_reason(row):
    return BATCH_REVIEW if row['snapshot'].get('batch') else 'image_set_review'


def call_tokens(row):
    receipt=json.loads(row['receipt']) if row['receipt'] else None
    if receipt:return int(receipt.get('prompt_tokens') or 0)+int(receipt.get('completion_tokens') or 0)
    reserved=json.loads(row['reservation']).get('reserved',{})
    return int(reserved.get('input_tokens') or 0)+int(reserved.get('output_tokens') or 0)


def batch_forecast(store,job,row):
    """Expected work of the next batch, from this run's own finished batch, against what is left.

    Plan chunks are exact (ceil(n/4)); tokens and image calls per image are this run's observed
    averages so far, never a model guess. Unsettled calls count at their reservation.
    """
    from .model_budget import ModelLedger
    batch=row['snapshot']['batch'];info=store.job(job);config=info['config']
    calls=store.db.execute('SELECT stage,status,reservation,receipt FROM model_calls WHERE job=?',(job,)).fetchall()
    chunks=[call_tokens(c) for c in calls if re.search(r'^image-set-plan-[0-9a-f]+-'+batch['name']+r'-chunk-\d+$',c['stage'])]
    slots=[call_tokens(c) for c in calls if c['stage'].startswith('generation-') and '-slot-' in c['stage']]
    groups=[call_tokens(c) for c in calls if c['stage'].startswith('image-set-evaluate-')]
    generated=len(row['snapshot']['report']['ordered_outputs'])
    image_calls=store.counters(job).get('image_calls',0)
    following=batch['next_occurrences']
    plan_calls=ceil(following/PLAN_CHUNK_SIZE)
    per_chunk=sum(chunks)/len(chunks) if chunks else 0
    per_image=sum(slots)/generated if generated else 0
    per_image_calls=image_calls/generated if generated else 1
    tokens=ceil(plan_calls*per_chunk+following*per_image+(max(groups) if groups else 0))
    expected_images=ceil(following*max(per_image_calls,1))
    usage=ModelLedger(store).total_tokens(job)
    remaining_images=config['limits']['image_calls']-image_calls
    remaining_tokens=usage['remaining']
    return {'batch':batch['next'],'label':batch['next_label'],'occurrences':following,'plan_calls':plan_calls,
            'image_calls':expected_images,'tokens':tokens,
            'used':{'tokens':usage['used'],'image_calls':image_calls},
            'remaining':{'tokens':remaining_tokens,'image_calls':remaining_images},
            'limits':{'tokens':usage['ceiling'],'image_calls':config['limits']['image_calls']},
            'sufficient':remaining_images>=expected_images and (remaining_tokens is None or remaining_tokens>=tokens)}


def validate_review_decision(store,job,review_id,decision,*,at_checkpoint=False):
    row=store.get(job,'image_set_reviews',review_id)
    waiting=store.get(job,'waiting','current',{})
    info=store.job(job)
    reason=review_reason(row) if row else 'image_set_review'
    if not row or digest(row['snapshot'])!=row['hash'] or waiting.get('review_id')!=review_id or waiting.get('reason')!=reason or (
        not at_checkpoint and (info['status'],info['reason'])!=('waiting_input',reason)):
        raise AgentError('Task is not awaiting this image-set review')
    actions={'approve','changes','reject'}|({'continue'} if reason==BATCH_REVIEW else set())
    if not isinstance(decision,dict) or set(decision)-{'action','hash','slots','feedback','partial'} or decision.get('hash')!=row['hash'] or decision.get('action') not in actions:
        raise AgentError('Invalid or stale image-set decision')
    feedback=decision.get('feedback','')
    if not isinstance(feedback,str) or len(feedback)>10000:raise AgentError('Invalid image-set feedback')
    report=row['snapshot']['report'];ids={r['slot_id'] for r in report['ordered_outputs']}
    plan=report.get('plan',{})
    missing=bool(plan.get('album_sha256') and any(slot['id'] not in ids for slot in plan['slots']))
    if 'partial' in decision and (decision['partial'] is not True or not missing or decision['action']!='approve'):
        raise AgentError('部分交付只适用于仍有待补图位的主图任务。')
    if missing and decision['action']=='approve' and not decision.get('partial'):
        raise AgentError('仍有待补图位，请明确确认部分交付。')
    slots=decision.get('slots')
    if decision['action']=='changes':
        if not isinstance(slots,dict) or not slots or set(slots)-ids or any(reason not in ('保真','美工排版','模特站位') for reason in slots.values()):
            raise AgentError('Choose generated slots and specify fidelity, layout or model placement as the reason')
    elif 'slots' in decision or decision['action']=='approve' and not ids:
        raise AgentError('Approval requires generated images; slot selection is for changes only')
    if store.get(job,'image_set_reports','current')!=report:raise AgentError('Image-set report was superseded')
    if decision['action']=='continue' and not at_checkpoint:
        forecast=batch_forecast(store,job,row)
        if not forecast['sufficient']:
            raise AgentError(f"剩余额度不足以生成{forecast['label']}：预计需要 {forecast['tokens']:,} token、{forecast['image_calls']} 次图片调用，"
                             f"剩余 {forecast['remaining']['tokens']:,} token、{forecast['remaining']['image_calls']} 次图片调用。"
                             "可以选择到此结束、返修或拒绝；系统不会自动追加额度。")
    skill=row['snapshot']['store_skill']
    if file_hash(Path(skill['archive']))!=skill['sha256']:raise AgentError('Reviewed store Skill changed')
    checked_report(store,job,report)
    return row


def commit_set_review(store,job,row,decision):
    prior=store.get(job,'image_set_verdicts',row['id'])
    if prior:
        if prior['decision']!=decision:raise AgentError('Conflicting repeated image-set verdict')
    else:
        validate_review_decision(store,job,row['id'],decision,at_checkpoint=True)
        prior={'review_id':row['id'],'decision':decision,'submitted_at':time.time(),'submitted_by':'local_operator'}
        store.check_owner()
        with store.transaction():
            store.db.execute('INSERT INTO records VALUES(?,?,?,?)',(job,'image_set_verdicts',row['id'],canonical(prior)))
    path=store.root/'jobs'/job/'image-set'/'reviews'/row['id']/'qa-verdict.json'
    if path.exists() and json.loads(path.read_bytes())!=prior:raise AgentError('Image-set verdict file changed')
    write_json(path,prior)


def export_set(store,job):
    report=store.get(job,'image_set_reports','current')
    if not report:raise AgentError('Finish the image-set checks before exporting')
    target=checked_report(store,job,report)
    v2=store.job(job)['config'].get('production_workflow_version')==2
    verdict=None
    if v2:
        reviews=[r for r in store.records(job,'image_set_reviews') if r['snapshot']['report']==report]
        if reviews:verdict=store.get(job,'image_set_verdicts',max(reviews,key=lambda r:r['snapshot']['revision'])['id'])
    accepted=bool(verdict and verdict['decision']['action']=='approve')
    from .skill_output_names import slot_filename
    files={'report.json':canonical(report).encode(),'target.png':Path(target['path']).read_bytes(),
        'overview.jpg':Path(report['overview']['sheet']['path']).read_bytes()}
    if verdict:files['qa-verdict.json']=canonical(verdict).encode()
    output_entries=[]
    for row in report['ordered_outputs']:
        name=f"{row['position']:02d}_{row['slot_id']}"
        if '/' in name or '\\' in name or '..' in name:raise AgentError('Unsafe image-set export name')
        result=store.get(job,'image_set_outputs',row['slot_id']);run=store.get(job,'generation_runs',result['run_id'])
        status='确定' if result['passed'] else '不确定'
        reasons=[] if result['passed'] else ['保真或风格检查未通过']
        if v2:
            reasons.extend(check['aspect']+'：'+check['status'] for check in report['evaluation']['checks'] if check['slot_id']==row['slot_id'] and check['status']!='match')
            if reasons:status='不确定'
            names=slot_filename(row['position'],result['slot']['title'],status,'待人工核对' if reasons else '')
            marked='images/'+names['marked'];clean='clean/'+names['clean']
            data=Path(row['path']).read_bytes()
            files[marked]=files[clean]=data
            output_entries.append({'slot_id':row['slot_id'],'file':marked,'clean_file':clean,'certainty':status,'reasons':reasons,'sha256':row['sha256']})
        else:files['images/'+name+'.png']=Path(row['path']).read_bytes()
        files['qa/'+name+'.json']=canonical(run).encode()
    if v2:
        for slot in report['plan']['slots']:
            if slot['blocked_reason']:
                relative='images/'+slot_filename(slot['position'],slot['title'],'跳过','依据不足')['marked']
                files[relative]=slot['blocked_reason'].encode()
                output_entries.append({'slot_id':slot['id'],'file':relative,'certainty':'跳过','reasons':[slot['blocked_reason']]})
    hashes={r['skill_hash'] for r in store.records(job,'image_set_outputs')}
    if len(hashes)>1:raise AgentError('Image-set export mixes fixed skill versions')
    skill_hash=next(iter(hashes),None)
    artifact=store.get(job,'skill_artifacts',skill_hash)
    if artifact:
        if v2:
            skill=store.get(job,'accepted_store_skill_exports',skill_hash) or store.get(job,'store_skill_exports',skill_hash)
            if skill and accepted:
                data=Path(skill['archive']).read_bytes()
                if hashlib.sha256(data).hexdigest()!=skill['sha256']:raise AgentError('Approved store Skill archive changed')
                files[skill['name']+'.skill']=data
        else:
            from .skills import load_skill
            loaded=load_skill(artifact);files['visual-style.skill']=Path(artifact['archive']).read_bytes();files['SKILL.md']=loaded['instructions'].encode()
    from .model_audit import reconcile
    files['usage.json']=canonical(reconcile(store,job)).encode()
    from .learning_forecast import forecast_report
    forecast=forecast_report(store,job)
    if forecast:files['forecast.json']=canonical(forecast).encode()
    files['README.md']=(f"# Python Agent 套图候选结果\n\n共 {len(report['ordered_outputs'])} 张，按 images 文件名顺序查看。\n\n自动检查：{'通过' if report['complete'] else '未全部通过'}；人工验收：{'通过' if accepted else '未通过' if verdict else '未进行'}。\n\n逐图检查见 qa，整套风格与顺序检查及图位替换记录见 report.json。未通过结果保留原样，不表示可直接发布。Token 与费用对账见 usage.json；分阶段预测与实际对比见 forecast.json（配置了预测时提供）。不以图片金额代替图片 Token。\n").encode()
    partial=bool(verdict and verdict['decision'].get('partial'))
    if partial:files['README.md']='部分交付，原图位与缺项见 report.json。\n\n'.encode()+files['README.md']
    manifest={'job':job,'skill_hash':skill_hash,'files':{n:hashlib.sha256(b).hexdigest() for n,b in sorted(files.items())},
              **({'partial':True} if partial else {})}
    if v2:manifest['outputs']=output_entries
    files['manifest.json']=canonical(manifest).encode()
    stream=BytesIO()
    with zipfile.ZipFile(stream,'w',zipfile.ZIP_DEFLATED) as archive:
        for name,data in sorted(files.items()):
            item=zipfile.ZipInfo(name,(2026,1,1,0,0,0));item.compress_type=zipfile.ZIP_DEFLATED;item.external_attr=0o100644<<16
            archive.writestr(item,data)
    sha=hashlib.sha256(stream.getvalue()).hexdigest();path=store.root/'jobs'/job/'image-set'/'deliveries'/sha/'image-set.zip'
    atomic_write(path,stream.getvalue())
    result={'path':str(path.resolve()),'sha256':sha,'output_count':len(report['ordered_outputs']),'all_auto_checks_passed':report['complete'],'human_accepted':accepted,
            **({'partial':True} if partial else {})}
    store.put(job,'image_set_deliveries',sha,result)
    return result
