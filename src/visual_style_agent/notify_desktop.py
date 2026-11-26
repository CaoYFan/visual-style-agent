import hashlib
import json
import logging
import os
from html import escape
from pathlib import Path
import re
import subprocess
import sys
import time
import unicodedata
from datetime import datetime
from types import SimpleNamespace
from urllib.parse import parse_qs, urlencode, urlsplit

from .storage import atomic_write
from .workbench_reasons import reason_text


MESSAGES={
    'login':'请在专用浏览器窗口扫码登录',
    'platform_restricted':'账号访问受限，采集已停止',
    'captcha':'请在专用浏览器窗口手动完成验证',
    'authorization':'请检查本地服务授权',
    'final_acceptance':'请在工作台完成最终质检',
    'image_batch_review':'主图已生成，请确认是否继续生成详情图',
    'learning_review':'候选 Skill 已产出，等待审核',
    'budget_exhausted':'已暂停：模型或本地预算不足',
    'stage_budget_exceeded':'已暂停：当前阶段预算不足',
    'stage_forecast_exceeded':'已暂停：预计用量超出已配置额度',
    'stage_cost_deviation':'已暂停：实际用量超出阶段预测',
    'model_call_overrun':'已暂停：单次模型调用超出预留',
    'model_budget_unknown':'已暂停：模型用量待对账',
    'model_output_truncated':'已暂停：模型输出被截断',
    'stage_retry_exhausted':'已暂停：当前节点已用完重试额度',
    'redo_limit_reached':'已停止：达到返修轮数上限',
    'link_invalid':'商品链接无法使用，请更换链接',
    'model_switch':'请确认变更蒸馏模型及预计费用',
    'learning_incomplete':'模型未补全覆盖声明，请检查缺失项目',
}

ACTIONS = {
    'collect_failed':'请检查采集状态或商品链接',
    'distill_paused':'请查看蒸馏暂停原因',
    'skill_review':'请在工作台审核候选 Skill',
    'distill_ended':'可使用同一份商品集合重新蒸馏',
    'ready_to_generate':'请在工作台选择商品图并生成效果图',
    'effect_review':'请在工作台审核参考效果图',
    'effect_batch_review':'主图已生成，请在工作台确认是否继续生成详情图',
    'effect_rejected':'可在工作台重新生成参考效果图',
    'effect_failed':'请检查出图失败原因', 'effect_paused':'请查看出图暂停原因',
    'effect_cancelled':'可在工作台重新生成参考效果图',
}


def clean_name(title):
    forbidden = '/\\:*?"<>|'
    cleaned = ''.join(c for c in title if c not in forbidden and not unicodedata.category(c).startswith('C'))
    return re.sub(r'\s+', '-', cleaned).strip('- .')[:60].rstrip('- .') or '采集任务'


def owner_item(store, ident, batch=False):
    from .collection_handoff import EFFECT, HANDOFF
    from .workbench_collection import CONTROL, ROWS
    relation = 'i.batch_id' if batch else 'i.run_id'
    direct = store.db.execute(ROWS + f" AND {relation}=? AND i.status!='removed'", (ident,)).fetchone()
    if direct:return direct
    field = '$.batch_id' if batch else '$.run_id'
    if not batch:
        local = store.db.execute('SELECT batch_id FROM batch_items WHERE run_id=?', (ident,)).fetchone()
        if local:return owner_item(store, local[0], batch=True)
    item = store.db.execute("""SELECT job FROM records WHERE kind=? AND
        ((key=? AND json_extract(data,?)=?) OR (key=? AND json_extract(data,'$.batch_id')=?)
        OR (key IN ('distill_history','effect_history') AND EXISTS(SELECT 1 FROM json_each(data) h WHERE json_extract(h.value,?)=?)))""",
        (CONTROL, EFFECT, field, ident, HANDOFF, ident, field, ident)).fetchone()
    return store.db.execute(ROWS + " AND i.id=? AND i.status!='removed'", (item[0],)).fetchone() if item else None


