"""Durable small-batch color-card, model and detail verification for whole albums."""
from collections import Counter
from copy import deepcopy
import json
from pathlib import Path

from .collection_design import (canonical_color_map,color_label_name,color_family,compile_collection,
    compile_variant_relationships,conservative_structure,distill_collection,validate_collection_structure,
    validate_palette,validate_collection_observation,verify_snapshot,verify_detail_view,visual_batch,uncertain_color_match)
from .domain import AgentError,NeedsInput,TASK_SCHEMAS
from .storage import digest,file_hash,write_json

VERSION=2
BATCH_SIZE=4
QUALITY_FOCUS=('仅按实际色卡、主图衣长/轮廓/绗缝匹配目标商品颜色；阴影、内衬、五金和裤装不是新色款。'
    '分别标注的两种粉色不可合并。照片不是新增销售选项，只在真实色卡上确认名称。'
    '混合长短款或其他商品的广告，整图belongs_to_target填uncertain，matched_variants留空；'
    '不能因为一件符合主图就给所有衣服套用本款颜色。无法确认时留空并说明，不预设各详情一定同色。')


def _chunks(values,size=BATCH_SIZE):
    return [values[i:i+size] for i in range(0,len(values),size)]


def _verify_step(saved,snapshot):
    verify_snapshot(snapshot)
    if saved['snapshot_sha256']!=snapshot['sha256'] or digest(saved['result'])!=saved['result_sha256']:
        raise AgentError('Collection refinement step changed')
    for image in saved['payload'].get('source_previews',[])+([saved['payload']['product_reference']] if saved['payload'].get('product_reference') else []):
        if not Path(image['path']).is_file() or file_hash(Path(image['path']))!=image['sha256']:
            raise AgentError('Collection refinement preview changed')
    for view in saved['payload'].get('source_crops',[]):verify_detail_view(view,next(f for f in saved['payload']['frames'] if f['asset_id']==view['asset_id']))


def verify_refinement(store,job,design):
    snapshot=store.get(job,'collection_snapshots',design['snapshot_sha256'])
    if not snapshot:raise AgentError('Collection refinement snapshot is missing')
    verify_snapshot(snapshot)
    analysis_id=design['refinement'].get('analysis_id')
    receipt=store.get(job,'collection_refinements',(analysis_id+':' if analysis_id else '')+design['snapshot_sha256'])
    if (digest({k:v for k,v in design.items() if k!='sha256'})!=design['sha256'] or not receipt
        or receipt['result_sha256']!=design['sha256'] or receipt['refinement']!=design['refinement']):
        raise AgentError('Collection refinement result or receipt changed')
    if 'parent_analysis_id' in design['refinement']:
        parent_id=design['refinement']['parent_analysis_id']
        parent=store.get(job,'collection_analysis_designs' if parent_id else 'collection_designs',
            (parent_id+':' if parent_id else '')+design['snapshot_sha256'])
        if not parent or parent['sha256']!=design['refinement']['source_design_sha256']:
            raise AgentError('Collection recheck parent changed')
    for key in design['refinement']['step_keys']:
        saved=store.get(job,'collection_refinement_steps',key)
        if not saved or receipt['step_hashes'].get(key)!=digest(saved):raise AgentError('Collection refinement receipt differs')
        _verify_step(saved,snapshot)
    return design


def _card_candidates(frames):
    strong={i for i,f in enumerate(frames) if f['is_color_card']}
    if not strong:
        candidates={i for i,f in enumerate(frames) if len(f['colors'])>1 and f['role'] in {'hero','flatlay','information','promotion'}}
        if candidates:
            i=max(candidates);strong.add(i)
            while i-1 in candidates:i-=1;strong.add(i)
    selected=set(strong)
    for i in strong:
        selected.update(j for j in [i-1,i+1] if 0<=j<len(frames) and len(frames[j]['colors'])>1)
    return sorted(selected)


