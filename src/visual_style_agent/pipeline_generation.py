"""Render only the batch or missing positions explicitly approved in the workbench."""
from io import BytesIO
import json
from pathlib import Path
import uuid

from PIL import Image

from .domain import AgentConfig, AgentError, NeedsInput
from .pipeline_collection import freeze_file, read_receipt
from .pipeline_workers import KEY, authorize, configured, enqueue, set_record
from .service import ServiceError
from .skill_acceptance import check_slot
from .skill_layers import fill_layers, overlay_inputs, preflight_layers, render_layers
from .storage import atomic_write, canonical, digest, file_hash


def publication(store, ident, *, available=False):
    row = store.get(ident,KEY,'result') or {}
    if row.get('state')!='skill_accepted' or available and store.get(ident,KEY,'offline'):
        raise ServiceError(409,'此 Skill 版本未通过验收或已下线')
    handoff = read_receipt(row['distilled'] if 'distilled' in row else
                           json.loads(store.db.execute('SELECT snapshot FROM runs WHERE id=?',(ident,)).fetchone()[0])['distilled'])
    if row['version']!=handoff['skill_sha256'] or read_receipt(row['report'])['skill_sha256']!=row['version']:
        raise ServiceError(409,'验收报告版本冲突')
    root = Path(row['package']['entry']).parent
    return row,handoff,root


def resource(root, name, hashes):
    path = (root/name).resolve()
    if name not in hashes or not path.is_relative_to(root.resolve()) or not path.is_file() or file_hash(path)!=hashes[name]:
        raise AgentError('规则或素材缺失或发生变化 '+name)
    return path


def start(service, source, body):
    store = service.store
    row, handoff, root = publication(store,source['id'],available=True)
    if body.get('version')!=row['version']:raise ServiceError(409,'Skill 版本冲突')
    config = AgentConfig.model_validate(configured(store.root,learning=False))
    if (config.execution=='mock')!=row['is_mock']:raise ServiceError(409,'执行模式与 Skill 不符')
    from .collection_handoff import effect_start_block
    if blocked:=effect_start_block(config):raise ServiceError(409,blocked)
    from .workbench_skill_generation import checked_sample
    if ('sample_id' in body)==('data' in body):raise ServiceError(400,'请选择一张样图或上传一张目标图')
    if 'data' in body:
        target = service.upload_asset({'data':body['data']})
    else:
        from .intake import freeze_image
        target = Path(freeze_image(store.root,str(checked_sample(store.root,body['sample_id'],body.get('sample_sha256')))))
    category = body.get('category')
    if not isinstance(category,str) or not 1<=len(category.strip())<=100:raise ServiceError(400,'请填写目标商品品类')
    bp = json.loads(resource(root,'references/blueprint.json',handoff['files']).read_bytes())
    snap = {k:source['snapshot'][k] for k in ('collection_run','collection','revision')}
    snap.update(publication=source['id'],version=row['version'],target={'path':str(target),'sha256':file_hash(target)},
                category=category,main_count=bp['main_image_count'],total=len(bp['slots']),request_id=uuid.uuid4().hex,
                switches=store.get(source['id'],KEY,'switches',{}),overlays=overlay_inputs(store.root,body,config),
                colors=body.get('colors',[]))
    job = enqueue(store,source,'generation',config.model_dump(),snap)
    set_record(store,job,KEY,'command',{'positions':list(range(1,bp['main_image_count']+1)),'publication':source['id'],'end':bp['main_image_count']})
    return {'run_id':job}


def advance(service, run, action, body):
    store,job,snap = service.store,run['id'],run['snapshot']
    result = store.get(job,KEY,'result') or {}
    batch = result.get('batch') or {}
    if run.get('stage_owner')!='generation' or run['status']!='completed' or batch.get('hash')!=body.get('hash') or not batch:
        raise ServiceError(409,'出图批次已变化，请刷新')
    end = batch['end']
    if action=='continue':
        if end>=snap['total']:raise ServiceError(409,'相册已完成')
        positions = list(range(end+1,min(end+6,snap['total'])+1))
        source = snap['publication']
        end = positions[-1]
    else:
        latest = store.get(snap['collection_run'],KEY,'latest')
        source = latest['run_id']
        positions = [r['position'] for r in batch['slots'] if r['state']=='pending_distill']
        if not positions or any(r['version']==latest['version'] for r in batch['slots'] if r['state']=='pending_distill'):
            raise ServiceError(409,'尚无通过验收的补蒸馏新版')
    publication(store,source,available=True)
    set_record(store,job,KEY,'command',{'positions':positions,'publication':source,'end':end})
    store.db.execute("UPDATE runs SET status='queued',reason=NULL,command=NULL WHERE id=?",(job,))
    store.db.execute("UPDATE jobs SET status='queued',reason=NULL WHERE id=?",(job,))
    return {'run_id':job}


