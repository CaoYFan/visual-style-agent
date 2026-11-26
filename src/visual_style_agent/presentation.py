"""Evidence-bound framing and label layout; all coordinates refer to the actual preview."""
import json

from .domain import AgentError, FrameBox, FramePresentation, PresentationPlan


VERSION=1
TOLERANCE=0.05


def validate_frames(frames,selection):
    parsed=[FramePresentation.model_validate(row).model_dump() for row in frames]
    expected={row['asset_id'] for row in selection['images']}
    ids=[row['asset_id'] for row in parsed]
    if len(ids)!=len(set(ids)) or set(ids)!=expected:
        raise AgentError('Presentation must cover every selected preview exactly once')
    for frame in parsed:
        if frame['classification'] is None:frame.pop('classification')
        if selection.get('view_version')==2 and 'classification' not in frame:
            raise AgentError('Full-frame presentation needs image-role and substyle classification')
        category=frame.get('classification')
        if category:
            if len(category['core'])!=len(set(category['core'])):
                raise AgentError('Core presentation dimensions must be unique')
            # A core dimension without visible evidence (e.g. model placement on a product-only image) is
            # not learnt as core: it is demoted, and the demotion stays visible in the frame's exceptions.
            for key,items in [('garment_scale','garments'),('model_placement','models'),('label_system','labels')]:
                if key in category['core'] and not frame[items] and not frame['uncertain']:
                    category['core']=[c for c in category['core'] if c!=key]
                    category['exceptions']=category['exceptions']+[f'{key} removed from core: no visible {items} in this image']
        if frame['frame_type'] in {'product','model'} and not frame['garments'] and not frame['uncertain']:
            raise AgentError('Visible product framing needs a garment box or explicit uncertainty')
        if frame['frame_type']=='model' and not frame['models'] and not frame['uncertain']:
            raise AgentError('Model frame needs placement or explicit uncertainty')
        if any(label['legibility']=='unreadable' and label['text'] is not None for label in frame['labels']):
            raise AgentError('Unreadable label content must remain unknown')
    return parsed


def metrics(box):
    return {'width_ratio':box['width'],'height_ratio':box['height'],
            'bounding_area_ratio':round(box['width']*box['height'],6),
            'center_x':round(box['x']+box['width']/2,6),'center_y':round(box['y']+box['height']/2,6)}


def compile_presentation(evidence):
    from .learning_refinement import effective_observations
    observations=effective_observations(evidence)
    templates=[]
    for observation in observations:
        if observation.get('presentation') is None:continue
        selection=evidence.get('visual_inputs',{}).get(observation['product_id'])
        if not selection:raise AgentError('Presentation needs frozen preview evidence')
        frames=validate_frames(observation['presentation'],selection)
        for frame in frames:
            source=next(r for r in selection['images'] if r['asset_id']==frame['asset_id'])
            templates.append(frame | {'product_id':observation['product_id'],'source_sha256':source['source_sha256'],
                'preview_sha256':source['preview_sha256'],'crop':source['crop'],'source_order':source['source_order'],
                'coordinate_space':'selected_preview_normalized','garment_metrics':[metrics(b) for b in frame['garments']]})
            if selection.get('view_version')==2:
                templates[-1].update(coordinate_space='source_normalized',source_size=source['source_size'],
                    full_preview_sha256=source['full_preview_sha256'])
    if not templates:return None
    result={'version':VERSION,'measurement':'estimated bounding boxes, not segmentation area','templates':templates}
    if any(t['coordinate_space']=='source_normalized' for t in templates):
        groups={}
        for t in templates:
            c=t.get('classification')
            if not c:continue
            key='/'.join(c[field] for field in ('image_role','scene','palette','rendering'))
            entry=groups.setdefault(key,{'id':key,'asset_ids':[],'product_ids':[]})
            entry['asset_ids'].append(t['asset_id'])
            entry['product_ids']=sorted(set(entry['product_ids'])|{t['product_id']})
        result.update(version=2,groups=[g|{'independent_products':len(g['product_ids'])} for _,g in sorted(groups.items())])
    return result


def map_box(box,source_size,crop,to_source=True):
    """Map a wholly-contained box without clipping or inventing off-crop content."""
    box=FrameBox.model_validate(box).model_dump();w,h=source_size;x0,y0,x1,y1=crop
    if not (0<=x0<x1<=w and 0<=y0<y1<=h):raise AgentError('Invalid source-to-crop mapping')
    if to_source:
        return {'x':(x0+box['x']*(x1-x0))/w,'y':(y0+box['y']*(y1-y0))/h,
                'width':box['width']*(x1-x0)/w,'height':box['height']*(y1-y0)/h}
    result={'x':(box['x']*w-x0)/(x1-x0),'y':(box['y']*h-y0)/(y1-y0),
            'width':box['width']*w/(x1-x0),'height':box['height']*h/(y1-y0)}
    if min(result['x'],result['y']) < -1e-8 or result['x']+result['width']>1+1e-8 or result['y']+result['height']>1+1e-8:
        raise AgentError('Source box extends beyond the detail crop; no invertible mapping')
    return {key:max(0,value) for key,value in result.items()}


