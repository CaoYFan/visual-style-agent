"""Full-album evidence, visual observations and deterministic display blueprints."""
from collections import Counter
from io import BytesIO
import json
import re
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont, ImageOps

from .domain import AgentError, CollectionObservation,CollectionStructure,PaletteObservation
from .storage import atomic_write, canonical,digest, file_hash, write_json


VERSION = 1


def freeze_collection(product, *, replay=None):
    """File deduplication never removes a page occurrence. Legacy gaps stay explicit."""
    primary=Path(product['asset']).resolve()
    source=primary.with_suffix('.source.json')
    if not source.is_file():raise AgentError('Full collection source manifest is required')
    data=json.loads(source.read_text());root=source.parent
    if (data.get('collection_status')!='complete' or data.get('media_scope','full')!='full'
        or any(data.get(k)!=product[k] for k in ('brand','category','source_url'))
        or data.get('missing_media') or data.get('truncated_media') or data.get('missing_modules')
        or data.get('unresolved_detail_images')):
        raise AgentError('Full collection is incomplete or has different identity')
    assets=[];by_url={};by_hash={}
    for number,row in enumerate(data.get('gallery',[]),1):
        path=Path(row['path']).resolve()
        if not path.is_relative_to(root) or not path.is_file() or file_hash(path)!=row['sha256']:
            raise AgentError('Collection asset changed or escaped its dataset')
        with Image.open(path) as image:
            size=list(image.size)
        if [row['width'],row['height']]!=size:raise AgentError('Collection dimensions differ')
        ident=f"{product['id']}@{number}"
        asset={'asset_id':ident,'sha256':row['sha256'],'path':str(path),'size':size,'source_role':row['role']}
        assets.append(asset);by_url[row['source_url']]=ident;by_hash[row['sha256']]=ident
    if not assets or assets[0]['sha256']!=product['sha256']:
        raise AgentError('Collection primary image differs')
    for row in data.get('duplicate_sources',[]):
        if row['sha256'] not in by_hash:raise AgentError('Duplicate source has no original asset')
        by_url[row['source_url']]=by_hash[row['sha256']]
    inputs=[{'path':str(source),'sha256':file_hash(source)}]
    issues=[];occurrences=data.get('media_occurrences')
    basis='saved_dom' if data.get('source_kind')=='manual_saved_page' and occurrences and all(r.get('order_evidence')=='saved_dom' for r in occurrences) else 'recorded_occurrences'
    if data.get('source_kind')=='manual_saved_page' and occurrences and all(r.get('order_evidence')=='saved_dom_generic' for r in occurrences):
        basis='saved_dom_generic'
    if replay is not None:
        if occurrences is not None:raise AgentError('Recorded collection order already exists')
        occurrences=replay['occurrences']
        inputs.append(replay['receipt'])
        basis='replayed_dom'
    if occurrences is None:
        capture=primary.with_suffix('.capture.json')
        if capture.is_file():
            if file_hash(capture)!=data['page_sha256']:raise AgentError('Collection capture hash differs')
            info=json.loads(capture.read_text()).get('product',{})
            if info.get('source_url')!=product['source_url']:raise AgentError('Collection capture identity differs')
            occurrences=[{'source_order':i+1,'source_url':r['url'],'role':r['role'],
                'order_evidence':'legacy_normalized_capture'} for i,r in enumerate(info.get('images',[]))]
            inputs.append({'path':str(capture),'sha256':file_hash(capture)})
            basis='legacy_normalized_capture'
            issues.append('Historical capture preserves normalized image order; DOM repetitions discarded before capture cannot be recovered.')
        else:
            occurrences=[{'source_order':i+1,'source_url':r['source_url'],'role':r['role'],
                'order_evidence':'legacy_gallery_only'} for i,r in enumerate(data['gallery'])]
            basis='legacy_gallery_only'
            issues.append('Only deduplicated gallery order exists; original display repetitions are unknown.')
            if data.get('duplicate_sources'):issues.append('Duplicate display positions are unavailable.')
    rows=[]
    for number,row in enumerate(occurrences,1):
        if row['source_order']!=number or row['source_url'] not in by_url:
            raise AgentError('Occurrence order or source asset is unresolved')
        rows.append({'occurrence_id':f"{product['id']}#{number}",'order':number,
            'asset_id':by_url[row['source_url']],'source_role':row['role'],
            'source_url':row['source_url'],'order_evidence':row.get('order_evidence','capture_input')})
    if {r['asset_id'] for r in rows}!={r['asset_id'] for r in assets}:
        raise AgentError('Occurrences must cover every collected asset')
    if any(r['order_evidence']=='network_fallback' for r in rows):
        issues.append('Network-only media has no confirmed DOM display position.')
    if data.get('excluded_by_image_cap') or data.get('dom_image_limit_reached'):
        issues.append('Collection was intentionally capped; later page images are not included in this snapshot.')
    snapshot={'version':VERSION,'product':{k:product[k] for k in ('id','source_url','brand','category','is_mock')},
        'inputs':inputs,'assets':assets,'occurrences':rows,'order_basis':basis,'uncertain':issues,
        'color_option_coverage':'unknown: observed colors are not a verified sale SKC list'}
    return snapshot|{'sha256':digest(snapshot)}


def verify_snapshot(snapshot):
    if snapshot.get('version')!=VERSION or digest({k:v for k,v in snapshot.items() if k!='sha256'})!=snapshot.get('sha256'):
        raise AgentError('Collection snapshot changed')
    root=Path(snapshot['inputs'][0]['path']).resolve().parent
    for row in snapshot['inputs']+snapshot['assets']:
        path=Path(row['path']).resolve()
        if not path.is_relative_to(root) or not path.is_file() or file_hash(path)!=row['sha256']:
            raise AgentError('Frozen collection evidence changed or escaped its dataset')


