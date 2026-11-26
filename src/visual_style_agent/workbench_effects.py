"""Effect-run projections and item-scoped target assets."""
from decimal import Decimal
import json
import re
from urllib.parse import quote

from .model_audit import billed_amount
from .model_budget import ModelLedger
from .service import ServiceError
from .workbench_reasons import reason_fields


STAGES = {
    'prepare':'准备出图任务','reuse':'加载已通过的 Skill','task_input':'检查商品图',
    'production_input':'准备生成素材','analyze_target':'分析商品图','set_plan':'规划效果图',
    'set_select':'选择图位','plan':'准备图位方案','generate':'生成效果图','evaluate':'检查图片保真',
    'evaluate_style':'核对风格','set_advance':'保存图位结果','set_finish':'检查整组效果图',
    'evaluate_set':'检查整组效果图','set_review':'等待效果图审核','batch_review':'主图已生成，等待确认是否继续',
    'retry_input':'等待返修',
}
REVIEW_REASONS={'image_set_review','image_batch_review'}
LIBRARY_GENERATION='workbench_skill_generation'


def registered_effects(store):
    """Return independent runs and all retained collection-linked runs by run ID."""
    rows = store.db.execute("""SELECT NULL AS item,1 AS current,data FROM records WHERE kind=? AND key='current'
        UNION ALL SELECT job,1,data FROM records WHERE kind='collection_control' AND key='effect'
        UNION ALL SELECT records.job,0,history.value FROM records,json_each(records.data) AS history
            WHERE records.kind='collection_control' AND records.key='effect_history'""", (LIBRARY_GENERATION,))
    effects = {}
    for row in rows:
        effect = json.loads(row['data'])
        effects.setdefault(effect['run_id'], (row['item'], bool(row['current']), effect))
    return effects


def target_url(item, sha):
    return f'/v1/workbench/items/{quote(item,safe="")}/effect-assets/{sha}'


def target_path(service, item, sha):
    from .workbench_collection import CONTROL, row_for
    row=row_for(service.store,item)
    if not row or row['status']=='removed':raise ServiceError(404,'找不到该采集任务。')
    store=service.store
    registered=store.get(item,'effect_assets',sha)
    current=store.get(item,CONTROL,'effect',{})
    history=store.get(item,CONTROL,'effect_history',[])
    if not registered and not any(effect.get('target_sha256')==sha for effect in [current,*history]):
        raise ServiceError(404,'找不到该任务的商品图。')
    return service.asset_path(sha)


def assets(service,item):
    from .workbench_collection import CONTROL, row_for
    from .workbench_history import WorkbenchHistory
    row=row_for(service.store,item)
    if not row or row['status']=='removed':raise ServiceError(404,'找不到该采集任务。')
    store=service.store
    result={}
    current=store.get(item,CONTROL,'effect',{})
    for sha in [current.get('target_sha256'),*(r['sha256'] for r in store.records(item,'effect_assets'))]:
        if not sha:continue
        try:target_path(service,item,sha)
        except ServiceError:continue
        result[sha]={'id':sha,'target_asset':sha,'url':target_url(item,sha),'kind':'uploaded',
                     'title':'上次选择的商品图' if sha==current.get('target_sha256') else '已上传商品图'}
    for album in WorkbenchHistory(store.root).index().get('albums',[]):
        if album['kind']!='generated':continue
        for group in album['groups']:
            for image in group['images']:
                url=image['url']
                if not url.startswith('/v1/workbench/history/') or not url.endswith(('.png','.jpg')):continue
                name=url.rsplit('/',1)[-1]
                result.setdefault(name[:-4],{'id':name[:-4],'history_image':name,'url':url,
                                             'kind':'history','title':image['caption']})
    return list(result.values())