def _merge_palette(results):
    """Key variants by the actual written label, preserving distinct codes/pinks."""
    groups={};updates={};issues=[]
    for result in results:
        updates.update({f['asset_id']:f for f in result['frames']})
        issues.extend(result['uncertain'])
        cards={f['asset_id']:f for f in result['frames'] if f['is_color_card'] and f['belongs_to_target']=='yes'}
        for g in result['variants']:
            visible=list(dict.fromkeys(c for a in g['color_card_asset_ids'] for c in cards[a]['colors']))
            names=[c for c in visible if c==g['color']] or [c for c in visible if color_label_name(c)==g['color']]
            if len(names)!=1:raise AgentError('Cannot bind a palette group to one written label')
            name=names[0]
            item=groups.setdefault(name,{'color':name,'aliases':[],'color_card_asset_ids':[],'reason':'实际色卡可见选项，跨批次按原文字合并'})
            for key,values in [('aliases',[name,g['color']]+g['aliases']),('color_card_asset_ids',g['color_card_asset_ids'])]:
                item[key]=list(dict.fromkeys(item[key]+values))
    groups=list(groups.values());aliases=Counter(a for g in groups for a in g['aliases'])
    for g in groups:g['aliases']=[a for a in g['aliases'] if aliases[a]==1 or a==g['color']]
    return groups,updates,list(dict.fromkeys(issues))


def _references(groups,assets):
    remaining=list(groups);chosen=[]
    candidates={a for g in groups for a in g['color_card_asset_ids']}
    while remaining:
        name=min(candidates,key=lambda a:(-sum(a in g['color_card_asset_ids'] for g in remaining),
            assets[a]['size'][0]*assets[a]['size'][1],a))
        chosen.append(name);remaining=[g for g in remaining if name not in g['color_card_asset_ids']];candidates.remove(name)
    return chosen


def _detail_cohorts(design):
    lookup={f['asset_id']:f for f in design['frames']};ordered=[lookup[o['asset_id']] for o in design['sequence']]
    cohorts=[];i=0
    while i<len(ordered):
        if ordered[i]['role']!='flatlay' or ordered[i]['is_color_card']:i+=1;continue
        block=[]
        while i<len(ordered) and ordered[i]['role'] in {'flatlay','detail','worn'} and not ordered[i]['is_color_card']:
            block.append(ordered[i]);i+=1
        if any(f['role']=='detail' for f in block):cohorts.append(list(dict.fromkeys(f['asset_id'] for f in block)))
    return cohorts