def desktop_notice(ident,event,*,execution,occurrence='',run=False,store=None,invalid_links=()):
    if execution=='mock' or os.environ.get('VSA_DESKTOP_NOTIFY_ENABLED')=='0' or store is None:return False
    configured = os.environ.get('VSA_DESKTOP_NOTIFY_DIR')
    if not configured and sys.platform!='darwin':return False
    directory = Path(configured).expanduser() if configured else Path.home()/'Desktop'
    from .workbench_collection import CONTROL, record
    from .workbench_data import CHAIN_LABELS, WorkbenchView, chain_state, read_checkpoint
    item = owner_item(store, ident, batch=not run)
    if not item:return False
    item_id, collection_run = item['id'], item['run_id']
    port = os.environ.get('VSA_WORKBENCH_PORT', '8765')
    if not re.fullmatch(r'[0-9]{1,5}', port) or not 1<=int(port)<=65535:port='8765'
    path = {'run':collection_run} if collection_run else {}
    if run and (store.get(item_id, CONTROL, 'effect', {}).get('run_id')==ident or
                any(entry.get('run_id')==ident for entry in store.get(item_id, CONTROL, 'effect_history', []))):
        path = {'tab':'skills','run':ident}
    href = f'http://127.0.0.1:{port}/' + ('?' + urlencode(path) if path else '')
    try:
        with store.transaction():
            public = {'status':item['run_status'] or item['status'], 'reason':item['run_reason'] or item['reason']}
            if collection_run:
                view = WorkbenchView(SimpleNamespace(store=store))
                public.update(view.handoff(collection_run, {'collection_only':True}))
            if event in {'captcha','login','platform_restricted','link_invalid'} and public['status']!='completed':
                public.update(status='waiting_input',reason=event)
            state = chain_state(public)
            status = CHAIN_LABELS[state] if state!='completed' else '已完成，可关闭'
            action = (MESSAGES.get(event) or ACTIONS.get(state, '可在工作台查看进度')) if state!='completed' else status
            if invalid_links:
                action=f'{len(invalid_links)} 个商品链接无法使用'
            display_action=action
            linked=public.get('effect') or public.get('distill') or public
            cause=linked.get('reason')
            if state in {'distill_paused','effect_paused','effect_failed','distill_ended','effect_cancelled'} and cause:
                display_action=reason_text(cause)
                if display_action=='其他原因':display_action+=' · '+cause
                used=linked.get('used_tokens',linked.get('used'))
                if used is not None:display_action+=f' · 已使用 {used:,} tokens'
            seed = store.get(collection_run, 'products', 'seed', {}) if collection_run else {}
            title = None
            if seed.get('asset'):
                title = read_checkpoint(Path(seed['asset']).with_suffix('.source.json'), store.root/'jobs'/collection_run).get('title')
            title = title or json.loads(item['result'] or '{}').get('title') or seed.get('brand')
            filename = store.get(item_id, CONTROL, 'notice_file')
            if not filename and not title and state=='collecting':return False
            title = title or '采集任务'
            if filename and (Path(filename).name!=filename or not filename.startswith('VSA-') or not filename.endswith('.html')):
                return False
            if not filename:
                base = clean_name(title)
                owned = {json.loads(r[0]) for r in store.db.execute("SELECT data FROM records WHERE kind=? AND key='notice_file'",(CONTROL,))}
                filename = f'VSA-{base}.html'
                if filename in owned or (directory/filename).exists():
                    filename = f'VSA-{base}-{item_id[-6:]}.html'
                record(store,item_id,CONTROL,'notice_file',filename)
            history = store.get(item_id, CONTROL, 'notice_history', [])
            if not history or history[-1]['state']!=state or history[-1]['action']!=display_action:
                history = (history + [{'at':time.time(),'state':state,'label':status,'action':display_action}])[-10:]
                record(store,item_id,CONTROL,'notice_history',history)
            entries = ''.join(f"<li>{datetime.fromtimestamp(r['at']).astimezone():%Y-%m-%d %H:%M:%S} · {escape(r['label'])} · {escape(r['action'])}</li>" for r in reversed(history))
            broken=''
            if invalid_links:
                rows=''.join(f"<li>第 {r['position']} 项 · {escape(r['host'])} · 商品 {escape(r['product'])} · {escape(r['reason'])}</li>" for r in invalid_links)
                broken=f'<h3>失效链接</h3><ol>{rows}</ol>'
            color = '#217346' if state=='completed' else '#8a4a05'
            document = (f'<!doctype html><html lang="zh-CN"><meta charset="utf-8">'
                f'<meta name="viewport" content="width=device-width,initial-scale=1"><meta http-equiv="refresh" content="5">'
                f'<meta name="referrer" content="no-referrer"><title>{escape(title)}</title>'
                f'<main style="max-width:60rem;margin:3rem auto;padding:0 1.25rem;font:18px/1.6 system-ui;overflow-wrap:anywhere">'
                f'<h1>{escape(title)}</h1><h2 style="color:{color}">{status}</h2><p>{escape(display_action)}</p>'
                f'<a href="{href}">打开本地工作台</a>{broken}<h3>最近状态变化</h3><ol>{entries}</ol></main></html>')
            atomic_write(directory/filename,document.encode())
            if state not in ACTIONS:return False
            waiting = store.get(ident, 'waiting', 'current', {}) if run else {}
            occurrence = occurrence or waiting.get('hash') or (public.get('skill_review') or {}).get('hash','')
            if not occurrence and waiting.get('reason'):
                occurrence = hashlib.sha256(json.dumps(waiting,sort_keys=True).encode()).hexdigest()
            marker = store.root/'notices'/hashlib.sha256(f'{item_id}:{state}:{occurrence}'.encode()).hexdigest()
            marker.parent.mkdir(parents=True,exist_ok=True)
            try:marker.touch(exist_ok=False)
            except FileExistsError:return False
        if sys.platform=='darwin':
            script = ('on run argv\n'
                'display notification (item 2 of argv) with title (item 1 of argv) sound name "Glass"\n'
                'end run')
            try:
                subprocess.run(['osascript','-e',script,'--',title,action],capture_output=True,timeout=2,check=True)
            except (OSError,subprocess.SubprocessError):
                marker.unlink(missing_ok=True)
                logging.warning('Local VSA notification command failed')
                return False
        return True
    except OSError:
        logging.warning('Could not write the local VSA notification for %s',ident)
        return False


