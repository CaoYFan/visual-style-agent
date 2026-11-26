"""Shared Alibaba account identity and dedicated workbench paths."""
import hashlib
import json
import os
from pathlib import Path
import re
import time

from ..storage import write_json


def account_identity(nick):
    nick=re.sub(r'\\u([0-9a-fA-F]{4})',lambda match:chr(int(match[1],16)),nick)
    nick=nick.encode("utf-16","surrogatepass").decode("utf-16",errors="replace").strip()
    if not nick or nick in {"null","undefined","游客"} or len(nick)>128 or any(ord(ch)<32 for ch in nick):return None
    return {"account_id":"alibaba-"+hashlib.sha256(nick.encode()).hexdigest()[:16],
            "nick_display":nick[0]+"***"+nick[-1] if len(nick)>2 else "***"}


def workbench_profile():
    return Path(os.environ.get('VSA_COLLECTOR_PROFILE') or os.environ.get('VSA_TMALL_PROFILE', '.browser-profiles/tmall-main')).resolve()


def session_root(root):
    return Path(root)/'platform-sessions'


def linked_workbench_account(account):
    if not account:
        return False
    directory = workbench_profile()
    for filename, field in [('profile-identity.json','last_account_id'), ('account-binding.json','account_id')]:
        path = directory/filename
        if path.is_file():
            return json.loads(path.read_bytes()).get(field) == account
    return False

def carry_account_budgets(old, shared):
    """Transfer unexpired bookings once while both account locks are held."""
    now = time.time()
    for filename in ('activity.json', 'cdn.json', 'navigation-batch/batch.json'):
        source, target = old/filename, shared/filename
        if not source.is_file():
            continue
        previous = json.loads(source.read_bytes())
        current = json.loads(target.read_bytes()) if target.is_file() else {}
        if current.get('imported_account') == old.name:
            continue
        if filename == 'activity.json':
            for key in ('navigation_times','other_operation_times'):
                current[key] = sorted(t for t in current.get(key,[]) + previous.get(key,[]) if t > now-3600)
            for key in ('next_navigation_at','verification_cooldown_until','slow_until','last_navigation'):
                current[key] = max(current.get(key,0),previous.get(key,0))
            current['navigation_count'] = current.get('navigation_count',0) + previous.get('navigation_count',0)
        elif filename == 'cdn.json':
            active = [r for r in (current,previous) if r.get('start',0)+600 > now]
            current.update(start=max((r['start'] for r in active),default=0),
                           count=sum(r.get('count',0) for r in active),
                           next_at=max(current.get('next_at',0),previous.get('next_at',0)))
        else:
            from ..collection_metrics import BATCH_NAVIGATION_LIMIT
            from ..domain import BrowserPacing
            count = current.get('count',0) + previous.get('count',0)
            due = max(current.get('rest_until',0),previous.get('rest_until',0))
            if count >= BATCH_NAVIGATION_LIMIT:
                due = max(due,now+BrowserPacing().batch_rest_seconds)
            current.update(count=count % BATCH_NAVIGATION_LIMIT,rest_until=due,
                           pending=bool(current.get('pending') or previous.get('pending')))
        current['imported_account'] = old.name
        write_json(target,current)
