"""Frozen single-template production and independent human style acceptance."""
from copy import deepcopy
from pathlib import Path

from PIL import Image

from .domain import AgentError,NeedsInput
from .storage import atomic_write,canonical,digest,file_hash

WEIGHTS={'composition':25,'model':20,'labels':20,'background':15,'lighting':10,'detail':10}


def template_reference(loaded,ident,root):
    frame=next((t for t in loaded.get('presentation',{}).get('templates',[]) if t['asset_id']==ident),None)
    if not frame or frame.get('coordinate_space')!='source_normalized' or not frame['garments']:
        raise AgentError('Select a full-frame garment template from this learning package')
    if frame.get('classification',{}).get('image_role') not in {'hero','worn','flatlay','detail'}:
        raise AgentError('Information/unknown frames are not product templates')
    row=next(r for r in loaded['learning_evidence']['visual_inputs'][frame['product_id']]['images'] if r['asset_id']==ident)
    path=(root/row['full_preview']).resolve()
    if not path.is_relative_to(root.resolve()) or file_hash(path)!=row['full_preview_sha256']:
        raise AgentError('Selected template pixels changed')
    return frame,{'id':ident,'path':str(path),'sha256':row['full_preview_sha256']}


def freeze_selection(store,job,value,loaded,root):
    allowed={'skill_hash','source_asset_id','strategy','mask','background','background_color','labels','base_stage','conditional_adaptation','include_model'}
    if not isinstance(value,dict) or set(value)-allowed:raise AgentError('Invalid production selection fields')
    previous=store.get(job,'production_selection','current')
    for key in ('conditional_adaptation','include_model'):
        if key in value and type(value[key]) is not bool:raise AgentError('Production choices must be explicit booleans')
    if value.get('skill_hash')!=loaded['sha256']:raise AgentError('Production selection uses a stale skill hash')
    strategy=value.get('strategy')
    if strategy not in {'reference_image','composite','label_repair','masked_edit','try_on'}:raise AgentError('Unknown production strategy')
    if strategy in {'masked_edit','try_on'}:raise NeedsInput('provider_capability','This backend has no verified mask/try-on contract; no request was sent')
    frame,reference=template_reference(loaded,value.get('source_asset_id'),root)
    if len(frame['garments'])!=1:raise AgentError('Current controlled production requires one garment per image')
    layout={k:deepcopy(frame[k]) for k in ('garments','models')}
    if value.get('include_model') is False:layout['models']=[]
    if strategy=='composite' and layout['models']:raise AgentError('A garment mask cannot create the model in this template')
    layout.update(source_asset_id=frame['asset_id'],labels=[],adaptations=[])
    labels=value.get('labels',[])
    if not isinstance(labels,list):raise AgentError('Labels must be explicit replacements')
    seen=set()
    for replacement in labels:
        if not isinstance(replacement,dict) or set(replacement)!={'index','text'} or type(replacement['index']) is not int or not 0<=replacement['index']<len(frame['labels']) or replacement['index'] in seen or not isinstance(replacement['text'],str) or not replacement['text'].strip() or len(replacement['text'])>300:
            raise AgentError('Invalid label replacement')
        seen.add(replacement['index']);label=deepcopy(frame['labels'][replacement['index']]);label.update(text=replacement['text'],legibility='readable');layout['labels'].append(label)
    if layout['labels']!=frame['labels']:
        layout['adaptations'].append('Replace only explicitly approved target copy; retain source label geometry and hierarchy')
    limited=bool(frame['labels'] and len(labels)!=len(frame['labels']) or frame['models'] and not layout['models'])
    if limited:
        if value.get('conditional_adaptation') is not True:raise AgentError('Omitted source labels/models require explicit conditional_adaptation')
        layout['adaptations'].append('User explicitly omitted source labels and/or model; limited style adaptation, not full-template fidelity')
    directory=store.root/'jobs'/job/'inputs'
    def frozen_image(field):
        source=Path(value[field]).resolve()
        with Image.open(source) as im:
            im.verify()
        dest=directory/(field+'-'+file_hash(source)+'.png');atomic_write(dest,source.read_bytes())
        return {'path':str(dest),'sha256':file_hash(dest)}
    target_hash=store.job(job)['request'].get('target_hash')
    if not target_hash:raise NeedsInput('target_input','Provide your own target before freezing a production plan')
    selection={'skill_hash':loaded['sha256'],'strategy':strategy,'reference':reference,'presentation':layout,'label_indices':[r['index'] for r in labels],'limited_adaptation':limited,'target_hash':target_hash}
    selection['template_classification']=deepcopy(frame['classification'])
    for field in ('mask','background'):
        if value.get(field):selection[field]=frozen_image(field)
        elif previous and strategy=='composite' and previous['strategy']=='composite' and field in previous:selection[field]=previous[field]
    if strategy=='composite' and 'mask' not in selection:raise NeedsInput('target_mask','Provide a source-sized grayscale foreground mask; automatic segmentation is not claimed')
    if strategy=='composite':
        from .composition import foreground
        foreground({'path':store.job(job)['request']['target']},selection['mask'])
    color=value.get('background_color','#edf0f3')
    from PIL import ImageColor
    try:ImageColor.getrgb(color)
    except (ValueError,TypeError) as error:raise AgentError('Invalid background color') from error
    if strategy=='composite' and frame['classification']['scene']!='plain_studio' and 'background' not in selection:
        raise NeedsInput('clean_background','This scene needs an explicit clean background image; a solid color cannot reproduce it')
    if strategy=='composite' and 'background' not in selection and 'background_color' not in value and not previous:
        raise NeedsInput('clean_background','Explicitly choose a background color; the source background was not automatically extracted')
    selection['background_color']=color
    font=store.job(job)['config'].get('label_font')
    if layout['labels']:
        if not font or not Path(font).is_file():raise NeedsInput('label_font','Configure a local label_font before submitting an image request')
        target=directory/('font-'+file_hash(Path(font))+Path(font).suffix);atomic_write(target,Path(font).read_bytes())
        selection['font']={'path':str(target),'sha256':file_hash(target)}
    if strategy=='label_repair':
        stage=value.get('base_stage');op=store.get(job,'image_operations',stage)
        if not op or op['status']!='succeeded' or op['payload'].get('loaded_hash')!=loaded['sha256'] or op['payload'].get('target_asset',{}).get('sha256')!=store.job(job)['request'].get('target_hash'):
            raise AgentError('Label repair needs this job’s successful original image operation')
        old=op['payload'].get('controlled_selection',{})
        if old.get('reference')!=reference or any(old.get('presentation',{}).get(k)!=layout[k] for k in ('garments','models')):
            raise AgentError('Label-only repair cannot change template, garment framing or model placement')
        selection['base_stage']=stage
    elif value.get('base_stage'):raise AgentError('Base reuse is only permitted for explicit label repair')
    if previous:
        compare={k:v for k,v in previous.items() if k not in {'revision','hash'}}
        if compare==selection:return previous
        if previous['skill_hash']==loaded['sha256'] and strategy!='label_repair':
            fixed=lambda r:{k:v for k,v in r.items() if k not in {'presentation','limited_adaptation','label_indices','font'}}
            only_labels=fixed(compare)==fixed(selection) and all(compare['presentation'][k]==layout[k] for k in ('source_asset_id','garments','models'))
            if not only_labels or strategy!='composite' and store.records(job,'image_operations'):
                raise AgentError('Production selection is frozen; use a new run for a different template')
        if previous['revision']>store.job(job)['config']['max_local_repairs']:raise NeedsInput('repair_limit','Local repair limit reached; inspect the result before starting another controlled run')
    selection['revision']=previous['revision']+1 if previous else 1
    selection['hash']=digest(selection)
    store.put(job,'production_selection','current',selection)
    store.event(job,'production_selection','production_plan_frozen',{'hash':selection['hash'],'source_asset_id':reference['id'],'strategy':strategy})
    return selection