def effect_snapshot(store,item,effect,*,include_versions=False):
    from .workbench_data import artifact_url
    job=effect['run_id']
    run=store.db.execute('SELECT * FROM runs WHERE id=?',(job,)).fetchone()
    if not run:return None
    ledger=ModelLedger(store)
    usage=ledger.snapshot(job)
    amount=0
    for call in usage['calls']:
        meta=store.get(job,'model_call_details',call['id'],{})
        if meta.get('cost') is not None:amount+=meta['cost']
        elif call['receipt']:amount+=billed_amount(call['reservation'],call['receipt'])
    uncertain=sum(call['status'] in {'reserved','unknown'} for call in usage['calls'])
    config=json.loads(run['config'])
    currency=(config.get('model_budget') or {}).get('currency','credit')
    meta=store.db.execute("""SELECT node_key,metadata FROM node_runs WHERE job=? AND status='running'
        ORDER BY started_at DESC,attempt DESC LIMIT 1""",(job,)).fetchone()
    active=(json.loads(meta['metadata'] or '{}').get('task') or meta['node_key'].split('/')[-1]) if meta else None
    reviews=sorted(store.records(job,'image_set_reviews'),key=lambda row:row['snapshot'].get('revision',1))
    verdicts=[store.get(job,'image_set_verdicts',review['id'],{}) for review in reviews]
    command=json.loads(run['command'] or '{}')
    queued_repair=command.get('kind')=='image_set_decision' and command.get('payload',{}).get('decision',{}).get('action')=='changes'
    verdict=(verdicts[-1].get('decision') or {}).get('action') if verdicts else None
    repairing=(queued_repair or verdict=='changes') and run['status'] in {'queued','running','waiting_input','cancelling'}
    if run['status']=='waiting_input' and run['reason'] in REVIEW_REASONS and not queued_repair:repairing=False
    registered=store.records(job,'image_set_outputs')
    report=store.get(job,'image_set_reports','current',{})
    from .image_sets import BATCHES,BATCH_LABELS,current_plan
    plan=report.get('plan') or current_plan(store,job) or {}
    own_slots={r['batch']:r['plan']['slots'] for r in store.records(job,'image_set_plans') if r.get('batch')}
    batches=[name for name in BATCHES if name in own_slots]
    expected_slots=plan.get('slots',[])
    slot_positions={slot['id']:slot['position'] for slot in expected_slots}
    slot_titles={slot['id']:slot['title'] for slot in expected_slots
                 if plan.get('album_sha256') or any(ident.startswith('skill-main:') for ident in slot.get('source_occurrence_ids',[]))}
    sizes={}
    latest={}
    for generation in store.records(job,'generation_runs'):
        image_plan=generation.get('plan') or {}
        for asset in generation['outputs']:
            sizes[asset['sha256']]=(image_plan.get('width'),image_plan.get('height'))
        match=re.fullmatch(r'generation-(\d+)-attempt-(\d+)-slot-(.+)',generation['id'])
        if not match:continue
        revision,attempt,slot=match.groups()
        version=(int(revision),int(attempt))
        if slot in slot_positions and (slot not in latest or latest[slot][0]<version):
            latest[slot]=(version,generation['outputs'])

    def output_view(asset,slot,position):
        width,height=sizes.get(asset['sha256'],(config.get('width'),config.get('height')))
        return {'sha256':asset['sha256'],'url':artifact_url(job,asset['sha256']),'slot':slot,
                'position':position,'width':asset.get('width') or width,'height':asset.get('height') or height,
                **({'title':slot_titles[slot]} if slot in slot_titles else {})}

    by_slot={row['slot']['id']:[output_view(asset,row['slot']['id'],row['slot']['position']) for asset in row['outputs']]
             for row in registered}
    for asset in report.get('ordered_outputs',[]):
        by_slot.setdefault(asset['slot_id'],[output_view(asset,asset['slot_id'],asset['position'])])
    revisions={row['slot']['id']:row.get('revision',1) for row in registered}
    for slot,(version,assets) in latest.items():
        if slot not in by_slot or (run['status']!='completed' and version[0]>revisions.get(slot,1)):
            by_slot[slot]=[output_view(asset,slot,slot_positions[slot]) for asset in assets]
    outputs=sorted((asset for group in by_slot.values() for asset in group),key=lambda asset:asset['position'])
    slots_done=len({image['slot'] for image in outputs})
    if repairing:
        decision=(command.get('payload',{}).get('decision') if queued_repair else verdicts[-1].get('decision')) or {}
        remaining=set(decision.get('slots',{}))
        previous_revision=reviews[-1]['snapshot'].get('revision',1) if reviews else 1
        repaired=sum(row['slot']['id'] in remaining and row.get('revision',1)>previous_revision for row in registered)
        progress={'done':repaired,'total':len(remaining) or None}
    else:
        progress={'done':slots_done,'total':len(expected_slots) or None}
        if batches:
            # Batched sets count only the batch being produced, e.g. 主图 3/6.
            own=own_slots[batches[-1]];ids={slot['id'] for slot in own}
            progress={'done':len({image['slot'] for image in outputs} & ids),'total':len(own),'batch':batches[-1],
                      'label':BATCH_LABELS[batches[-1]]}
    if not active:
        stage={'queued':'排队等待','cancelling':'正在停止','failed':'执行失败','cancelled':'已取消',
               'completed':'执行结束','waiting_input':'等待处理'}.get(run['status'],'准备处理')
        if run['reason']=='image_set_review':stage=STAGES['set_review']
        if run['reason']=='image_batch_review':stage=STAGES['batch_review']
        if run['reason']=='image_pending':stage=STAGES['generate']
    else:stage=STAGES.get(active,'执行当前图位')
    time=store.db.execute('SELECT MIN(started_at) FROM node_runs WHERE job=?',(job,)).fetchone()[0]
    finished=None
    if run['status'] in {'failed','completed','cancelled'}:
        finished=store.db.execute("SELECT MAX(created_at) FROM change_events WHERE run_id=? AND kind='run'",(job,)).fetchone()[0]
    sha=effect.get('target_sha256')
    url = target_url(item,sha) if item else f'/v1/workbench/runs/{quote(job,safe="")}/target'
    result={'run_id':job,'status':run['status'],'reason':run['reason'],**reason_fields(run['reason']),
            'verdict':verdict,'repairing':repairing,'stage':stage,'progress':progress,'used_tokens':usage['total_tokens']['used'],
            'image_calls':store.counters(job).get('image_calls',0),'cost':str(Decimal(amount)/1_000_000_000),
            'currency':currency,'cost_pending':uncertain,'outputs':outputs,'output_count':slots_done,
            'target':{'sha256':sha,'url':url} if sha else None,'product_info':effect.get('product_info'),
            'skill_sha256':effect.get('skill_sha256'),'created_at':effect.get('created_at') or run['created_at'],
            'started_at':time,'finished_at':finished,'version':store.version('run',job)}
    if include_versions:
        if plan.get('album_sha256'):
            sources={row['occurrence_id']:row['sha256'] for row in store.records(job,'image_set_sources')}
            result['album_slots']=[{'id':slot['id'],'title':slot['title'],'position':slot['position'],'blocked_reason':slot['blocked_reason'],
                'reference_url':artifact_url(job,sources[slot['source_occurrence_ids'][0]]) if slot['source_occurrence_ids'][0] in sources else None,
                'output':next(iter(by_slot.get(slot['id'],[])),None),
                'overlays':[{'kind':layer['kind'], 'content':layer.get('content')} for layer in slot.get('overlay_layers',[])]}
                for slot in expected_slots]
        result['revisions']=[{'revision':review['snapshot'].get('revision',1),'verdict':v.get('decision',{}).get('action'),
            'outputs':[output_view(asset,asset['slot_id'],asset.get('position')) for asset in
                       review['snapshot']['report']['ordered_outputs']]} for review,v in zip(reviews,verdicts)]
    return result


def batch_slots(store,job,row):
    """Each planned slot of a batch review beside its source-album image, for side-by-side confirmation."""
    from .workbench_data import artifact_url
    report=row['snapshot']['report']
    outputs={r['slot_id']:r for r in report['ordered_outputs']}
    sources={r['occurrence_id']:r for r in store.records(job,'image_set_sources')}
    result=[]
    for slot in report['plan']['slots']:
        source=next((sources[i] for i in slot['source_occurrence_ids'] if i in sources),None)
        output=outputs.get(slot['id'])
        result.append({'slot':slot['id'],'position':slot['position'],'title':slot['title'],
                       'blocked_reason':slot['blocked_reason'],
                       'source_url':artifact_url(job,source['sha256']) if source else None,
                       'output_url':artifact_url(job,output['sha256']) if output else None})
    return result