def visual_batch(snapshot,assets,directory,*,preview_size=(512,768),detail_asset_ids=()):
    """Contact sheets retain the entire image. They never imply extra source images."""
    verify_snapshot(snapshot)
    if not assets or len(assets)>24:raise AgentError('Collection batch requires one to twenty-four assets')
    if (len(preview_size)!=2 or any(type(v) is not int or v<128 for v in preview_size)
        or preview_size[0]>1024 or preview_size[1]>1024):raise AgentError('Invalid source preview dimensions')
    width,height,columns=160,200,4
    sheet=Image.new('RGB',(width*columns,height*((len(assets)+columns-1)//columns)), '#eeeeee')
    draw=ImageDraw.Draw(sheet);font=ImageFont.load_default(size=16)
    frames=[];previews=[];crops=[]
    if not set(detail_asset_ids)<={a['asset_id'] for a in assets}:raise AgentError('Detail view references a foreign source')
    for index,asset in enumerate(assets):
        x=(index%columns)*width;y=(index//columns)*height
        with Image.open(asset['path']) as image:
            # Divider strips (e.g. 1000x2) would round to a zero-height tile.
            ratio=min((width-12)/image.width,(height-35)/image.height)
            preview=image.convert('RGB').resize((max(1,round(image.width*ratio)),max(1,round(image.height*ratio))))
            sheet.paste(preview,(x+(width-preview.width)//2,y+30+(height-35-preview.height)//2))
        draw.text((x+6,y+5),asset['asset_id'],fill='black',font=font)
        frames.append({'asset_id':asset['asset_id'],'source_sha256':asset['sha256'],
            'source_role':asset['source_role'],'tile':[x,y,x+width,y+height],'source_size':asset['size']})
        with Image.open(asset['path']) as image:
            original=ImageOps.contain(image.convert('RGB'),preview_size)
            # Vision providers reject sides under ~10px; centre thin strips on white instead of distorting them.
            # UNVERIFIED against the live provider: the 32px floor is an assumption, not a documented limit.
            padded=min(original.size)<32
            if padded:
                canvas=Image.new('RGB',(max(original.width,32),max(original.height,32)),'white')
                canvas.paste(original,((canvas.width-original.width)//2,(canvas.height-original.height)//2));original=canvas
            data=BytesIO();original.save(data,format='JPEG',quality=90)
        name=digest({'source_sha256':asset['sha256'],'preview_version':3,'max_size':list(preview_size)}|({'min_side':32} if padded else {}))+'.jpg'
        path=Path(directory)/name;atomic_write(path,data.getvalue())
        previews.append({'asset_id':asset['asset_id'],'path':str(path.resolve()),
            'sha256':file_hash(path),'source_sha256':asset['sha256']})
        if asset['asset_id'] in detail_asset_ids:
            with Image.open(asset['path']) as source:
                source=source.convert('RGB');height=min(source.height,1024,int(source.width*1.5))
                if source.height>height:
                    for top in sorted({0,max(0,(source.height-height)//2),source.height-height}):
                        rect=[0,top,source.width,top+height]
                        data=BytesIO();ImageOps.contain(source.crop(rect),(1024,1024)).save(data,format='JPEG',quality=95)
                        path=Path(directory)/(digest({'source':asset['sha256'],'crop':rect,'version':1})+'.jpg')
                        atomic_write(path,data.getvalue())
                        crops.append({'asset_id':asset['asset_id'],'path':str(path.resolve()),'sha256':file_hash(path),
                            'source_sha256':asset['sha256'],'source_path':asset['path'],'crop':rect})
    reference=snapshot['assets'][0]
    anchor=next((p for p in previews if p['asset_id']==reference['asset_id']),None)
    if anchor is None:
        with Image.open(reference['path']) as source:
            data=BytesIO();ImageOps.contain(source.convert('RGB'),preview_size).save(data,format='JPEG',quality=90)
        path=Path(directory)/(digest({'source':reference['sha256'],'size':list(preview_size),'role':'identity'})+'.jpg')
        atomic_write(path,data.getvalue())
        anchor={'asset_id':reference['asset_id'],'path':str(path.resolve()),'sha256':file_hash(path),'source_sha256':reference['sha256']}
    buffer=BytesIO();sheet.save(buffer,format='JPEG',quality=90)
    sha=digest({'snapshot':snapshot['sha256'],'ids':[r['asset_id'] for r in assets],'preview_version':3})
    path=Path(directory)/(sha+'.jpg');atomic_write(path,buffer.getvalue())
    return {'snapshot_sha256':snapshot['sha256'],'product_id':snapshot['product']['id'],
        'frames':frames,'source_previews':previews,'product_reference':anchor,'product_identity':snapshot['product'],
        'contact_sheet':{'path':str(path.resolve()),'sha256':file_hash(path)},**({'source_crops':crops} if crops else {})}


def validate_collection_observation(value,payload):
    result=CollectionObservation.model_validate(value).model_dump()
    ids=[r['asset_id'] for r in result['frames']]
    expected={r['asset_id'] for r in payload['frames']};missing=result['missing_asset_ids']
    if (len(ids)!=len(set(ids)) or set(ids)-expected or len(missing)!=len(set(missing))
        or set(missing)!=expected-set(ids)):
        raise AgentError('Collection observation must cover every batch asset exactly once')
    for row in result['frames']:
        for key in ('colors','shared_colors'):
            if any(not c.strip() or c!=c.strip() for c in row[key]) or len(row[key])!=len(set(row[key])):
                raise AgentError('Collection colors need distinct nonempty names')
        if len(row['colors'])>1 and not row['arrangement'].strip():
            raise AgentError('Multi-color display needs an explicit color-position relationship')
        if row['detail_scope']=='shared_explicit':
            if len(row['shared_colors'])<2 or row['role'] not in {'detail','information','care'}:
                raise AgentError('Shared detail needs explicit evidence and at least two named colors')
        elif row['shared_colors']:
            raise AgentError('Unknown or color-specific details cannot assert shared applicability')
        if row['role']=='unknown' and not row['uncertain']:
            raise AgentError('Unknown image role requires an uncertainty explanation')
        if row['product_scope'] in {'other_product','non_product'} and row['colors']:
            raise AgentError('Non-target images cannot contribute target SKC colors')
        if row['is_color_card'] and (not row['colors'] or row['product_scope'] in {'other_product','non_product'}):
            raise AgentError('Color card needs visible target garment option evidence: '+row['asset_id']
                             +' (set is_color_card=false or list its visible target colors)')
        if row.get('presentation'):
            if row['presentation']['asset_id']!=row['asset_id']:
                raise AgentError('Carousel layout cites a different source image')
            for label in row['presentation']['labels']:label['text']=None
    return result


def verify_detail_view(view,frame):
    if view['source_sha256']!=frame['source_sha256'] or file_hash(Path(view['source_path']))!=view['source_sha256']:
        raise AgentError('Collection detail source changed')
    with Image.open(view['source_path']) as source:
        left,top,right,bottom=view['crop']
        if not (0<=left<right<=source.width and 0<=top<bottom<=source.height):raise AgentError('Collection detail crop escaped its source')
        data=BytesIO();ImageOps.contain(source.convert('RGB').crop(view['crop']),(1024,1024)).save(data,format='JPEG',quality=95)
    import hashlib
    if hashlib.sha256(data.getvalue()).hexdigest()!=view['sha256'] or file_hash(Path(view['path']))!=view['sha256']:
        raise AgentError('Collection detail preview changed')


def conservative_sharing(value,payload=None):
    """A first-pass model sharing claim is a candidate, never a verified product fact."""
    result=CollectionObservation.model_validate(value).model_dump()
    if payload is not None:
        reference=(payload.get('product_reference') or {}).get('asset_id')
        expected={r['asset_id'] for r in payload['frames']}
        if reference and reference not in expected:
            result['frames']=[f for f in result['frames'] if f['asset_id']!=reference]
        seen={f['asset_id'] for f in result['frames']}
        result['missing_asset_ids']=[r['asset_id'] for r in payload['frames'] if r['asset_id'] not in seen]
    for frame in result['frames']:
        if frame['multiple_variants'] is False and len(frame['colors'])>1:
            frame['uncertain'].append('候选颜色未对应多个独立颜色款主体：'+'、'.join(frame['colors']))
            frame['colors']=[]
        if len(frame['colors'])>1 and not frame['arrangement'].strip():
            frame['uncertain'].append('颜色候选无法区分同图多色或色相歧义：'+'、'.join(frame['colors']))
            frame['colors']=[]
        if frame['detail_scope']=='shared_explicit':
            frame['uncertain'].append('共用候选，尚未独立核对：'+frame['evidence'])
            frame['detail_scope']='unknown';frame['shared_colors']=[]
        elif frame['shared_colors']:
            frame['uncertain'].append('图位未确认跨颜色共用，未采纳的共用颜色：'+'、'.join(frame['shared_colors']))
            frame['shared_colors']=[]
    return result


def compile_collection(snapshot,observations):
    verify_snapshot(snapshot)
    frames={}
    for observation in observations:
        if observation['is_mock']!=snapshot['product']['is_mock']:raise AgentError('Collection provenance mismatch')
        for row in observation['frames']:
            ident=row['asset_id']
            if ident in frames:raise AgentError('Repeated collection observation')
            # Apply the same contract on cached/imported observations.
            checked=validate_collection_observation({'is_mock':observation['is_mock'],'frames':[row]}, {'frames':[{'asset_id':ident}]})
            frames[ident]=checked['frames'][0]
    expected={a['asset_id'] for a in snapshot['assets']}
    if set(frames)-expected:raise AgentError('Observation references a foreign collection asset')
    frames={a['asset_id']:frames[a['asset_id']] for a in snapshot['assets'] if a['asset_id'] in frames}
    missing=sorted(expected-set(frames))
    sequence=[];roles=Counter();colors={};shared=[];multi=[];unknown=[];runs=[]
    for occurrence in snapshot['occurrences']:
        frame=frames.get(occurrence['asset_id'])
        if frame is None:continue
        role='platform_notice' if occurrence['source_role']=='notice' else frame['role']
        item=occurrence|{'role':role,'colors':frame['colors'],'scene':frame['scene']}
        sequence.append(item);roles[role]+=1
        if not runs or (runs[-1]['role'],runs[-1]['scene'])!=(role,frame['scene']):
            runs.append({'role':role,'scene':frame['scene'],'occurrence_ids':[]})
        runs[-1]['occurrence_ids'].append(occurrence['occurrence_id'])
        for color in frame['colors']:
            colors.setdefault(color,[]).append(occurrence['occurrence_id'])
    visible_colors={c for f in frames.values() for c in f['colors']}
    for ident,frame in frames.items():
        if len(frame['colors'])>1 and frame.get('multiple_variants') is not False:
            multi.append({'asset_id':ident,'colors':frame['colors'],'arrangement':frame['arrangement'],'evidence':frame['evidence']})
        if frame['detail_scope']=='shared_explicit':
            if not set(frame['shared_colors'])<=visible_colors:
                raise AgentError('Shared detail names colors without visible collection evidence')
            shared.append({'asset_id':ident,'colors':frame['shared_colors'],'evidence':frame['evidence']})
        if frame['uncertain'] or frame['detail_scope']=='unknown' and frame['role'] in {'detail','information','care'}:
            unknown.append({'asset_id':ident,'issues':frame['uncertain'],
                'detail_scope':frame['detail_scope']})
    total=len(snapshot['occurrences']);notices=sum(r['source_role']=='notice' for r in snapshot['occurrences'])
    scope_counts=Counter(frames[r['asset_id']].get('product_scope','unknown') for r in snapshot['occurrences'] if r['asset_id'] in frames)
    design={'version':VERSION,'snapshot_sha256':snapshot['sha256'],'product':snapshot['product'],
        'is_mock':snapshot['product']['is_mock'],'status':'needs_review' if missing or unknown or snapshot['uncertain'] else 'ready_for_review',
        'counts':{'unique_files':len(snapshot['assets']),'display_occurrences':total,
            'product_occurrences':total-notices,'platform_notice_occurrences':notices,
            'observed_assets':len(frames),'detail_regions':None,'planned_outputs':None},
        'role_counts':dict(roles),'role_proportions':{r:round(n/len(sequence),4) for r,n in roles.items()} if sequence else {},
        'product_scope_counts':dict(scope_counts),
        'sequence':sequence,'design_runs':runs,'color_appearances':colors,'multi_color_frames':multi,
        'shared_details':shared,'frames':list(frames.values()),'missing_asset_ids':missing,
        'uncertain':snapshot['uncertain'],'unresolved_relations':unknown,
        'color_option_coverage':snapshot['color_option_coverage'],
        'boundaries':['Observed colors do not prove the complete sale SKC list.',
            'Several colors in a picture do not prove a detail applies to all colors.',
            'Long-image regions and requested output count require separate evidence/planning.']}
    return design|{'sha256':digest(design)}


def distill_collection(store,job,product,model,*,batch_size=4,analysis_id=None):
    if type(batch_size) is not int or not 1<=batch_size<=24:raise AgentError('Invalid collection batch size')
    optimization=store.job(job)['config'].get('learning_optimization')
    if optimization:
        from .domain import AgentConfig
        from .learning_optimization import assert_training_isolation
        config=AgentConfig.model_validate(store.job(job)['config'])
        assert_training_isolation(config,product)
        source=Path(product['asset']).with_suffix('.source.json')
        if source.is_file():assert_training_isolation(config,json.loads(source.read_text()))
    snapshot=freeze_collection(product)
    store.put(job,'collection_snapshots',snapshot['sha256'],snapshot)
    if analysis_id is not None and not re.fullmatch(r'[A-Za-z0-9_-]{1,64}',analysis_id):raise AgentError('Invalid collection analysis ID')
    design_kind='collection_analysis_designs' if analysis_id else 'collection_designs'
    observation_kind='collection_analysis_observations' if analysis_id else 'collection_observations'
    record_key=(analysis_id+':' if analysis_id else '')+snapshot['sha256']
    existing=store.get(job,design_kind,record_key)
    if existing and existing.get('qualification'):
        verify_collection_qualification(store,job,existing)
        return existing
    if existing and existing.get('review'):
        if digest({k:v for k,v in existing.items() if k!='sha256'})!=existing['sha256']:
            raise AgentError('Reviewed collection blueprint changed')
        receipt=store.get(job,'collection_reviews',existing['review']['review_sha256'])
        if not receipt or receipt['result_sha256']!=existing['sha256']:raise AgentError('Collection review receipt differs')
        return existing
    if existing and existing.get('refinement'):
        from .collection_refinement import verify_refinement
        return verify_refinement(store,job,existing)
    directory=store.root/'jobs'/job/'collection-design'/snapshot['sha256']
    if analysis_id:directory=directory/'analyses'/analysis_id
    directory.mkdir(parents=True,exist_ok=True)
    write_json(directory/'snapshot.json',snapshot)
    observations=[];seen=set();attempts=Counter()
    for saved in store.records(job,observation_kind):
        if saved['snapshot_sha256']!=snapshot['sha256'] or saved.get('analysis_id')!=analysis_id:continue
        result=validate_collection_observation(saved['result'],saved['payload'])
        ids={r['asset_id'] for r in result['frames']}
        if ids&seen:raise AgentError('Overlapping persisted collection observations')
        observations.append(result);seen.update(ids)
        attempts.update(r['asset_id'] for r in saved['payload']['frames'])
    while len(seen)<len(snapshot['assets']):
        store.check_cancel(job)
        assets=[r for r in snapshot['assets'] if r['asset_id'] not in seen][:batch_size]
        if any(attempts[a['asset_id']]>=2 for a in assets):
            from .domain import NeedsInput
            raise NeedsInput('collection_visual_coverage','Some album images were omitted twice; partial coverage is saved for review')
        payload=visual_batch(snapshot,assets,directory/'previews')
        if store.job(job)['config'].get('collection_layout_evidence'):
            carousel={row['asset_id'] for row in snapshot['occurrences'] if row['source_role'] in {'main','gallery'}}
            payload['carousel_layout_assets']=[asset['asset_id'] for asset in assets if asset['asset_id'] in carousel]
        optimization=store.job(job)['config'].get('learning_optimization')
        if optimization:
            payload.pop('product_reference',None)
            payload['observation_policy']='Single source observation; uncertain target identity must remain unknown.'
        if analysis_id:payload['analysis_id']=analysis_id
        key='collection-v3-'+digest(payload)
        result=validate_collection_observation(model(key,'observe_collection',payload),payload)
        if result['is_mock']!=product['is_mock']:raise AgentError('Collection observation provenance mismatch')
        observations.append(result)
        seen.update(r['asset_id'] for r in result['frames'])
        attempts.update(r['asset_id'] for r in payload['frames'])
        store.put(job,observation_kind,key,{'snapshot_sha256':snapshot['sha256'],'payload':payload,'result':result,**({'analysis_id':analysis_id} if analysis_id else {})})
        # Persist partial coverage too; interruption never presents an incomplete album as finished.
        design=compile_collection(snapshot,observations)
        write_json(directory/'blueprint.json',design)
        store.put(job,design_kind,record_key,design)
        store.event(job,key,'collection_coverage',{'product_id':product['id'],
            'observed':design['counts']['observed_assets'],'total':len(snapshot['assets'])})
    design=compile_collection(snapshot,observations)
    write_json(directory/'blueprint.json',design)
    store.put(job,design_kind,record_key,design)
    return design


def conservative_structure(value,design):
    """Models name semantic groups; Python owns every original occurrence position."""
    result=CollectionStructure.model_validate(value).model_dump()
    expected=[r['occurrence_id'] for r in design['sequence']];assigned={}
    for number,section in enumerate(result['sections']):
        for ident in section['occurrence_ids']:
            if ident not in expected or ident in assigned:raise AgentError('Structure assigns a foreign or repeated occurrence')
            assigned[ident]=(number,section)
    sections=[];last=None
    for ident in expected:
        number,section=assigned.get(ident,(-1,{'title':'待核对图位','scope':'unknown','colors':[],
            'reason':'模型未归类；原图位保留，不删图或改变顺序'}))
        if number==-1:result['uncertain'].append('章节未归类：'+ident)
        if not sections or last!=number:
            sections.append(section|{'occurrence_ids':[]})
        sections[-1]['occurrence_ids'].append(ident);last=number
    result['sections']=sections
    if design.get('palette'):
        by_occurrence={r['occurrence_id']:r for r in design['sequence']}
        for section in sections:
            visible=list(dict.fromkeys(c for ident in section['occurrence_ids'] for c in by_occurrence[ident]['colors']))
            if section['scope'] in {'color_specific','multi_color'}:
                section['colors']=visible
                section['scope']='color_specific' if len(visible)==1 else 'multi_color' if visible else 'unknown'
            else:section['colors']=[]
        main=design['frames'][0]['colors']
        result['color_roles']=[{'color':color,'role':'primary' if color in main else 'supporting',
            'evidence_asset_ids':[f['asset_id'] for f in design['frames'] if color in f['colors']],
            'reason':'颜色及证据由实际色卡和逐图匹配计算；主图出现色为主视觉色'} for color in design['color_appearances']]
        result['variant_groups']=design['palette']['variants']
    elif result['variant_groups']:
        observed=set(design['color_appearances'])
        cards={f['asset_id']:set(f['colors']) for f in design['frames'] if f.get('is_color_card')}
        for group in result['variant_groups']:
            refs=group['color_card_asset_ids']
            name=group['color']
            extras=[alias for alias in group['aliases'] if alias not in observed]
            if (extras and [a for a in group['aliases'] if a in observed]==[name] and refs
                    and all(name in cards.get(ref,()) for ref in refs)):
                result['uncertain'].append('色卡已确认'+name+'，其余别名待核对：'+'、'.join(extras))
                group['aliases']=[name]
                group['reason']='引用的已观察色卡包含'+name
    # This node can infer layout reuse, not prove cross-color product facts.
    # Retain its original claims in the paid receipt, not as accepted assertions.
    modules=[];sequence={r['occurrence_id']:r for r in design['sequence']}
    for module in result['shared_modules']:
        if not set(module['occurrence_ids'])<=sequence.keys():raise AgentError('Shared presentation references a foreign occurrence')
        kept=[ident for ident in module['occurrence_ids'] if sequence[ident]['role']!='platform_notice']
        if kept!=module['occurrence_ids']:result['uncertain'].append('共用候选中的平台说明已排除')
        if not any(sequence[ident]['role'] in {'detail','information','care'} for ident in kept):
            result['uncertain'].append('共用候选缺少详情或信息图证据，未采纳')
            continue
        module['occurrence_ids']=kept
        module['colors']=[]
        module['sample_color']=None
        module['reason']='图册中的共用展示组织候选；仅复用版式，颜色适用范围及商品属性仍需核验。'
        modules.append(module)
    result['shared_modules']=modules
    return result


def color_label_name(value):
    value=re.split(r'[|｜/／]',value,1)[0].strip()
    return re.sub(r'[A-Za-z]?\d{2,}$','',value).strip()


def uncertain_color_match(colors,notes,groups):
    if not colors:return False
    text=' '.join(notes)
    if any(w in text for w in ['不强制匹配','保留不确定性','无法唯一匹配','无法确认具体色','无法确定具体色']):return True
    alternatives={g['color'] for g in groups if g['color'] in text or color_label_name(g['color']) in text}
    return len(alternatives)>1 and any(w in text for w in ['可能','相似','无法','不确定'])


def validate_palette(value,payload):
    result=PaletteObservation.model_validate(value).model_dump()
    expected={f['asset_id'] for f in payload['frames']}
    reference=(payload.get('product_reference') or {}).get('asset_id')
    if reference and reference not in expected:
        result['frames']=[f for f in result['frames'] if f['asset_id']!=reference]
    ids=[f['asset_id'] for f in result['frames']]
    if len(ids)!=len(set(ids)) or set(ids)!=expected:raise AgentError('Palette must classify every supplied candidate exactly once')
    cards={f['asset_id']:f for f in result['frames'] if f['is_color_card'] and f['belongs_to_target']=='yes'}
    for frame in result['frames']:
        if frame['asset_id'] not in cards and frame['colors']:raise AgentError('Non-card or non-target images cannot assert SKU options')
        if len(frame['colors'])!=len(set(frame['colors'])):raise AgentError('Palette repeats a written color option')
        if len(frame['colors'])>1 and not frame['arrangement'].strip():raise AgentError('Color options need their visible positions')
    names=set();alias_counts=Counter(a for g in result['variants'] for a in set(g['aliases']))
    for group in result['variants']:
        if group['color'] in names or not set(group['color_card_asset_ids'])<=cards.keys():raise AgentError('Palette variant has duplicate name or unverified card')
        names.add(group['color'])
        visible={c for i in group['color_card_asset_ids'] for c in cards[i]['colors']}
        if group['color'] not in visible:
            matches=[c for c in visible if color_label_name(c)==group['color']]
            if len(matches)!=1:raise AgentError('SKU name must be visibly transcribed on a cited card without ambiguous code removal')
            group['aliases'].extend(c for c in matches if c not in group['aliases'])
        group['aliases']=[a for a in group['aliases'] if alias_counts.get(a,1)==1]
        if group['color'] not in group['aliases']:group['aliases'].append(group['color'])
    ambiguous=sorted(a for a,n in alias_counts.items() if n>1)
    if ambiguous:result['uncertain'].append('通用色名同时对应多个独立色款，未强行归并：'+'、'.join(ambiguous))
    safe_aliases=canonical_color_map(result['variants'],[])
    for group in result['variants']:
        group['aliases']=[a for a in group['aliases'] if safe_aliases.get(a)==group['color']]
    for frame in result['frames']:
        if frame['belongs_to_target']!='yes' and frame['matched_variants']:
            frame['uncertain'].append('未明确属于目标商品，颜色候选未采纳：'+'、'.join(frame['matched_variants']))
            frame['matched_variants']=[]
        resolved=[]
        for name in frame['matched_variants']:
            options=[g['color'] for g in result['variants'] if name==g['color']]
            if not options:options=[g['color'] for g in result['variants'] if name in g['aliases']]
            if not options:options=[g['color'] for g in result['variants'] if color_label_name(name)==color_label_name(g['color'])]
            if len(options)!=1:raise AgentError('Photo match invents or ambiguously names a variant not shown on a true color card')
            if options[0] not in resolved:resolved.append(options[0])
        frame['matched_variants']=resolved
        if uncertain_color_match(resolved,frame['uncertain'],result['variants']):
            frame['uncertain'].append('颜色候选尚未确证，未计入分色分配：'+'、'.join(resolved))
            frame['matched_variants']=[]
        if len(resolved)>1 and not frame['arrangement'].strip():raise AgentError('Multi-variant photo match needs visible color positions')
    return result


def color_family(name):
    """A lexical alias aid, never a reason to merge two labeled color options."""
    for family,words in [('black',['黑']),('blue',['蓝']),('pink',['粉']),('green',['绿']),
        ('brown',['棕','咖','褐']),('light_neutral',['白','卡其','米色','燕麦','奶油','象牙','杏']),('gray',['灰','银'])]:
        if any(w in name for w in words):return family
    return None


def canonical_color_map(groups,observed):
    mapping={a:g['color'] for g in groups for a in g['aliases']}
    families={}
    for group in groups:
        family=color_family(group['color'])
        if family:families.setdefault(family,[]).append(group['color'])
    label_names={}
    for group in groups:label_names.setdefault(color_label_name(group['color']),[]).append(group['color'])
    for name,values in label_names.items():
        if len(values)==1:mapping.setdefault(name,values[0])
    generic={'粉','粉色','浅粉','浅粉色','蓝','蓝色','浅蓝','浅蓝色','黑','黑色','白','白色','米白','米白色',
        '灰','灰色','银色','棕','棕色','咖啡色','绿','绿色','军绿','军绿色','卡其','卡其色'}
    names={g['color'] for g in groups}
    for alias in list(mapping):
        if alias in generic and alias not in names and len(families.get(color_family(alias),[]))>1:mapping.pop(alias)
    for name in observed:
        if name not in mapping and len(families.get(color_family(name),[]))==1:
            mapping[name]=families[color_family(name)][0]
    return mapping


def validate_collection_structure(value,design):
    result=CollectionStructure.model_validate(value).model_dump()
    expected=[r['occurrence_id'] for r in design['sequence']]
    if [i for s in result['sections'] for i in s['occurrence_ids']]!=expected:
        raise AgentError('Album sections must cover the full occurrence sequence exactly once in original order')
    colors=set(design['color_appearances']);assets={f['asset_id']:f for f in design['frames']}
    roles=[r['color'] for r in result['color_roles']]
    if len(roles)!=len(set(roles)) or set(roles)!=colors:raise AgentError('Color roles must cover every observed color exactly once')
    for section in result['sections']:
        if not set(section['colors'])<=colors:raise AgentError('Section invents a color')
        if section['scope']=='color_specific' and len(section['colors'])!=1:raise AgentError('Color-specific section needs one color')
    for role in result['color_roles']:
        if not set(role['evidence_asset_ids'])<=assets.keys() or not any(role['color'] in assets[i]['colors'] for i in role['evidence_asset_ids']):
            valid=[i for i,f in assets.items() if role['color'] in f['colors']]
            raise AgentError(('Color role has no matching actual image evidence: '+role['color']
                              +'; foreign ids: '+', '.join(sorted(set(role['evidence_asset_ids'])-assets.keys()))
                              +'; valid evidence_asset_ids for this color: '+', '.join(valid))[:600])
    for module in result['shared_modules']:
        if not set(module['occurrence_ids'])<=set(expected) or not set(module['colors'])<=colors:
            raise AgentError('Shared presentation references unknown images or colors')
        if len(module['colors'])!=len(set(module['colors'])) or len(module['occurrence_ids'])!=len(set(module['occurrence_ids'])):
            raise AgentError('Shared presentation repeats colors or occurrences')
        linked=[next(r for r in design['sequence'] if r['occurrence_id']==ident) for ident in module['occurrence_ids']]
        if any(r['role']=='platform_notice' for r in linked) or not any(r['role'] in {'detail','information','care'} for r in linked):
            raise AgentError('Shared detail presentation needs a real detail/information/care module, not a model photo or platform notice')
        sample=module['sample_color']
        if sample is not None and (sample not in colors or not any(sample in assets[r['asset_id']]['colors'] for r in linked)):
            raise AgentError('Shared module sample color needs actual image evidence')
    aliases=set();names=set()
    for group in result['variant_groups']:
        if group['color'] in names or aliases&set(group['aliases']) or len(group['aliases'])!=len(set(group['aliases'])):
            raise AgentError('Canonical variant groups must not duplicate colors or aliases')
        allowed_aliases=colors|{a for g in design.get('palette',{}).get('variants',[]) for a in g['aliases']}
        if not set(group['aliases'])<=allowed_aliases or not set(group['color_card_asset_ids'])<=assets.keys():
            raise AgentError('Variant grouping invents colors or source cards')
        cards=[assets[i] for i in group['color_card_asset_ids']]
        if not all(f['is_color_card'] for f in cards) or not any(set(f['colors'])&set(group['aliases']) for f in cards):
            raise AgentError('Variant group needs a real observed color card')
        aliases.update(group['aliases']);names.add(group['color'])
    if result['is_mock']!=design['is_mock']:raise AgentError('Collection structure provenance mismatch')
    return result


def compile_variant_relationships(design):
    """Compute display allocation from actual card/photo observations, never a quota."""
    lookup={f['asset_id']:f for f in design['frames']}
    frames=[lookup[o['asset_id']]|{'occurrence_id':o['occurrence_id']} for o in design['sequence']]
    variants=[g['color'] for g in design.get('palette',{}).get('variants',[])]
    cards=[i for i,f in enumerate(frames) if f['is_color_card']]
    if not cards:return {'variants':variants,'model_zone':None,'model_files_by_variant':{},
        'representative_details':[],'uncertain':['未确认色卡，不能推断颜色分配']}
    after=max(cards);model_start=None;model_end=None
    # A same-color close-up between worn shots belongs to their display group;
    # its image role need not be "worn". Do not let it hide later color groups.
    insets={i for i in range(after+2,len(frames)-1) if design.get('variant_relationship_version')==2 and frames[i]['role']=='detail'
        and frames[i-1]['role']==frames[i+1]['role']=='worn'
        and len(frames[i]['colors'])==1 and frames[i]['colors']==frames[i-1]['colors']
        and frames[i].get('product_scope')!='other_product'
        and not any(w in frames[i]['evidence']+' '+frames[i]['arrangement'] for w in ['看细节','细节区标题'])}
    for i in range(after+1,len(frames)):
        f=frames[i];text=f['evidence']+' '+f['arrangement']
        if not f['colors'] and any(w in text for w in ['穿上身','直观感受效果','模特区标题','产品展示']):
            model_start=i+1;break
    if model_start is None:
        runs=[];i=after+1
        while i<len(frames):
            if frames[i]['role']!='worn' and i not in insets:i+=1;continue
            start=i
            while i<len(frames) and (frames[i]['role']=='worn' or i in insets):i+=1
            runs.append((i-start,-start))
        if runs:model_start=-max(runs)[1]
    if model_start is not None:
        for i in range(model_start,len(frames)):
            f=frames[i];text=f['evidence']+' '+f['arrangement']
            if (not f['colors'] and any(w in text for w in ['看细节','亮眼小巧思','细节拉满','细节区标题'])) or f['role'] in {'flatlay','detail','care','platform_notice'} and i not in insets:
                model_end=i;break
        if model_end is None:model_end=len(frames)
    assignments={v:[] for v in variants};displays={v:[] for v in variants};unresolved=[]
    if model_start is not None and model_end is not None:
        for index in range(model_start,model_end):
            frame=frames[index]
            if frame['role']=='worn' or index in insets:
                if not frame['colors']:unresolved.append(frame['asset_id'])
                for color in frame['colors']:
                    if color in assignments:
                        if frame['asset_id'] not in assignments[color]:assignments[color].append(frame['asset_id'])
                        displays[color].append(frame['occurrence_id'])
    details=[];i=model_end if model_end is not None else len(frames)
    while i<len(frames):
        start=i;frame=frames[i]
        if frame['role']!='flatlay' or len(frame['colors'])!=1:i+=1;continue
        color=frame['colors'][0];block=[]
        while (i<len(frames) and frames[i]['colors'] in ([color],[]) and frames[i]['role'] in {'flatlay','detail','worn'}
            and not frames[i]['is_color_card'] and frames[i].get('product_scope')!='other_product'):
            block.append(frames[i]);i+=1
        if len(block)>=2 and any(f['role']=='detail' for f in block):
            ids=list(dict.fromkeys(f['asset_id'] for f in block))
            details.append({'asset_ids':ids,'occurrence_ids':[f['occurrence_id'] for f in block],
                'sample_color':color,'file_count':len(ids),'display_count':len(block),
                'scope':'presentation_only','property_sharing_verified':False})
            unconfirmed=list(dict.fromkeys(f['asset_id'] for f in block if not f['colors']))
            if unconfirmed:details[-1]['unconfirmed_color_assets']=unconfirmed
        if i==start:i+=1
    result={'variants':variants,'color_card_asset_ids':list(dict.fromkeys(frames[i]['asset_id'] for i in cards)),
        'color_card_occurrences':[frames[i]['occurrence_id'] for i in cards],
        'model_zone':{'start_asset_id':frames[model_start]['asset_id'],'end_asset_id':frames[model_end-1]['asset_id'],
            'start_occurrence_id':frames[model_start]['occurrence_id'],'end_occurrence_id':frames[model_end-1]['occurrence_id']} if model_start is not None and model_end is not None else None,
        'model_files_by_variant':assignments,'model_display_occurrences_by_variant':displays,'representative_details':details,
        'uncertain':(['模特区边界尚未确认'] if model_start is None or model_end is None else [])+['模特图颜色尚未确认：'+i for i in unresolved]
            +(['主模特区尚未匹配到色卡选项：'+c for c,ids in assignments.items() if not ids] if model_start is not None and model_end is not None else [])}
    included=[frames[i]['asset_id'] for i in sorted(insets) if model_start is not None and model_start<=i<model_end]
    if included:result['model_zone_insets']=included
    return result


def organize_collection(store,job,design,model):
    if design.get('refinement'):
        from .collection_refinement import verify_refinement
        return verify_refinement(store,job,design)
    if design.get('qualification'):
        verify_collection_qualification(store,job,design)
        return design
    if design.get('review'):return design
    if design['missing_asset_ids']:raise AgentError('Observe the entire album before organizing sections')
    result=validate_collection_structure(model('collection-structure-v1-'+design['sha256'],
        'organize_collection',{'design':design}),design)
    updated={k:v for k,v in design.items() if k!='sha256'}
    updated['structure']=result
    updated['shared_presentation_modules']=result['shared_modules']
    if result['variant_groups']:updated['variants']=[g['color'] for g in result['variant_groups']]
    updated['property_sharing_verified']=False
    updated['sha256']=digest(updated)
    store.put(job,'collection_structures',design['sha256'],{'source_design_sha256':design['sha256'],'result':result})
    store.put(job,'collection_designs',design['snapshot_sha256'],updated)
    write_json(store.root/'jobs'/job/'collection-design'/design['snapshot_sha256']/'blueprint.json',updated)
    return updated


def verify_collection_qualification(store,job,design):
    if digest({k:v for k,v in design.items() if k!='sha256'})!=design['sha256']:
        raise AgentError('Qualified collection blueprint changed')
    receipt=store.get(job,'collection_qualifications',design['qualification']['receipt_sha256'])
    if not receipt or receipt['result_sha256']!=design['sha256'] or receipt['user_accepted']:
        raise AgentError('Collection qualification receipt differs')
    if (digest({k:v for k,v in receipt.items() if k!='result_sha256'})!=design['qualification']['receipt_sha256']
        or receipt['source_design_sha256']!=design['qualification']['source_design_sha256']):
        raise AgentError('Collection qualification audit changed')
    snapshot=store.get(job,'collection_snapshots',design['snapshot_sha256'])
    if not snapshot:raise AgentError('Collection qualification snapshot is missing')
    verify_snapshot(snapshot)
    for item in receipt['evidence']:
        if file_hash(Path(item['path']))!=item['sha256']:raise AgentError('Collection qualification evidence changed')


def qualify_collections(store,job,designs,*,checks,evidence):
    """Activate audited automatic candidates without accepting a skill or user review."""
    if set(checks)!={'counts','sequence','multi_color','shared_presentation'} or any(v is not True for v in checks.values()):
        raise AgentError('All four collection qualification checks must pass')
    if not evidence:raise AgentError('Collection qualification requires source audit evidence')
    for item in evidence:
        if file_hash(Path(item['path']))!=item['sha256']:raise AgentError('Collection qualification evidence changed')
    store.check_cancel(job)
    prepared=[];seen=set()
    for candidate in designs:
        sh=candidate['snapshot_sha256']
        if sh in seen:raise AgentError('Repeated collection qualification')
        seen.add(sh)
        if candidate.get('review') or candidate.get('revalidation',{}).get('reviewer_corrections_applied') is not False:
            raise AgentError('Qualification requires an independent automatic candidate')
        saved=store.get(job,'collection_revalidation_delivery',candidate['revalidation']['run_id']+':'+candidate['product']['id'])
        if saved!=candidate:raise AgentError('Automatic candidate differs from its saved run')
        if digest({k:v for k,v in candidate.items() if k!='sha256'})!=candidate['sha256']:
            raise AgentError('Automatic candidate hash differs')
        snapshot=store.get(job,'collection_snapshots',sh)
        if not snapshot:raise AgentError('Automatic candidate snapshot is missing')
        compiled=compile_collection(snapshot,[{'is_mock':candidate['is_mock'],'frames':candidate['frames']}])
        if compiled['missing_asset_ids'] or any(candidate[k]!=v for k,v in compiled.items() if k!='sha256'):
            raise AgentError('Automatic candidate differs from source sequence or observations')
        validate_collection_structure(candidate['structure'],candidate)
        if candidate['variant_relationships']!=compile_variant_relationships(candidate) or candidate['property_sharing_verified'] is not False:
            raise AgentError('Automatic candidate relationships differ')
        previous=store.get(job,'collection_designs',sh)
        if previous and previous.get('qualification',{}).get('source_design_sha256')==candidate['sha256']:
            verify_collection_qualification(store,job,previous)
            prepared.append((sh,previous,None));continue
        audit={'snapshot_sha256':sh,'source_design_sha256':candidate['sha256'],'checks':checks,'evidence':evidence,
            'previous_design_sha256':previous['sha256'] if previous else None,'user_accepted':False}
        key=digest(audit)
        result={k:v for k,v in candidate.items() if k!='sha256'}
        result['qualification']={'receipt_sha256':key,'source_design_sha256':candidate['sha256'],
            'scope':'counts_sequence_multi_color_shared_presentation','user_accepted':False}
        result['sha256']=digest(result)
        prepared.append((sh,result,audit|{'result_sha256':result['sha256']}))
    with store.transaction():
        for sh,result,receipt in prepared:
            if receipt is None:continue
            for kind,key,value in [('collection_qualifications',result['qualification']['receipt_sha256'],receipt),
                ('collection_designs',sh,result)]:
                store.db.execute('INSERT INTO records VALUES(?,?,?,?) ON CONFLICT(job,kind,key) DO UPDATE SET data=excluded.data',
                    (job,kind,key,canonical(value)))
            store.db.execute('INSERT INTO events(job,stage,type,data) VALUES(?,?,?,?)',
                (job,sh,'collection_automatically_qualified',canonical(receipt)))
    return [result for _,result,_ in prepared]


def apply_collection_review(store,job,review):
    """Import explicit visual review, bound to every original image and parent hash.

    A reviewer receipt does not constitute user approval or a successful model run.
    """
    if (set(review)!={'version','reviewer','products'} or review['version']!=1
        or not isinstance(review['reviewer'],str) or not review['reviewer'].strip()):
        raise AgentError('Invalid collection review')
    store.check_cancel(job)
    prepared=[];results=[];seen=set()
    for row in review['products']:
        if set(row)!={'snapshot_sha256','base_design_sha256','frames','structure','variants','notes'}:
            raise AgentError('Invalid reviewed product fields')
        if row['snapshot_sha256'] in seen:raise AgentError('Repeated product review')
        seen.add(row['snapshot_sha256'])
        snapshot=store.get(job,'collection_snapshots',row['snapshot_sha256'])
        previous=store.get(job,'collection_designs',row['snapshot_sha256'])
        if not snapshot or not previous:raise AgentError('Review requires a saved collection snapshot and blueprint')
        verify_snapshot(snapshot)
        review_hash=digest({'reviewer':review['reviewer'],'product':row})
        if previous.get('review',{}).get('review_sha256')==review_hash:
            receipt=store.get(job,'collection_reviews',review_hash)
            if not receipt or receipt['result_sha256']!=previous['sha256']:raise AgentError('Collection review receipt differs')
            results.append(previous)
            continue
        if previous['sha256']!=row['base_design_sha256']:raise AgentError('Collection review parent was superseded')
        expected={a['asset_id']:a for a in snapshot['assets']}
        if len(row['frames'])!=len(expected):raise AgentError('Visual review must cover every source image')
        frames=[]
        for frame in row['frames']:
            value=dict(frame);sha=value.pop('source_sha256',None);ident=value.get('asset_id')
            if ident not in expected or sha!=expected[ident]['sha256']:raise AgentError('Reviewed image source hash differs')
            frames.append(value)
        observation=validate_collection_observation({'is_mock':snapshot['product']['is_mock'],'frames':frames},
            {'frames':snapshot['assets']})
        design=compile_collection(snapshot,[observation])
        if len(set(row['variants']))!=len(row['variants']) or set(row['variants'])!=set(design['color_appearances']):
            raise AgentError('Reviewed variant colors must match the reviewed product images')
        structure=validate_collection_structure(row['structure'],design)
        design={k:v for k,v in design.items() if k!='sha256'}
        design.update(structure=structure,shared_presentation_modules=structure['shared_modules'],
            property_sharing_verified=False,variants=row['variants'],review={
                'reviewer':review['reviewer'],'review_sha256':review_hash,
                'base_design_sha256':previous['sha256'],'source':'explicit_visual_review',
                'user_accepted':False,'notes':row['notes']})
        design['sha256']=digest(design)
        prepared.append((snapshot,design,review_hash,row))
        results.append(design)
    with store.transaction():
        for snapshot,design,review_hash,row in prepared:
            receipt={'reviewer':review['reviewer'],'input':row,'result_sha256':design['sha256'],'user_accepted':False}
            for kind,key,value in [('collection_reviews',review_hash,receipt),('collection_designs',snapshot['sha256'],design)]:
                store.db.execute('INSERT INTO records VALUES(?,?,?,?) ON CONFLICT(job,kind,key) DO UPDATE SET data=excluded.data',
                    (job,kind,key,canonical(value)))
            event={'snapshot_sha256':snapshot['sha256'],'result_sha256':design['sha256'],
                'reviewer':review['reviewer'],'user_accepted':False}
            store.db.execute('INSERT INTO events(job,stage,type,data) VALUES(?,?,?,?)',
                (job,review_hash,'collection_visually_reviewed',canonical(event)))
    for snapshot,design,_,_ in prepared:
        write_json(store.root/'jobs'/job/'collection-design'/snapshot['sha256']/'reviewed-blueprint.json',design)
    return results


def export_collections(designs,output):
    output=Path(output);output.mkdir(parents=True,exist_ok=True)
    for design in designs:write_json(output/(design['product']['id']+'.json'),design)
    summary={'version':VERSION,'products':[{'product_id':d['product']['id'],'sha256':d['sha256'],
        'counts':d['counts'],'multi_color_frames':len(d['multi_color_frames']),
        'shared_details':len(d['shared_details']),'shared_presentation_modules':len(d.get('shared_presentation_modules',[])),
        'reviewer':d.get('review',{}).get('reviewer'),'variants':d.get('variants'),
        'status':d['status']} for d in designs]}
    write_json(output/'summary.json',summary)
    lines=['# 全册设计蓝本','', '数量由采集证据统计；颜色与共享关系来自实际图片观察。历史顺序缺口、模糊颜色及不确定共享关系保留待核对。','',
        '| 商品 | 文件 | 展示次数 | 已观察 | 多色同图 | 共用展示模块 | 明确跨色属性 |', '| --- | ---: | ---: | ---: | ---: | ---: | ---: |']
    for d in designs:
        c=d['counts'];lines.append(f"| {d['product']['id']} | {c['unique_files']} | {c['display_occurrences']} | {c['observed_assets']} | {len(d['multi_color_frames'])} | {len(d.get('shared_presentation_modules',[]))} | {len(d['shared_details'])} |")
    for d in designs:
        lines+=['',f"## {d['product']['id']}",'',f"来源：{d['product']['source_url']}",'',
            '图片顺序：'+' → '.join(f"{r['order']}:{r['role']}" for r in d['sequence']),'',
            '可见颜色：'+('、'.join(d['color_appearances']) or '未确认'),'']
        if d.get('review'):lines.append('复核来源：'+d['review']['reviewer']+'；原始模型结果与复核记录分别保留，尚未经用户接受。')
        lines += [f"- 多色图 {r['asset_id']}：{r['arrangement']}" for r in d['multi_color_frames']]
        lines += [f"- 共用详情 {r['asset_id']}：{'、'.join(r['colors'])}；{r['evidence']}" for r in d['shared_details']]
        for section in d.get('structure',{}).get('sections',[]):
            lines.append(f"- 图组章节「{section['title']}」：{', '.join(section['occurrence_ids'])}；{section['scope']}；{section['reason']}")
        for module in d.get('shared_presentation_modules',[]):
            coverage='、'.join(module['colors']) or '商品级，具体颜色适用性待核验'
            lines.append(f"- 共用展示模块：{', '.join(module['occurrence_ids'])}；{coverage}；{module['reason']}。仅复用展示组织，不证明所有颜色的商品属性相同。")
        lines += [f"- 顺序限制：{issue}" for issue in d['uncertain']]
        lines += [f"- 待核对 {r['asset_id']}：{'; '.join(r['issues']) or '详情是否跨颜色共用未确认'}" for r in d['unresolved_relations']]
    atomic_write(output/'report.md',('\n'.join(lines)+'\n').encode())
    return summary|{'report':str((output/'report.md').resolve())}
