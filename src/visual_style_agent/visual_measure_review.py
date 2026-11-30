"""One explicitly authorized image/field review of a settled workbench batch."""
import json
import re
from typing import Literal

from pydantic import ValidationError

from .domain import AgentError, MeasuredFrame, StrictModel, VisualMeasure
from .model_audit import record
from .storage import canonical, digest


class ProductViewReview(StrictModel):
    is_mock: bool
    image_id: str
    product_views: list[Literal['front','side','back']]


class EnumReview(StrictModel):
    is_mock: bool
    image_id: str
    value: str | list[str]


def recover_measured_frames(store, job, key, sources):
    """Recover independently valid frames from fully received retries of the same image batch."""
    bindings = [(source['image_id'], source['sha256']) for source in sources]
    stage = store.db.execute('SELECT task,input_hash,status FROM stages WHERE job=? AND key=?', (job,key)).fetchone()
    if not stage or stage['task'] != 'visual_measure' or stage['status'] == 'succeeded':
        return None
    calls = list(store.db.execute('SELECT id,model,status,receipt FROM model_calls WHERE job=? AND stage=? ORDER BY rowid', (job,key)))
    if len(calls) < 2 or any(call['status'] != 'settled' or not call['receipt'] or call['model'] != calls[0]['model'] for call in calls):
        return None
    config = store.job(job)['config']
    mock = config['execution'] == 'mock'
    frames, origins, observations = {}, {}, {}
    for call in calls:
        request = store.get(job,'model_request_inputs',call['id'],{})
        saved = store.get(job,'provider_responses',call['id'],{})
        if (request.get('input_hash') != stage['input_hash'] or saved.get('stage') != key
                or saved.get('model') != call['model'] or saved.get('stop_reason') != 'stop'
                or [(a.get('asset_id'),a.get('source_sha256')) for a in request.get('image_resources',[])] != bindings):
            continue
        try:
            text = saved['text'].strip()
            fence = re.fullmatch(r'```(?:json)?\s*\n(.*?)\n```',text,re.S|re.I)
            raw = json.loads(fence[1] if fence else text)
        except (KeyError, ValueError):
            continue
        if (not isinstance(raw,dict) or set(raw) != {'frames','is_mock'} or raw['is_mock'] is not mock
                or not isinstance(raw['frames'],list) or not all(isinstance(f,dict) for f in raw['frames'])
                or [f.get('image_id') for f in raw['frames']] != [i for i,_ in bindings]):
            continue
        for frame in raw['frames']:
            ident = frame['image_id']
            if ident in frames:
                continue
            origin = {'call_id':call['id'],'response_sha256':digest(saved)}
            observations.setdefault(ident,[]).append((frame,origin))
            try:
                measured = MeasuredFrame.model_validate(frame)
            except ValidationError:
                continue
            frames[ident] = measured
            origins[ident] = origin
    # Each of these measurements applies to the complete bound image. Labels and people have
    # positional identities within a reply and cannot be exchanged between independent replies.
    independent={'role','purpose','background_kind','light_kind','crop','product_views'}
    for ident, attempts in observations.items():
        for frame, origin in attempts:
            if ident in frames:break
            try:
                MeasuredFrame.model_validate(frame)
            except ValidationError as error:
                paths=[e['loc'] for e in error.errors()]
            else:
                break
            if not all(len(p)>=2 and p[0]=='layout' and p[1] in independent for p in paths):continue
            needed={p[1] for p in paths}
            for donor, donor_origin in attempts:
                layout=donor.get('layout',{})
                if donor is frame or not isinstance(layout,dict) or not needed.issubset(layout):continue
                try:
                    measured=MeasuredFrame.model_validate(frame | {'layout':frame['layout'] | {k:layout[k] for k in needed}})
                except ValidationError:
                    continue
                frames[ident]=measured
                origins[ident]=origin | {'fields':{k:donor_origin for k in sorted(needed)}}
                break
    if len(frames) != len(bindings):
        return None
    result = VisualMeasure(is_mock=mock, frames=[frames[i] for i,_ in bindings]).model_dump()
    with store.transaction():
        store.check_owner()
        updated=store.db.execute("UPDATE stages SET status='succeeded',result=? WHERE job=? AND key=? AND input_hash=? AND status!='succeeded'",
                                 (canonical(result),job,key,stage['input_hash']))
        if not updated.rowcount:return store.cached_stage(job,key,stage['input_hash'])
        record(store,job,'visual_measure_frame_receipts',key,{'input_hash':stage['input_hash'],'origins':origins,'result_sha256':digest(result)})
    return result