def build_collection(store,job,product,model,*,batch_size=4,analysis_id=None,parent_design=None):
    """Whole-album workflow; every paid step uses the supplied PiRuntime/ledger."""
    if parent_design:
        verify_refinement(store,job,parent_design)
        if not analysis_id or analysis_id==parent_design['refinement'].get('analysis_id'):raise AgentError('Recheck needs a distinct analysis ID')
        saved=store.get(job,'collection_analysis_designs',analysis_id+':'+parent_design['snapshot_sha256'])
        if saved and saved.get('refinement'):return verify_refinement(store,job,saved)
        base=parent_design
    else:base=distill_collection(store,job,product,model,batch_size=batch_size,analysis_id=analysis_id)
    if not parent_design and (base.get('review') or base.get('qualification')):return base
    if not parent_design and base.get('refinement'):
        verify_refinement(store,job,base)
        if not analysis_id:write_json(store.root/'jobs'/job/'collection-design'/base['snapshot_sha256']/'blueprint.json',base)
        return base
    if base['missing_asset_ids']:raise AgentError('Complete source coverage is required before refinement')
    snapshot=store.get(job,'collection_snapshots',base['snapshot_sha256']);verify_snapshot(snapshot)
    directory=store.root/'jobs'/job/'collection-design'/snapshot['sha256']/'refinement-v2'
    if analysis_id:directory=directory.parent/'analyses'/analysis_id/'refinement-v2'
    record_key=(analysis_id+':' if analysis_id else '')+snapshot['sha256']
    protocol=file_hash(Path(__file__).resolve().parents[2]/'services/pi-runner/stage-contract.mjs')
    steps=[];frames=deepcopy(base['frames']);assets={a['asset_id']:a for a in snapshot['assets']}

    def step(phase,task,payload):
        store.check_cancel(job);verify_snapshot(snapshot)
        progress={'state':'running','phase':phase,'completed_steps':list(steps)}
        if analysis_id:progress['analysis_id']=analysis_id
        store.put(job,'collection_refinement_progress',record_key,progress)
        key='collection-refine-v2-'+digest({'phase':phase,'task':task,'payload':payload,**({'analysis_id':analysis_id} if analysis_id else {}),
            'schema':TASK_SCHEMAS[task].model_json_schema(),'protocol':protocol})
        saved=store.get(job,'collection_refinement_steps',key)
        if saved:
            if saved['payload']!=payload:raise AgentError('Collection refinement input differs')
            _verify_step(saved,snapshot);result=saved['result']
        else:
            try:result=model(key,task,payload)
            except NeedsInput as error:
                store.put(job,'collection_refinement_progress',record_key,progress|{'state':'waiting_input','reason':error.reason})
                raise
        result=(validate_palette(result,payload) if task=='observe_palette' else
            validate_collection_observation(result,payload) if task=='observe_collection' else
            validate_collection_structure(conservative_structure(result,payload['design']),payload['design']))
        if result['is_mock']!=base['is_mock']:raise AgentError('Collection refinement provenance mismatch')
        if not saved:
            saved={'snapshot_sha256':snapshot['sha256'],'phase':phase,'task':task,'payload':payload,
                'result':result,'result_sha256':digest(result)}
            store.put(job,'collection_refinement_steps',key,saved)
            store.event(job,key,'collection_refinement_progress',{'phase':phase,'product_id':product['id']})
        steps.append(key)
        store.put(job,'collection_refinement_progress',record_key,{'state':'running','phase':phase,'completed_steps':steps})
        return result

    contrast_context={}
    def view(phase,ids,*,cohorts=None):
        selected=[a for a in snapshot['assets'] if a['asset_id'] in set(ids)]
        contrast=phase.startswith('contrast')
        card_ids=[f['asset_id'] for f in frames if (f['is_color_card'] or f['asset_id'] in contrast_context.get(phase,[])) and f['asset_id'] in ids] if contrast else []
        payload=visual_batch(snapshot,selected,directory/'previews',preview_size=(1024,1024) if contrast else (750,750) if phase=='palette' else (512,768),detail_asset_ids=card_ids)
        payload['observed_color_names']=list(base['color_appearances'])
        payload['quality_focus']=QUALITY_FOCUS
        if contrast:
            payload['quality_focus']+='这是成组对照复看。比较色卡中实际服装、模特造型和服装细节；相近命名色不能只按光照归成一种。多个姿态可为同一色，不能按张数给颜色分配配额。附加局部视图属于同一源ID，不额外输出frames。连续详情不是同色的证明；证据不足仍留空。'
        if cohorts:payload['cohort_asset_ids']=[[a for a in c if a in set(ids)] for c in cohorts]
        return step(phase,'observe_palette',payload)

    palette_results=[] if parent_design else [view('palette',[frames[i]['asset_id'] for i in batch]) for batch in _chunks(_card_candidates(frames))]
    groups,card_updates,issues=(deepcopy(base['palette']['variants']),{},list(base['palette']['uncertain'])) if parent_design else _merge_palette(palette_results)
    alias=canonical_color_map(groups,list(base['color_appearances']))
    for f in frames:
        observed=card_updates.get(f['asset_id'])
        if observed:
            f.update(is_color_card=observed['is_color_card'] and observed['belongs_to_target']=='yes',
                product_scope='target_product' if observed['belongs_to_target']=='yes' else 'other_product' if observed['belongs_to_target']=='no' else 'unknown',
                colors=observed['colors'] if observed['is_color_card'] else observed['matched_variants'],
                arrangement=observed['arrangement'],evidence='色卡复看：'+observed['evidence'],uncertain=observed['uncertain'])
        values=[]
        for color in f['colors']:
            if color in alias:values.append(alias[color])
            else:f['uncertain'].append('未唯一映射到实际色卡：'+color)
        f['colors']=list(dict.fromkeys(values));f['is_color_card']=f['is_color_card'] and bool(values)
        if not f['is_color_card'] and uncertain_color_match(f['colors'],f['uncertain'],groups):
            f['uncertain'].append('原颜色匹配含不确定声明，复看前不作为确认分配：'+'、'.join(f['colors']))
            f['colors']=[]
        if f['colors']:f['multiple_variants']=len(f['colors'])>1
    palette=base['palette'] if parent_design else {'variants':groups,'uncertain':issues,'source_observation_sha256':digest(palette_results)}

    def compiled():
        d=compile_collection(snapshot,[{'is_mock':base['is_mock'],'frames':frames}]);d['palette']=palette
        d['variant_relationship_version']=2
        d['sha256']=digest({k:v for k,v in d.items() if k!='sha256'})
        return d

    if groups:
        references=_references(groups,assets);cohorts=_detail_cohorts(compiled());by_id={f['asset_id']:f for f in frames}
        categories=[('models',[f['asset_id'] for f in frames if f['role']=='worn' and not f['is_color_card']]),
            ('details',[f['asset_id'] for f in frames if f['role'] in {'flatlay','detail'} and not f['is_color_card']]),
            ('relations',[f['asset_id'] for f in frames if not f['is_color_card'] and f['role'] in {'hero','promotion','navigation','information'}
                and (f['role']=='hero' or len(f['colors'])>1 or f['product_scope']=='unknown' and f['colors']
                    or any('未唯一映射' in u for u in f['uncertain']))])]
        def review_batches():
            if not parent_design:yield from categories
            # Upgrading a completed color pass to the independent role check
            # retains its verified color matches and unresolved ambiguities.
            if parent_design and base.get('refinement',{}).get('role_review_version')!=2:return
            current=compiled();rel=compile_variant_relationships(current);wanted=set()
            missing=[c for c in rel.get('model_files_by_variant',{}) if not rel['model_files_by_variant'][c]]
            context=[f['asset_id'] for f in frames if not f['is_color_card'] and f['product_scope']=='target_product'
                and len(f['colors'])>1 and set(f['colors'])&set(missing) and f['role'] in {'hero','promotion','information'}]
            contrast_context['contrast_models']=context[:1]
            for color in missing:
                family={g['color'] for g in groups if color_family(g['color'])==color_family(color) and color_family(color)}
                if len(family)>1:
                    wanted.update(f['asset_id'] for f in frames if f['role']=='worn' and family&set(f['colors']))
            wanted.update(f['asset_id'] for f in frames if f['role']=='worn' and not f['colors'] and f['product_scope']!='other_product')
            if wanted:yield 'contrast_models',[f['asset_id'] for f in frames if f['asset_id'] in wanted]
            detail_targets=set()
            for cohort in cohorts:
                if len({tuple(by_id[a]['colors']) for a in cohort})!=1 or any(len(by_id[a]['colors'])!=1 for a in cohort):detail_targets.update(cohort)
            if detail_targets:yield 'contrast_details',[f['asset_id'] for f in frames if f['asset_id'] in detail_targets]
        for phase,targets in review_batches():
            votes={a:[] for a in targets}
            for refs in _chunks(references):
                for batch in _chunks(targets):
                    relevant=[c for c in cohorts if set(c)&set(batch)] if phase in {'details','contrast_details'} else []
                    context=list(dict.fromkeys([a for c in relevant for a in c if by_id[a]['role']=='flatlay']+contrast_context.get(phase,[])))[:2]
                    # Keep each pixel inspection small, including card and garment context.
                    for subset in _chunks(batch,max(1,8-len(set(refs+context)))):
                        observed=view(phase,list(dict.fromkeys(refs+context+subset)),cohorts=relevant)
                        for f in observed['frames']:
                            if f['asset_id'] in subset:votes[f['asset_id']].append(f)
            for name,observations in votes.items():
                f=by_id[name];values=[];notes=[];evidence=[];arrangement=[];scopes=set()
                for observed in observations:
                    scopes.add(observed['belongs_to_target']);notes+=observed['uncertain'];evidence.append(observed['evidence'])
                    arrangement.append(observed['arrangement'])
                    for color in observed['matched_variants']:
                        options=[g['color'] for g in groups if color==g['color']]
                        if not options:options=[g['color'] for g in groups if color in g['aliases'] or color_label_name(color)==color_label_name(g['color'])]
                        if len(options)!=1:notes.append('颜色匹配未唯一落在全册色卡：'+color);continue
                        if options[0] not in values:values.append(options[0])
                if scopes!={'yes'}:
                    values=[];notes.append('复看未一致确认属于目标商品，未采纳颜色')
                explicit_multi=any(len(o['matched_variants'])>1 and o['arrangement'].strip() for o in observations)
                if len(values)>1 and f['multiple_variants'] is not True and not explicit_multi:
                    values=[];notes.append('跨批次颜色匹配冲突，未强行合并为多色图')
                f.update(colors=values,product_scope='target_product' if scopes=={'yes'} else 'other_product' if scopes=={'no'} else 'unknown',
                    evidence=('小批'+phase+'复看：'+'；'.join(dict.fromkeys(evidence)))[:500],
                    arrangement='；'.join(dict.fromkeys(arrangement)),uncertain=list(dict.fromkeys(notes)),multiple_variants=len(values)>1)
    else:issues.append('未确认可读的目标色卡；不推断销售色款或各色图片配额')
    # Color matching cannot correct image roles. Independently inspect candidate
    # people shots and ambiguous/tiny source fragments before deriving sections.
    role_version=base.get('refinement',{}).get('role_review_version')
    role_reviewed=role_version in {1,2}
    by_id={f['asset_id']:f for f in frames}
    def apply_roles(observed):
        for row in observed['frames']:
            old=by_id[row['asset_id']]
            old.update(role=row['role'],scene=row['scene'],arrangement=row['arrangement'],evidence=row['evidence'],
                uncertain=list(dict.fromkeys(old['uncertain']+row['uncertain'])))
    if role_version==1:
        # Earlier role receipts contain the complete answer: recover its layout
        # text too, instead of paying to inspect the same pixels again.
        for key in base['refinement']['step_keys']:
            saved=store.get(job,'collection_refinement_steps',key)
            if saved['phase']=='roles':apply_roles(saved['result'])
    source=snapshot['assets']
    fragments={a['asset_id'] for a in source if min(a['size'])<64 and min(a['size'])/max(a['size'])<0.12}
    if not role_reviewed:
        candidates={f['asset_id'] for f in frames if f['role'] in {'worn','other','unknown'}}
        for index,asset in enumerate(source):
            if asset['asset_id'] in fragments:
                candidates.update(a['asset_id'] for a in source[max(0,index-1):index+2])
        for batch in _chunks([a for a in source if a['asset_id'] in candidates]):
            payload=visual_batch(snapshot,batch,directory/'role-previews',preview_size=(768,1024))
            payload['quality_focus']=('独立复核画面角色，不沿用之前标签。worn必须有真实可见的人体正在穿着，'
                '无人悬置、平铺、假人或开襟功能合成不能标worn。仅服装尾部、展台下部、极窄切片不是完整独立画面；'
                '结合本批相邻源图说明可能的续片关系，无法证明拼接时保留不确定，不据此猜交付张数。'
                '不补造模特、SKU、性能或不可见结构。只返回各实际源ID的CollectionFrame。')
            observed=step('roles','observe_collection',payload)
            apply_roles(observed)
    for ident in fragments:
        by_id[ident].update(role='unknown',colors=[],multiple_variants=None,is_color_card=False,
            detail_scope='unknown',shared_colors=[],evidence='极窄源图片段，独立图位待核')
        by_id[ident]['uncertain']=list(dict.fromkeys(by_id[ident]['uncertain']+[
            '源图为极窄片段，需与相邻位置核对续片；不能直接计为独立成图']))
    for frame in frames:
        if frame['role'] in {'other','unknown'}:
            frame['uncertain']=list(dict.fromkeys(frame['uncertain']+['独立画面或相邻续片关系未确认，不能直接计为独立交付']))
    design=compiled()
    structure=(validate_collection_structure(conservative_structure(base['structure'],design),design)
        if parent_design and role_version==2 else step('structure','organize_collection',{'design':design}))
    relationships=compile_variant_relationships(design)
    modules=list(structure['shared_modules'])
    for block in relationships['representative_details']:
        if not any(set(m['occurrence_ids'])==set(block['occurrence_ids']) for m in modules):
            modules.append({'occurrence_ids':block['occurrence_ids'],'colors':[],'scope':'presentation_only',
                'sample_color':block['sample_color'],'reason':'正背面及连续局部图的集中展示；不证明跨色材质或结构相同'})
    result={k:v for k,v in design.items() if k!='sha256'}
    result.update(structure=structure,variants=[g['color'] for g in groups],variant_relationships=relationships,
        shared_presentation_modules=modules,property_sharing_verified=False,
        refinement={'version':VERSION,'role_review_version':2,'source_design_sha256':base['sha256'],'protocol_sha256':protocol,
            'step_keys':steps,'state':'completed','user_accepted':False})
    if analysis_id:result['refinement']['analysis_id']=analysis_id
    if parent_design:result['refinement']['parent_analysis_id']=parent_design['refinement'].get('analysis_id')
    if issues or relationships['uncertain']:result['status']='needs_review'
    result['sha256']=digest(result)
    receipt={'result_sha256':result['sha256'],'refinement':result['refinement'],
        'step_hashes':{k:digest(store.get(job,'collection_refinement_steps',k)) for k in steps}}
    with store.transaction():
        store.check_cancel(job)
        from .storage import canonical
        for kind,value in [('collection_refinements',receipt),('collection_analysis_designs' if analysis_id else 'collection_designs',result),
            ('collection_refinement_progress',{'state':'completed','phase':'complete','completed_steps':steps,'result_sha256':result['sha256']})]:
            store.db.execute('INSERT INTO records VALUES(?,?,?,?) ON CONFLICT(job,kind,key) DO UPDATE SET data=excluded.data',
                (job,kind,record_key,canonical(value)))
    write_json(directory/'blueprint.json',result)
    write_json(directory.parent/'blueprint.json',result)
    return result


