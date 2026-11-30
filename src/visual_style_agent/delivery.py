"""Validated, portable result export. This module never creates user decisions or calls a service."""
from io import BytesIO
from pathlib import Path
import hashlib
import json
import zipfile

from .domain import AgentError
from .model_budget import ModelLedger
from .skills import load_skill
from .storage import atomic_write,canonical,digest,file_hash
from .validation import validate_images


def delivery_summary(store,job):
    info=store.job(job);config=info['config']
    learning=sorted(store.records(job,'learning_reviews'),key=lambda r:r['snapshot']['artifact']['revision'])
    reviews=store.records(job,'reviews');review=max(reviews,key=lambda r:int(r['id'].split('-')[-1])) if reviews else None
    artifacts=store.records(job,'skill_artifacts');artifact=max(artifacts,key=lambda r:r['revision']) if artifacts else None
    loaded=load_skill(artifact) if artifact else None
    generations=[]
    for run in store.records(job,'generation_runs'):
        operation=next((o for o in store.records(job,'image_operations') if o['operation_id']==run['image_operation']),None)
        selection=run.get('controlled_selection')
        if selection:
            receipt=store.get(job,'compositions',run['composition_id'])
            if not receipt or receipt['input_hash']!=digest(receipt['inputs']) or receipt['result']['outputs']!=run['outputs'] or receipt['inputs']['selection']!=selection:
                raise AgentError('Delivery composition receipt changed')
            if selection['hash']!=digest({k:v for k,v in selection.items() if k!='hash'}) or selection['skill_hash']!=run['skill_hash'] or selection['target_hash']!=info['request'].get('target_hash') or run['plan'].get('presentation')!=selection['presentation']:
                raise AgentError('Delivery controlled selection changed')
            for asset in [receipt['inputs']['target']]+[selection[k] for k in ('reference','mask','background','font') if k in selection]:
                if file_hash(Path(asset['path']))!=asset['sha256']:raise AgentError('Delivery composition input changed')
            from .controlled import scorecard
            if run.get('style_card') and run['style_card']!=scorecard(selection):raise AgentError('Delivery style scorecard changed')
            if run.get('composition_report')!={k:receipt[k] for k in ('input_hash','layers','transform','remote_image_calls')} and not run.get('quality_pending'):
                raise AgentError('Delivery composition report changed')
            from .template_previews import overlay_bytes
            for row in run.get('production_previews',[]):
                source=run['outputs'][0]
                expected=overlay_bytes(row['frame'],Path(source['path']).read_bytes())
                if source['sha256']!=row['output_sha256'] or file_hash(Path(row['path']))!=hashlib.sha256(expected).hexdigest() or row['sha256']!=file_hash(Path(row['path'])):
                    raise AgentError('Delivery layout preview changed')
            base=run.get('base_outputs',[])
            if (receipt['inputs']['base'] or {}).get('outputs',[])!=base:raise AgentError('Delivery base output changed')
            validate_images(receipt['result'],run['plan'],store.root/'jobs'/job/'compositions'/run['composition_id'],config['execution']=='mock')
            if not base:
                if operation or selection['strategy']!='composite':raise AgentError('Delivery has no valid local composition provenance')
            elif not operation or operation['status']!='succeeded' or operation['result']['outputs']!=base or operation['payload'].get('loaded_hash')!=run['skill_hash'] or operation['input_hash']!=digest(operation['payload']):
                raise AgentError('Delivery base has no matching durable image receipt')
            if operation:
                original=operation['payload'].get('controlled_selection',{})
                if original.get('reference')!=selection['reference'] or original.get('target_hash')!=selection['target_hash'] or any(original.get('presentation',{}).get(k)!=selection['presentation'][k] for k in ('garments','models')):
                    raise AgentError('Delivery base belongs to another controlled layout')
                validate_images(operation['result'],operation['payload']['plan'],Path(operation['directory']),config['execution']=='mock')
        elif not operation or operation['status']!='succeeded' or operation['result']['outputs']!=run['outputs'] or operation['payload']['loaded_hash']!=run['skill_hash'] or operation['input_hash']!=digest(operation['payload']) or operation['payload']['plan']!=run['plan']:
            raise AgentError('Delivery output has no matching durable image receipt')
        else:validate_images(operation['result'],run['plan'],Path(operation['directory']),config['execution']=='mock')
        generations.append({k:run[k] for k in ('id','skill_hash','outputs','plan','evaluation','is_mock','composition_id','composition_report','production_previews','base_outputs','controlled_selection','style_card','style_evaluation','quality_pending') if k in run})
    if review and digest(review['bundle'])!=review['hash']:raise AgentError('Delivery review snapshot changed')
    if review and store.get(job,'generation_runs',review['bundle']['run']['id'])!=review['bundle']['run']:raise AgentError('Delivery generation differs from the reviewed snapshot')
    accepted=store.records(job,'accepted_learning')
    decision=store.get(job,'decisions',review['id'],{}) if review else {}
    human_accepted=bool(review and review['status']=='approved' and decision.get('action')=='approve' and decision.get('hash')==review['hash'])
    style_acceptance=store.get(job,'style_acceptance',review['id']) if review else None
    if review and review['bundle']['run'].get('style_card') and human_accepted:
        from .controlled import human_assessment
        expected=human_assessment(review['bundle']['run']['style_card'],decision.get('assessment'))|{'review_hash':review['hash']}
        if style_acceptance!=expected or not expected['eligible']:raise AgentError('Delivery style acceptance is missing or changed')
    completed=info['status']=='completed' and human_accepted
    if info['request'].get('target') and file_hash(Path(info['request']['target']))!=info['request']['target_hash']:raise AgentError('Delivery target changed')
    if completed and config.get('require_learning_review'):
        completed=any(a['sha256']==review['bundle']['skill_hash'] for a in accepted)
    if completed and not any(r['id']==review['bundle']['run']['id'] for r in generations):raise AgentError('Accepted delivery has no validated generation')
    if config.get('production_workflow_version')==2:
        if config['learning_only']:
            human_accepted=bool(artifact and any(a['sha256']==artifact['sha256'] for a in accepted))
        else:
            human_accepted=any(row['human_accepted'] for row in store.records(job,'image_set_deliveries'))
        completed=info['status']=='completed' and human_accepted
    ledger=ModelLedger(store).snapshot(job)
    active=ledger.get('round',{}).get('unresolved_calls') or [call for call in ledger['calls'] if call['status']!='settled']
    if active:completed=False
    evidence=loaded['learning_evidence'] if loaded else None
    applicability={'brands':sorted({p['brand'] for p in loaded['reference_index']}),'categories':sorted({p['category'] for p in loaded['reference_index']}),
                   'series':sorted({p['series'] for p in loaded['reference_index']}),'validation_status':loaded['style']['validation_status'],
                   'missing_dimensions':loaded['style']['missing_dimensions'],'missing_layers':loaded['style']['missing_layers'],'generalization_validated':False} if loaded else None
    return {'schema_version':1,'job':job,'status':info['status'],'reason':info['reason'],'is_mock':config['execution']=='mock',
        'flow_complete':completed,'human_accepted':human_accepted,
        'real_effects_validated':False,'applicability':applicability,'mode':info['request']['mode'],'seed_url':info['request']['seed'],
        'waiting':store.get(job,'waiting','current') if info['status'] in {'waiting_input','waiting_confirmation'} else None,
        'models':{'text':config['text_model']['model_id'] if config.get('text_model') else config['model_id'],
                  'vision':config['vision_model']['model_id'] if config.get('vision_model') else config['model_id']},
        'learning':{'artifact':artifact,'products':loaded['reference_index'] if loaded else [],'style':loaded['style'] if loaded else None,
                    'reference_count':len(evidence['rounds']) if evidence else 0,
                    'visual_input_count':sum(len(r['images']) for r in evidence.get('visual_inputs',{}).values()) if evidence else 0,
                    'reviews':learning,'accepted':accepted},
        'generations':generations,'image_review':review,'style_acceptance':style_acceptance,'usage':store.counters(job),'costs':ledger,
        'target':{'path':info['request']['target'],'sha256':info['request'].get('target_hash')} if info['request'].get('target') else None,
        'elapsed_ms':sum((r[0] or 0) for r in store.db.execute("SELECT elapsed_ms FROM node_runs WHERE job=? AND parent IS NULL",(job,)))}