def render_batch(store,run,tools,model):
    job,snap = run['id'],run['snapshot']
    cmd = store.get(job,KEY,'command')
    card,version,root = publication(store,cmd['publication'])
    sha,hashes = card['version'],version['files']
    if run['command'] and run['command']['kind'] in {'reconcile','poll_image'}:
        payload = run['command']['payload']
        existing = store.get(job,'image_operations',payload['stage'],{})
        if existing.get('status')!='succeeded':
            polled = tools.reconcile(**payload)
            if polled['status']=='running':raise NeedsInput('image_pending','图片供应商正在处理本次请求')
    bp = json.loads(resource(root,'references/blueprint.json',hashes).read_bytes())
    categories = json.loads(resource(root,'references/categories.json',hashes).read_bytes())
    target = snap['target']
    if file_hash(Path(target['path']))!=target['sha256']:raise AgentError('目标商品已变更')
    store.put(job,'load_receipts',sha,{'sha256':sha})
    analysis = {}
    if snap['overlays']['use_detected']:
        analysis = model('target-analysis','analyze_target',{'target_asset':target,'brief':snap['category'],
            'read_visible_selling_points':True})
    latest = store.get(job,KEY,'last_batch',{})
    outcomes = {r['position']:r for r in latest.get('slots',[])}
    missing = []
    for n in cmd['positions']:
        store.check_cancel(job)
        entry = bp['slots'][n-1]
        base = {'position':n,'version':sha}
        try:
            slot = json.loads(resource(root,entry['rule'],hashes).read_bytes())
            layout=check_slot(slot,entry,categories['covered'],historical=True)
            references = []
            if not snap['switches'].get(str(n),slot['pure_rules']):
                ref = resource(root,slot['reference'],hashes)
                references.append({'path':str(ref),'sha256':hashes[slot['reference']]})
        except (AgentError,KeyError,TypeError,ValueError) as exc:
            outcomes[n] = base | {'state':'pending_distill','reason':str(exc)}
            missing.append(n)
            continue
        # The provider sees only photographic directions. Overlay geometry stays in the local compositor.
        photo = {k:layout[k] for k in ('subject','crop','whitespace','people','light_direction','light_quality','background','background_kind','light_kind','background_note','light_note','background_color') if k in layout}
        prompt = '按目标商品原图保留商品结构与颜色，仅生成摄影底图，不绘制文字、Logo、色块或卖点卡。'+canonical(
            {'category':snap['category'],'purpose':slot['purpose'],'layout':photo,
             'adaptation':categories['covered'].get(snap['category']) or categories['inferred'].get(snap['category']) or categories.get('inference_method','缺少该类目的适用规则，须人工核对')})
        width,height = tools.config.width,tools.config.height
        try:
            layers = fill_layers(layout,snap | {'target_sha256':target['sha256']},analysis,target=target)
            preflight_layers(layers,width,height)
        except NeedsInput as exc:
            outcomes[n] = base | {'state':'failed','reason':str(exc)}
            continue
        authorize(store,job,'generation','render')
        plan = {'prompt':prompt,'width':width,'height':height,'count':1}
        stage = f'slot-{n:03}-{sha[:12]}'
        payload = {'target_asset':target,'target':target['path'],'reference_images':references,'loaded_hash':sha,'plan':plan}
        prior = store.get(job,'image_operations',stage,{})
        if prior.get('status')=='failed' and not prior.get('retry_authorized'):
            outcomes[n] = base | {'state':'failed','reason':'图片供应商确认该图位失败'}
            continue
        result = tools.generate(stage,payload)['details']['outputs'][0]
        if layers:
            with Image.open(result['path']) as image:
                composed,_ = render_layers(image,layers)
                out = BytesIO()
                composed.save(out,'PNG')
            path = tools.directory/'composed'/(stage+'.png')
            atomic_write(path,out.getvalue())
            result = result | {'path':str(path),'sha256':file_hash(path)}
        outcomes[n] = base | {'state':'ready','output':result}
    batch = {'end':cmd['end'],'total':snap['total'],'slots':[outcomes[n] for n in sorted(outcomes)]}
    output = {'status':'completed','pipeline_state':'batch_ready','batch':batch | {'hash':digest(batch)}}
    if missing:
        directory = tools.directory/'pipeline'/digest(cmd)
        output['repair'] = freeze_file(directory/'redistill-request.json',{'skill_sha256':sha,'slots':missing,
            'reason':[outcomes[n]['reason'] for n in missing],'source':'generation','publication':cmd['publication']})
    return output


def queue_repair(store,run,receipt):
    snap = run['snapshot']
    req = read_receipt(receipt)
    latest = store.get(snap['collection_run'],KEY,'latest')
    parent = json.loads(store.db.execute('SELECT snapshot FROM runs WHERE id=?',(latest['run_id'],)).fetchone()[0])
    version = read_receipt(parent['distilled'])
    if req['skill_sha256']!=latest['version']:
        # A published successor already exists. Only the user's redo may bind it.
        return
    config = json.loads(store.db.execute('SELECT config FROM runs WHERE id=?',(latest['run_id'],)).fetchone()[0])
    new = {k:parent[k] for k in ('collection_run','collection')}
    repair_key = digest([latest['version'],sorted(req['slots'])])
    if not store.get(snap['collection_run'], 'pipeline_repairs',repair_key):
        active=store.db.execute("""SELECT 1 FROM runs WHERE json_extract(snapshot,'$.collection_run')=?
            AND json_extract(snapshot,'$.stage_owner') IN ('distill','acceptance') AND status IN ('queued','running','waiting_input')""",(snap['collection_run'],)).fetchone()
        if active:return
        history=store.get(snap['collection_run'],'skill_lineage',snap['collection_run'],[])
        plan=[{'target':f'slots/slot-{n:02}.json','source':['generation'],'instruction':'补足出图缺位','quotes':[]} for n in sorted(set(req['slots']))]
        from .skill_revision import scope_for
        scope=scope_for(plan)
        round_no=max((r['round'] for r in history),default=0)+1
        receipt=freeze_file(store.root/'jobs'/snap['collection_run']/'pipeline'/f'round-{round_no}'/'plan.json',req | {'plan':plan,'scope':scope})
        new.update(scope_plan=scope,mode='second',parent_sha256=latest['version'],round=round_no)
        child = enqueue(store,run,'distill',config,new | {'revision':version['revision']+1,'attempt':0,
                        'previous':parent['distilled'],'feedback':receipt})
        set_record(store,snap['collection_run'],'pipeline_repairs',repair_key,child)
