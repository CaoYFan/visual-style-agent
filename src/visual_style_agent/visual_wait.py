"""Bind a field-level repair choice to the exact waiting snapshot."""
import re
import time

from .domain import BACKGROUND_LABELS
from .storage import digest


def preserve_field(before,after):
    scene_names=(*BACKGROUND_LABELS.values(),'雪景','白底','浅灰','浅色影棚','深色影棚','金属')
    names={name for name in scene_names if name in before}
    names.update(re.findall(r'商品\s*\d+(?:\s*[、与和及]\s*\d+)*',before))
    missing=sorted(k for k in names if k not in after)
    if len(after)<.7*len(before) or missing:
        raise ValueError(f'内容保留检查未通过：{len(before)} 字变为 {len(after)} 字，缺少'+('、'.join(missing) or '足够的原段内容')+'。请定向重写该字段。')


def choices(notice):
    copy=notice.get('copy_hits')
    if copy:
        return [('exclude','排除来源文案（推荐）'),('keep','保留版式，商品参数仅作取证')]
    return [('retry','交给 Agent 重新蒸馏该段（推荐）')]


def resolve(store,job,fingerprint,choice,*,via,actor=None):
    from .service import ServiceError
    from .pipeline_workers import set_record
    with store.transaction():
        notice=store.get(job,'visual_manual_fields','current')
        run=store.db.execute('SELECT status,reason FROM runs WHERE id=?',(job,)).fetchone()
        if not notice or digest(notice)!=fingerprint or not run or tuple(run)!=('waiting_input','visual_manual_fields'):
            raise ServiceError(409,'此等待项已更新，请刷新后查看当前问题。')
        if choice not in dict(choices(notice)) or via not in ('页面','CLI'):
            raise ServiceError(400,'请选择当前等待项提供的处理方式。')
        result={'stage':notice.get('stage'),'task':notice['task'],'choice':choice,'resolved_by':actor or ('user' if via=='页面' else 'agent'),
                'method':via,'at':time.time(),'wait_hash':fingerprint,'field_errors':notice['field_errors']}
        if choice=='keep':
            set_record(store,job,'visual_product_parameters',fingerprint,{'terms':notice['copy_hits'],'scope':'商品取证'})
        set_record(store,job,'visual_wait_history',fingerprint,result)
        set_record(store,job,'visual_wait_choice','current',result)
        store.db.execute("DELETE FROM records WHERE job=? AND kind='visual_manual_fields' AND key='current'",(job,))
        store.db.execute("UPDATE runs SET status='queued',reason=NULL,next_run_at=0,command=NULL WHERE id=?",(job,))
        return {'run_id':job,'status':'queued'}


def copy_fields(result,checker):
    paths={}
    def visit(value,path):
        if isinstance(value,str):
            terms=checker.matches(value)
            if terms:paths[path]=terms
        elif isinstance(value,list):
            for index,child in enumerate(value):visit(child,path+(index,))
        elif isinstance(value,dict):
            for key,child in value.items():
                if key!='evidence':visit(child,path+(key,))
    visit(result,())
    return paths


def repair_copy_fields(original,revised,paths):
    from copy import deepcopy
    result=deepcopy(original)
    for path in paths:
        if path[0]=='principles':
            i=path[1]
            if i>=len(revised['principles']) or revised['principles'][i]['evidence']!=original['principles'][i]['evidence']:
                raise ValueError(f'原则 {i+1} 的定向修正必须保留原证据及顺序')
        old,new=result,revised
        try:
            for key in path[:-1]:old,new=old[key],new[key]
            value=new[path[-1]]
            if not isinstance(value,str) or not value.strip():raise ValueError('缺少字段文字')
            preserve_field(old[path[-1]],value)
            old[path[-1]]=value
        except (IndexError,KeyError,TypeError,ValueError) as error:
            raise ValueError('.'.join(map(str,path))+' '+str(error)) from error
    return result


def completed_wait(store,job,notice):
    if not notice:return
    from .pipeline_workers import set_record
    fingerprint=digest(notice)
    with store.transaction():
        if not store.get(job,'visual_wait_history',fingerprint):
            set_record(store,job,'visual_wait_history',fingerprint,{'resolved_by':'agent','method':'自动','at':time.time(),
                       'stage':notice.get('stage'),'task':notice['task'],'wait_hash':fingerprint})
        store.db.execute("DELETE FROM records WHERE job=? AND kind='visual_manual_fields' AND key='current'",(job,))