def validate_plan(value,templates,label_content):
    if value is None:raise AgentError('Generation plan must explicitly bind learned presentation')
    plan=PresentationPlan.model_validate(value).model_dump()
    source=next((r for r in templates['templates'] if r['asset_id']==plan['source_asset_id']),None)
    if not source or not source['garments']:raise AgentError('Plan needs a visible garment template from the loaded package')
    if source.get('classification',{}).get('image_role') in {'infographic','care','navigation','other','unknown'}:
        raise AgentError('Information or unknown frame cannot serve as a product presentation template')
    # Adaptations are visible in the plan, never silently average incompatible frames.
    if (plan['garments']!=source['garments'] or plan['models']!=source['models']) and not any(t.strip() for t in plan['adaptations']):
        raise AgentError('Changed garment occupancy or model placement requires an explicit adaptation')
    for label in plan['labels']:
        if not label['text'] or label['text'] not in label_content:
            raise AgentError('Output labels require exact user-provided label_content; source claims are not authorization')
    if set(label_content)!={label['text'] for label in plan['labels']}:
        raise AgentError('Presentation plan omitted user-provided label_content')
    if plan['labels']!=source['labels'] and source['labels'] and not any(t.strip() for t in plan['adaptations']):
        raise AgentError('Omitting or adapting source labels requires an explicit reason')
    return plan


def bind_prompt(plan):
    if not plan.get('presentation'):return plan
    layout=plan['presentation']
    # The image tool receives explicit numbers even if the model's prose omitted them.
    directive={'coordinates':'relative to output canvas, origin top-left, all values 0..1',
        'source_asset_id':layout['source_asset_id'],'garments':layout['garments'],
        'garment_metrics':[metrics(b) for b in layout['garments']],
        'models':layout['models'],'labels':layout['labels'],'tolerance':TOLERANCE,
        'policy':'Keep target construction; match specified framing and model placement. Render only listed user-approved label text. If labels is empty, no label panels or text overlays. Never copy source logos, prices or claims.'}
    return plan | {'prompt':plan['prompt']+'\nPRESENTATION REQUIREMENTS: '+json.dumps(directive,ensure_ascii=False,separators=(',',':'))}


def geometry_findings(plan,frames,contract):
    if not plan.get('presentation'):return []
    if frames is None:raise AgentError('Presentation QA must measure every output from actual pixels')
    parsed=[FramePresentation.model_validate(r).model_dump() for r in frames]
    output_ids={v['asset_id']:v['output_index'] for v in contract['views'] if v['role']=='output' and v['view']=='full'}
    ids=[r['asset_id'] for r in parsed]
    if len(ids)!=len(set(ids)) or set(ids)!=set(output_ids):raise AgentError('Presentation QA cites unknown or missing outputs')
    expected=plan['presentation'];findings=[]
    def finding(index,message,uncertain=False):
        findings.append({'category':'layout','severity':'warning' if uncertain else 'error','message':message,
            'repair':'按冻结 presentation 的占比、坐标、人物姿态和标签布局返修；未知项需人工确认。','rule_id':None,'output_index':index})
    for frame in parsed:
        index=output_ids[frame['asset_id']]
        if frame['uncertain']:finding(index,'布局测量不确定：'+'; '.join(frame['uncertain']),True)
        for group in ('garments','models','labels'):
            actual=frame[group];wanted=expected[group]
            if len(actual)!=len(wanted):
                finding(index,f'{group} count differs: planned {len(wanted)}, observed {len(actual)}');continue
            for number,(a,b) in enumerate(zip(actual,wanted,strict=True)):
                ab=a if group=='garments' else a['box'];bb=b if group=='garments' else b['box']
                if any(abs(ab[k]-bb[k])>TOLERANCE+1e-9 for k in ('x','y','width','height')):
                    finding(index,f'{group}[{number}] framing differs from planned box by more than {TOLERANCE}')
                if group=='models' and b['facing']!='unknown' and a['facing']!=b['facing']:
                    finding(index,f'models[{number}] facing differs',a['facing']=='unknown')
                if group=='labels':
                    if a['legibility']!='readable':finding(index,f'labels[{number}] text cannot be verified',True)
                    elif a['text']!=b['text']:finding(index,f'labels[{number}] text differs from user-approved content')
                    for key in ('alignment','hierarchy','font_weight','font_style'):
                        expected_value=b.get(key,'unknown');actual_value=a.get(key,'unknown')
                        if expected_value!='unknown' and actual_value!=expected_value:
                            finding(index,f'labels[{number}] {key} differs',actual_value=='unknown')
                    if b['font_height_ratio'] is not None:
                        if a['font_height_ratio'] is None:finding(index,f'labels[{number}] font size is unknown',True)
                        elif abs(a['font_height_ratio']-b['font_height_ratio'])>0.02:finding(index,f'labels[{number}] font size differs')
    return findings