def notify_run(store,run,waiting=None,model_budget=None):
    reason=run['reason']
    event=reason if reason in MESSAGES else None
    if reason=='image_set_review':event='final_acceptance'
    elif reason in {'model_budget_exceeded','budget_exceeded'}:event='budget_exhausted'
    elif reason in {'image_auth','provider_disabled'}:event='authorization'
    if reason=='model_budget_exceeded' and model_budget and not model_budget['total_tokens']['overrun']:
        accounts=model_budget['accounts']
        if not any(row['used']+row['reserved']>row['ceiling'] for row in accounts):
            for call in reversed(model_budget['calls']):
                if call['status']!='overrun' or not call['receipt']:continue
                held=(call.get('reservation_review') or call['reservation'])['reserved']
                if any(call['receipt'].get(field,0)>held[limit] for field,limit in
                       (('prompt_tokens','input_tokens'),('completion_tokens','output_tokens'))):
                    event='model_call_overrun'
                    break
    desktop_notice(run['id'],event,execution=run['config']['execution'],occurrence=(waiting or {}).get('hash',''),run=True,store=store)


def notify_links(store,batch_id,execution):
    reasons=set()
    invalid=[]
    for row in store.db.execute("""SELECT i.position,i.source,i.data,i.status,i.reason,c.status AS check_status,c.result
        FROM batch_items i LEFT JOIN link_checks c ON i.id=c.item_id WHERE i.batch_id=?
        AND (i.status IN ('invalid','needs_identity') OR c.status IN ('invalid','error')) ORDER BY i.position""",(batch_id,)):
        reason=json.loads(row['result'] or '{}').get('reason') or row['reason']
        reasons.add(reason)
        if row['status']!='invalid' and row['check_status'] not in {'invalid','error'}:continue
        source=json.loads(row['source'] or 'null')
        source=source if isinstance(source,str) else (source or {}).get('value','') if isinstance(source,dict) else ''
        try:
            parts=urlsplit(source)
            host=parts.hostname or '未知域名'
            product=parse_qs(parts.query).get('id',[''])[0]
        except (AttributeError,TypeError,ValueError):
            host,product='未知域名',''
        if not re.fullmatch(r'[0-9]{1,24}',product):product=''
        data=json.loads(row['data'] or '{}')
        invalid.append({'position':row['position']+1,'host':host,'product':str(product or data.get('product_id') or '未知'),
                        'reason':reason_text(reason) or '商品链接不可用'})
    event=next((name for name in ('platform_restricted','captcha','login') if name in reasons),None)
    if invalid and not event:event='link_invalid'
    occurrence=hashlib.sha256(json.dumps(invalid,sort_keys=True).encode()).hexdigest() if invalid else ''
    desktop_notice(batch_id,event,execution=execution,store=store,invalid_links=invalid,occurrence=occurrence)