def enum_issue(raw):
    try:VisualMeasure.model_validate(raw)
    except ValidationError as error:issues=error.errors()
    else:return None
    if len(issues)!=1 or issues[0]['type']!='literal_error':return None
    path=issues[0]['loc']
    if len(path)<4 or path[0]!='frames' or not isinstance(path[1],int) or path[2]!='layout':return None
    if isinstance(path[-1],int):path=path[:-1]
    schema=VisualMeasure.model_json_schema()
    node=schema
    for part in path:
        if '$ref' in node:node=schema['$defs'][node['$ref'].split('/')[-1]]
        node=node['items'] if isinstance(part,int) else node['properties'][part]
    if not node.get('items',node).get('enum'):return None
    return path[1],list(path[2:]),node


def enum_review_grant(store,job,key,call):
    policy=store.get(job,'visual_enum_review_policy','current')
    if not policy:return None
    previous=store.get(job,'visual_enum_reviews',call)
    if previous:return previous
    rows=store.db.execute('SELECT id,status,receipt,model FROM model_calls WHERE job=? AND stage=? ORDER BY rowid',(job,key)).fetchall()
    saved=store.get(job,'provider_responses',call,{})
    if (len(rows)!=3 or rows[-1]['id']!=call or any(r['status']!='settled' or not r['receipt'] for r in rows)
            or saved.get('model')!=policy['model'] or saved.get('stage')!=key or saved.get('stop_reason')!='stop'):
        return None
    try:raw=json.loads(saved['text'])
    except ValueError:return None
    issue=enum_issue(raw)
    if not issue:return None
    index,field,schema=issue
    request=store.get(job,'model_request_inputs',call)
    stage=store.db.execute('SELECT task,input_hash,status FROM stages WHERE job=? AND key=?',(job,key)).fetchone()
    if not stage or stage['task']!='visual_measure' or stage['input_hash']!=request['input_hash'] or stage['status']=='succeeded':return None
    resource=request['image_resources'][index]
    if raw['frames'][index]['image_id']!=resource['asset_id']:raise AgentError('枚举复核图与来源位置不一致')
    grant={'call':call,'stage':key,'review_stage':key+'-enum-'+digest(call)[:12],'input_hash':request['input_hash'],
           'response_hash':digest(saved),'index':index,'image_id':resource['asset_id'],'image_hash':resource['source_sha256'],
           'output_tokens':512,'field':field,'schema':schema,'authorization':digest(policy)}
    record(store,job,'visual_enum_reviews',call,grant)
    return grant


def authorize_enum_reviews(scheduler,job,call,note):
    store=scheduler.store
    with store.transaction():
        run=scheduler.run(job)
        latest=store.db.execute('SELECT id,stage FROM model_calls WHERE job=? ORDER BY rowid DESC LIMIT 1',(job,)).fetchone()
        if (not note.strip() or run['snapshot'].get('stage_owner')!='distill' or run['status']!='waiting_input'
                or run['reason'] not in {'stage_retry_exhausted','model_output_invalid'} or not latest or latest['id']!=call):
            raise AgentError('枚举复核授权需要同一任务最新的校验失败')
        policy={'source_call':call,'model':run['config']['vision_model']['model_id'],'note':note,
                'required_batch_calls':3,'max_reviews_per_batch':1,'output_tokens':512}
        record(store,job,'visual_enum_review_policy','current',policy)
        if not enum_review_grant(store,job,latest['stage'],call):raise AgentError('原批次不符合单枚举复核条件')
        store.db.execute("UPDATE runs SET status='queued',reason=NULL,next_run_at=0,command=NULL WHERE id=?",(job,))
        store.db.execute("INSERT INTO events(job,stage,type,data) VALUES(?,?,?,?)",(job,latest['stage'],'single_enum_reviews_authorized',canonical(policy)))
        return policy