def analyze_collection(store,job,product,model,*,version=VERSION):
    """New real learning requires a full album; legacy mock illustrations have none."""
    if not version:return None
    if version==1:
        from .collection_design import organize_collection
        return organize_collection(store,job,distill_collection(store,job,product,model),model)
    source=Path(product['asset']).with_suffix('.source.json')
    if product['is_mock'] and (not source.is_file() or json.loads(source.read_text()).get('media_scope')!='full'):return None
    if not source.is_file():
        raise NeedsInput('collection_full_album','完整图册素材缺失，请补充完整图册后继续；不会跳过蓝本直接蒸馏')
    data=json.loads(source.read_text())
    if (data.get('collection_status')!='complete' or data.get('media_scope','full')!='full'
        or any(data.get(k) for k in ['missing_media','truncated_media','missing_modules','unresolved_detail_images'])):
        raise NeedsInput('collection_full_album','全册采集尚不完整，请补齐后继续；不会用部分图册推断完整数量')
    if store.job(job)['config'].get('learning_optimization'):
        from .collection_design import organize_collection
        # A observes each content once. B consumes the durable textual frames;
        # no automatic palette/model/role pixel resubmission in this policy.
        batch_size=store.job(job)['config']['learning_optimization']['batch_size']
        return organize_collection(store,job,distill_collection(store,job,product,model,batch_size=batch_size),model)
    return build_collection(store,job,product,model)


