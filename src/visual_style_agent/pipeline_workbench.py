"""Read-only workbench projections and version-bound user actions."""
import json
from pathlib import Path

from .model_budget import ModelLedger
from .pipeline_collection import read_receipt
from .pipeline_generation import advance, publication, resource, start
from .pipeline_workers import KEY, set_record
from .service import ServiceError
from .storage import file_hash


def overview(store,real_only):
    rows = store.db.execute("""SELECT r.id,r.status,r.reason,r.snapshot,r.config,b.name
        FROM runs r JOIN brand_tasks t ON t.id=r.task_id JOIN brands b ON b.id=t.brand_id
        WHERE (json_extract(r.snapshot,'$.stage_owner') IS NOT NULL OR json_extract(r.config,'$.platform_options.visual_pipeline')=1
               OR EXISTS(SELECT 1 FROM records s WHERE s.job=r.id AND s.kind='visual_pipeline' AND s.key='result'))
        ORDER BY r.created_at,r.id""")
    result = []
    for row in rows:
        config = json.loads(row['config'])
        if real_only and config['execution']=='mock':continue
        ident = row['id']
        snap = json.loads(row['snapshot'] or '{}')
        rec = store.get(ident,KEY,'result',{}) if row['status'] in ('completed','waiting_input','failed') else {}
        owner = snap.get('stage_owner','collection')
        public = {'id':ident,'root':snap.get('collection_run',ident),'brand':row['name'],'stage_owner':owner,
            'state':rec.get('state',row['status']),'reason':rec.get('reason') or row['reason'],
            'tokens':ModelLedger(store).total_tokens(ident)['used']}
        waiting = store.get(ident,'waiting','current',{})
        if waiting.get('reason')==public['reason']:public['reason']=waiting.get('message',public['reason'])
        if rec.get('review_id') or store.records(ident,'skill_reviews') or store.get(ident,'visual_manual_fields','current') or (owner in ('acceptance','distill') and row['status'] in ('waiting_input','failed')):
            public['review_url']='/skill-review?run='+rec.get('review_job',ident)
        if rec.get('report') and not rec.get('package'):
            failure=read_receipt(rec['report'])
            public['failed_checks']=[{'name':layer['name'],'reason':layer['reason']} for layer in failure['layers'] if not layer['passed']]
        if rec.get('package'):
            _,handoff,root = publication(store,ident)
            report = root/'FIDELITY.md'
            if file_hash(report)!=rec['fidelity_sha256']:raise ServiceError(409,'验收报告已变化')
            public.update(version=rec['version'],offline=bool(store.get(ident,KEY,'offline')),
                fidelity=report.read_text(),main_count=len(handoff['slots']),switches=store.get(ident,KEY,'switches',{}))
        if batch:=rec.get('batch'):
            public['batch'] = {k:batch[k] for k in ('end','total','hash')} | {'slots':[
                {k:v for k,v in r.items() if k!='output'} | ({'image':f"/v1/workbench/pipeline/{ident}/images/{r['position']}"} if r.get('output') else {})
                for r in batch['slots']]}
            latest = store.get(public['root'],KEY,'latest',{})
            public['can_redo'] = bool(latest) and not store.get(latest['run_id'],KEY,'offline') and any(
                s['state']=='pending_distill' and s['version']!=latest['version'] for s in batch['slots'])
        result.append(public)
    return result


def action(service,ident,kind,body):
    store = service.store
    run = service.scheduler.run(ident)
    if kind in {'continue','redo'}:return 202,advance(service,run,kind,body)
    row,handoff,root = publication(store,ident,available=kind!='offline')
    if body.get('version')!=row['version']:raise ServiceError(409,'Skill 版本冲突')
    if kind=='generate':return 202,start(service,run,body)
    if kind=='offline':
        set_record(store,ident,KEY,'offline',True)
    elif kind=='reference':
        n,pure = body.get('position'),body.get('pure_rules')
        if type(n)!=int or not 1<=n<=len(handoff['slots']) or type(pure)!=bool:
            raise ServiceError(400,'图位或参考图开关无效')
        if not pure:resource(root,f'references/images/slot-{n:02}.jpg',handoff['files'])
        set_record(store,ident,KEY,'switches',store.get(ident,KEY,'switches',{}) | {str(n):pure})
    else:raise ServiceError(404,'未知操作')
    return 200,{'version':row['version']}


def download(store,ident,position=None):
    row = store.get(ident,KEY,'result',{})
    if position is None:
        publication(store,ident)
        asset = {'path':row['package']['archive'],'sha256':row['package']['sha256']}
    else:
        slot = next((s for s in row.get('batch',{}).get('slots',[]) if str(s['position'])==position),{})
        asset = slot.get('output')
    if not asset:raise ServiceError(404,'文件不存在')
    path = Path(asset['path']).resolve()
    if not path.is_relative_to(store.root/'jobs'/ident) or file_hash(path)!=asset['sha256']:
        raise ServiceError(409,'工作台文件与回执不符')
    return path