def export_delivery(store,job):
    from .skill_directory import local_directory, portable_files
    info=store.job(job)
    if info['config'].get('production_workflow_version')==2:
        if info['status']!='completed':raise AgentError('Finish human acceptance before delivering a v2 result')
        if info['config']['learning_only']:
            approved=store.records(job,'accepted_learning')
            latest=max(approved,key=lambda row:row['revision']) if approved else None
            from .codex_skill import selected_export_key
            key=selected_export_key(store,job,latest['sha256']) if latest else None
            skill=store.get(job,'accepted_store_skill_exports',key) if key else None
            if not skill or file_hash(Path(skill['archive']))!=skill['sha256']:raise AgentError('Approved store Skill is absent or has changed')
            return skill | local_directory(skill) | {'flow_complete':True}
        from .image_sets import export_set
        result=export_set(store,job)
        if not result['human_accepted']:raise AgentError('Current image set has no valid acceptance')
        return result|{'archive':result['path'],'flow_complete':True}
    with store.transaction():
        summary=delivery_summary(store,job)
        files={};portable=json.loads(canonical(summary))
        def verified(path,sha):
            data=Path(path).read_bytes()
            if hashlib.sha256(data).hexdigest()!=sha:raise AgentError('Delivery file changed during export')
            return data
        artifact=summary['learning']['artifact']
        if artifact:
            files.update(portable_files(artifact))
            portable['learning']['artifact']={key:value for key,value in artifact.items() if key!='archive'}
            portable['learning']['artifact'].update(directory='visual-style',entry='visual-style/SKILL.md')
        for generation in portable['generations']:
            for index,output in enumerate(generation['outputs'],1):
                name=f"images/{generation['id']}-{index}.png";files[name]=verified(output['path'],output['sha256']);output['path']=name
            if generation.get('composition_id'):
                receipt=store.get(job,'compositions',generation['composition_id'])
                files[f"receipts/{generation['id']}.json"]=(canonical(receipt)+'\n').encode()
                for field in ('reference','mask','background','font'):
                    asset=generation['controlled_selection'].get(field)
                    if asset:
                        name=f"inputs/{generation['id']}-{field}{Path(asset['path']).suffix}";files[name]=verified(asset['path'],asset['sha256']);asset['path']=name
                for index,output in enumerate(generation.get('base_outputs',[]),1):
                    name=f"base/{generation['id']}-{index}.png";files[name]=verified(output['path'],output['sha256']);output['path']=name
                for row in generation.get('production_previews',[]):
                    name=f"layouts/{generation['id']}-{row['kind']}.jpg";files[name]=verified(row['path'],row['sha256']);row['path']=name
        if summary['target']:
            target=summary['target'];path=Path(target['path'])
            if file_hash(path)!=target['sha256']:raise AgentError('Delivery target changed')
            files['target.png']=verified(path,target['sha256']);portable['target']['path']='target.png'
        # Approval snapshots retain their original hashes; they are evidence, never rewritten to claim a new approval.
        files['summary.json']=(canonical(portable)+'\n').encode()
        manifest={'schema_version':1,'job':job,'snapshot_sha256':digest(summary),'files':{k:hashlib.sha256(v).hexdigest() for k,v in sorted(files.items())}}
        files['manifest.json']=(canonical(manifest)+'\n').encode()
        buffer=BytesIO()
        with zipfile.ZipFile(buffer,'w',zipfile.ZIP_DEFLATED) as archive:
            for name,data in sorted(files.items()):
                entry=zipfile.ZipInfo(name,(2026,1,1,0,0,0));entry.compress_type=zipfile.ZIP_DEFLATED;entry.external_attr=0o100644<<16
                archive.writestr(entry,data)
        sha=hashlib.sha256(buffer.getvalue()).hexdigest();directory=store.root/'jobs'/job/'deliveries'/sha
        path=directory/'production-result.zip';atomic_write(path,buffer.getvalue());atomic_write(directory/'summary.json',files['summary.json'])
        result={'archive':str(path),'sha256':sha,'summary':str(directory/'summary.json'),'snapshot_sha256':manifest['snapshot_sha256'],'flow_complete':summary['flow_complete'],'is_mock':summary['is_mock']}
        store.db.execute('INSERT INTO records VALUES(?,?,?,?) ON CONFLICT(job,kind,key) DO NOTHING',(job,'deliveries',sha,canonical(result)))
        return result