def verified_selection(store,job):
    selection=store.get(job,'production_selection','current')
    if not selection:raise NeedsInput('production_selection','Choose a template and production strategy before generation')
    if digest({k:v for k,v in selection.items() if k!='hash'})!=selection['hash']:raise AgentError('Frozen production selection changed')
    if store.job(job)['request'].get('target_hash')!=selection['target_hash']:raise AgentError('Frozen production target changed')
    for field in ('reference','mask','background','font'):
        asset=selection.get(field)
        if asset and file_hash(Path(asset['path']))!=asset['sha256']:raise AgentError('Frozen production asset changed')
    return selection


def production_prompt(selection,analysis,brief):
    layout=deepcopy(selection['presentation'])
    layout['labels']=[{'box':r['box'],'kind':r['kind']} for r in layout['labels']]
    return ('Create only the target product shown in the first image, using only the second image as the selected visual template. '
        'Match that single template’s camera viewpoint, background colors and scene geometry, lighting direction/softness, contrast, garment occupancy, negative space and specified model pose. '
        'Preserve target construction, color, markings and original open/closed state. Visible button counts are not total counts. '
        'Do not copy source clothing, brand identity, claims or text. Generate a clean base image WITHOUT text/labels; reserve their areas for code rendering. '
        'Target facts and uncertainty: '+canonical(analysis)+'\nUser brief: '+brief+'\nFrozen template classification: '+canonical(selection.get('template_classification',{}))+'\nFrozen layout (label areas stay empty for local rendering): '+canonical(layout))


def scorecard(selection):
    layout=selection['presentation'];weights=dict(WEIGHTS)
    if not layout['models']:weights.pop('model')
    if not layout['labels']:weights.pop('labels')
    return {'version':1,'weights':weights,'target':80,'minimum':70,'core_minimum':3,
            'limited_adaptation':selection['limited_adaptation'],'selection_hash':selection['hash']}


def human_assessment(card,value):
    if not isinstance(value,dict) or set(value)!={'ratings','product_verdict','note','conditional_acceptance'}:raise AgentError('Complete the independent style and product assessment')
    ratings=value['ratings'];weights=card['weights']
    if not isinstance(ratings,dict) or set(ratings)!=set(weights) or any(type(v) is not int or not 0<=v<=4 for v in ratings.values()):raise AgentError('Rate exactly the frozen applicable style dimensions from 0 to 4')
    if value['product_verdict'] not in {'pass','fail','uncertain'} or not isinstance(value['note'],str) or not value['note'].strip() or type(value['conditional_acceptance']) is not bool:raise AgentError('Product verdict, review note and explicit conditional choice are required')
    score=round(sum(weights[k]*ratings[k]/4 for k in weights)*100/sum(weights.values()),2)
    passed=score>=80 and min(ratings.values())>=3 and not card['limited_adaptation']
    conditional=score>=70 and not passed and value['conditional_acceptance']
    eligible=value['product_verdict']=='pass' and (passed or conditional)
    return {'score':score,'ratings':ratings,'product_verdict':value['product_verdict'],'note':value['note'],
            'status':'passed' if eligible and passed else 'conditional' if eligible else 'failed','eligible':eligible,
            'limited_adaptation':card['limited_adaptation'],'selection_hash':card['selection_hash'],'source':'explicit_human_review'}