def activate_analysis(store,job,designs,*,audit_path,audit_sha256):
    """Publish audited candidates as pending blueprints; retain every previous result."""
    from .storage import canonical
    path=Path(audit_path)
    if not path.is_file() or file_hash(path)!=audit_sha256:raise AgentError('Collection activation audit changed')
    store.check_cancel(job);prepared=[];seen=set()
    for d in designs:
        sh=d['snapshot_sha256'];analysis=d.get('refinement',{}).get('analysis_id')
        if not analysis or sh in seen:raise AgentError('Activation needs distinct named analysis results')
        seen.add(sh);verify_refinement(store,job,d)
        if store.get(job,'collection_analysis_designs',analysis+':'+sh)!=d:raise AgentError('Collection activation candidate changed')
        if d['missing_asset_ids']:raise AgentError('Cannot activate partial source coverage')
        old=store.get(job,'collection_designs',sh);prepared.append((sh,d,old))
    receipt={'results':[d['sha256'] for _,d,_ in prepared],'audit_path':str(path.resolve()),'audit_sha256':audit_sha256,'user_accepted':False}
    key=digest(receipt)
    with store.transaction():
        store.check_cancel(job)
        for sh,d,old in prepared:
            if old:
                store.db.execute('INSERT OR IGNORE INTO records VALUES(?,?,?,?)',(job,'collection_design_history',old['sha256'],canonical(old)))
            store.db.execute('INSERT INTO records VALUES(?,?,?,?) ON CONFLICT(job,kind,key) DO UPDATE SET data=excluded.data',
                (job,'collection_designs',sh,canonical(d)))
        store.db.execute('INSERT INTO records VALUES(?,?,?,?) ON CONFLICT(job,kind,key) DO UPDATE SET data=excluded.data',
            (job,'collection_analysis_publications',key,canonical(receipt)))
        store.db.execute('INSERT INTO events(job,stage,type,data) VALUES(?,?,?,?)',(job,key,'collection_candidates_activated',canonical(receipt)))
    return receipt