def compare_deliveries(store,jobs):
    if len(jobs)<2 or len(set(jobs))!=len(jobs):raise AgentError('Comparison requires at least two distinct runs')
    rows=[delivery_summary(store,job) for job in jobs]
    controls={digest({key:store.job(job)['config'].get(key) for key in ['limits','model_budget','total_token_limit','planning_reference_count','learning_selection','learning_selection_version','learning_selections','learning_selection_reviews','image_budget','execution','text_model','vision_model','width','height','output_count','max_auto_repairs']}) for job in jobs}
    if len(controls)!=1:raise AgentError('Comparison requires identical model, image and budget controls')
    hashes={row['learning']['artifact']['sha256'] for row in rows if row['learning']['artifact']}
    targets=[row['target']['sha256'] for row in rows if row['target']]
    if len(hashes)!=1 or any(not row['learning']['artifact'] for row in rows):raise AgentError('Comparison requires the same frozen skill hash')
    if len(targets)!=len(rows) or len(set(targets))!=len(targets):raise AgentError('Comparison requires distinct target images')
    return {'skill_hash':next(iter(hashes)),'real_effects_validated':False,'runs':[{'job':row['job'],'is_mock':row['is_mock'],'flow_complete':row['flow_complete'],
        'human_accepted':row['human_accepted'],'target_sha256':row['target']['sha256'],'output_count':sum(len(g['outputs']) for g in row['generations']),
        'usage':row['usage'],'elapsed_ms':row['elapsed_ms'],'costs':row['costs']['accounts']} for row in rows],
        'notes':['Semantic fidelity, style quality and usable rate require human evaluation. No synthetic scores were assigned.']}