def authorize_view_review(scheduler,job,call,note):
    store=scheduler.store
    with store.transaction():
        prior=store.get(job,'visual_view_review','current')
        if prior and prior['call']==call:return prior
        run=scheduler.run(job)
        row=store.db.execute('SELECT * FROM model_calls WHERE job=? ORDER BY rowid DESC LIMIT 1',(job,)).fetchone()
        saved=store.get(job,'provider_responses',call,{})
        request=store.get(job,'model_request_inputs',call,{})
        if (not note.strip() or prior or run['snapshot'].get('stage_owner')!='distill'
                or (run['status'],run['reason'])!=('waiting_input','stage_retry_exhausted')
                or not row or row['id']!=call or row['status']!='settled' or not row['receipt']
                or saved.get('stop_reason')!='stop' or saved.get('stage')!=row['stage']
                or saved.get('model')!=run['config']['vision_model']['model_id']
                or store.db.execute("SELECT 1 FROM model_calls WHERE job=? AND status!='settled'",(job,)).fetchone()):
            raise AgentError('单图复核需要已结算且已用完重试的原测量')
        stage=store.db.execute('SELECT * FROM stages WHERE job=? AND key=?',(job,row['stage'])).fetchone()
        if not stage or stage['task']!='visual_measure' or stage['input_hash']!=request.get('input_hash') or stage['status']=='succeeded':
            raise AgentError('单图复核无法绑定原图组')
        raw=json.loads(saved['text'])
        try:VisualMeasure.model_validate(raw)
        except ValidationError as error:
            issues=error.errors()
            loc=issues[0]['loc']
            if len(issues)!=1 or len(loc)!=5 or loc[0]!='frames' or loc[2:4]!=('layout','product_views') or issues[0]['type']!='literal_error':
                raise AgentError('仅支持复核一张图的视角枚举错误') from error
        else:raise AgentError('原测量已通过格式校验')
        index=loc[1]
        image_id=raw['frames'][index]['image_id']
        resource=request['image_resources'][index]
        if resource['asset_id']!=image_id:raise AgentError('复核图与原图的编号不一致')
        grant={'call':call,'stage':row['stage'],'review_stage':row['stage']+'-views-'+digest(call)[:12],
               'input_hash':stage['input_hash'],'response_hash':digest(saved),'index':index,'image_id':image_id,
               'image_hash':resource['source_sha256'],'output_tokens':512,'note':note}
        record(store,job,'visual_view_review','current',grant)
        store.db.execute("UPDATE runs SET status='queued',reason=NULL,next_run_at=0,command=NULL WHERE id=?",(job,))
        store.db.execute("INSERT INTO events(job,stage,type,data) VALUES(?,?,?,?)",(job,row['stage'],'single_view_review_authorized',canonical(grant)))
        return grant


def apply_view_review(runtime,grant,payload,input_hash,saved):
    store,job=runtime.store,runtime.job
    source=payload['sources'][grant['index']]
    if (digest(saved)!=grant['response_hash'] or input_hash!=grant['input_hash'] or
            (source['image_id'],source['sha256'])!=(grant['image_id'],grant['image_hash'])):
        raise AgentError('单图复核依据与原图组不一致')
    raw=json.loads(saved['text'])
    if 'field' in grant:
        target=raw['frames'][grant['index']]
        for part in grant['field'][:-1]:target=target[part]
        field=grant['field'][-1]
        answer=runtime.run(grant['review_stage'],'visual_measure',{'sources':[source],'enum_review':grant['call'],
            'field':grant['field'],'previous_observation':target,'allowed':grant['schema'],
            'instruction':'根据原图及该元素的定位，只复核指定字段。用允许的枚举值作答，返回 image_id、is_mock 和 value。'})
        target[field]=answer['value']
    else:
        answer=runtime.run(grant['review_stage'],'visual_measure',{'sources':[source],'product_view_review':grant['call'],
            'instruction':'仅复核这一张图片的成衣可见朝向。按 schema 返回 image_id、product_views 和 is_mock。'
                '清晰可辨的成衣正面、侧面、背面分别对应 front、side、back。无法判定朝向时返回空数组。'})
        raw['frames'][grant['index']]['layout']['product_views']=answer['product_views']
    result=runtime.validate_result('visual_measure',raw,payload)
    if result['is_mock']!=answer['is_mock']:raise AgentError('单图复核来源与原批不一致')
    with store.transaction():
        record(store,job,'visual_view_review_result',grant['call'],{'grant':grant,'answer':answer,'result_sha256':digest(result)})
        store.stage_done(job,grant['stage'],result)
    return result
