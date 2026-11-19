import hashlib
import json
import logging
import os
from html import escape
from pathlib import Path
import re
import subprocess
import sys
from urllib.parse import parse_qs, urlencode, urlsplit

from .storage import atomic_write


MESSAGES={
    'login':'请在专用浏览器窗口扫码登录',
    'platform_restricted':'账号访问受限，采集已停止',
    'captcha':'请在专用浏览器窗口手动完成验证',
    'authorization':'请检查本地服务授权',
    'final_acceptance':'请在工作台完成最终质检',
    'budget_exhausted':'已停止：达到预算或预测上限',
    'redo_limit_reached':'已停止：达到返修轮数上限',
    'link_invalid':'商品链接无法使用，请更换链接',
}

LINK_MESSAGES={
    'page_not_found':'商品可能下架或页面不存在',
    'product_unavailable':'商品页不可用',
    'not_product_page':'不是商品详情页',
    'unsupported_platform':'未配置支持该平台的采集器',
    'page_unviewable':'看不到商品页面',
}


def desktop_notice(ident,event,*,execution,occurrence='',details=(),run=False):
    if not re.fullmatch(r'[a-zA-Z0-9_-]{1,120}',ident):return False
    configured=os.environ.get('VSA_DESKTOP_NOTIFY_DIR')
    if not configured and (execution=='mock' or sys.platform!='darwin'):return False
    directory=Path(configured).expanduser() if configured else Path.home()/'Desktop'
    path=directory/f'VSA-待处理-{ident}.html'
    if event is None and not path.is_file():return False
    title=MESSAGES[event] if event else '已恢复或处理完成，可关闭'
    color='#d00000' if event else '#217346'
    details_html=''.join(f'<li>{escape(line)}</li>' for line in details)
    port=os.environ.get('VSA_WORKBENCH_PORT','8765')
    if not re.fullmatch(r'[0-9]{1,5}',port) or not 1<=int(port)<=65535:port='8765'
    href=f'http://127.0.0.1:{port}/operator'+('?' + urlencode({'run':ident}) if run else '')
    document=(f'<!doctype html><html lang="zh-CN"><meta charset="utf-8">'
        f'<meta name="viewport" content="width=device-width,initial-scale=1"><meta http-equiv="refresh" content="5">'
        f'<meta name="referrer" content="no-referrer"><title>{title}</title>'
        f'<main style="max-width:60rem;margin:3rem auto;padding:0 1.25rem;font:18px/1.6 system-ui;overflow-wrap:anywhere">'
        f'<h1 style="font-size:56px;line-height:1.15;color:{color}">{title}</h1>'
        f'<p>编号：{escape(ident)}</p><ul>{details_html}</ul><a href="{href}">打开本地工作台</a></main></html>')
    try:
        atomic_write(path,document.encode())
        if not event:return True
        fingerprint=hashlib.sha256(f'{ident}:{event}:{occurrence}'.encode()).hexdigest()
        marker=directory/'.vsa-notice-events'/fingerprint
        marker.parent.mkdir(parents=True,exist_ok=True)
        try:marker.touch(exist_ok=False)
        except FileExistsError:return False
        if sys.platform=='darwin':
            opened=False
            for command in (['open',str(path)],['osascript','-e','display notification "请查看本地工作台" with title "Visual Style Agent" sound name "Glass"']):
                try:
                    subprocess.run(command,capture_output=True,timeout=2,check=True)
                    if command[0]=='open':opened=True
                except (OSError,subprocess.SubprocessError):logging.warning('Local VSA notification command failed: %s',command[0])
            return opened
    except OSError:logging.warning('Could not write the local VSA notification for %s',ident)
    return False


def notify_run(run,waiting):
    reason=run['reason']
    event=reason if reason in {'login','platform_restricted','captcha','redo_limit_reached'} else None
    if reason in {'learning_review','image_set_review'}:event='final_acceptance'
    elif reason in {'model_budget_exceeded','budget_exceeded','stage_forecast_exceeded','stage_budget_exceeded'}:event='budget_exhausted'
    elif reason in {'image_auth','provider_disabled'}:event='authorization'
    if event or run['status'] in {'completed','cancelled','queued','running'}:
        desktop_notice(run['id'],event,execution=run['config']['execution'],occurrence=(waiting or {}).get('hash',''),run=True)


def notify_links(store,batch_id,execution):
    rows=store.db.execute('''SELECT i.id,i.position,i.source,i.reason,c.status AS check_status FROM batch_items i
        LEFT JOIN link_checks c ON c.item_id=i.id WHERE i.batch_id=? AND i.status='invalid' ORDER BY i.position''',(batch_id,))
    details=[]
    for row in rows:
        source=json.loads(row['source']);source=source if isinstance(source,str) else (source or {}).get('value','') if isinstance(source,dict) else ''
        link_hint=''
        try:
            parts=urlsplit(source);ident=parse_qs(parts.query).get('id',[''])[0]
            host=parts.hostname or ''
            if re.fullmatch(r'[a-z0-9.-]{1,80}',host):
                link_hint=' '+host+(f' 商品 {ident}' if re.fullmatch(r'[0-9]{1,20}',ident) else '')
        except (ValueError,TypeError,AttributeError):pass
        message=LINK_MESSAGES.get(row['reason'],'看不到商品页面' if row['check_status']=='error' else '请检查商品详情链接')
        details.append(f'第 {row["position"]+1} 项{link_hint}：{message}')
    if details:
        desktop_notice(batch_id,'link_invalid',execution=execution,details=details)
        return
    reasons={r[0] for r in store.db.execute("SELECT reason FROM batch_items WHERE batch_id=? AND status='needs_identity'",(batch_id,))}
    event=next((name for name in ('platform_restricted','captcha','login') if name in reasons),None)
    desktop_notice(batch_id,event,execution=execution)
