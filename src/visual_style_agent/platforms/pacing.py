"""Persistent account budgets, navigation batches and media pacing used by the Tmall collector."""
import json
import time

from ..collection_metrics import BATCH_NAVIGATION_LIMIT
from ..domain import BrowserPacing, NeedsInput
from ..storage import write_json


LEGACY_PAGE_INTERVAL = 60


def effective_pacing(package_rules, requested=None, *, pilot=False):
    base=BrowserPacing().model_dump()
    for rules in (package_rules, requested or {}):
        for key, value in BrowserPacing.model_validate(rules).model_dump().items():
            # Durations are floors; request counts and concurrency are ceilings.
            combine=min if '_per_' in key or key=='cdn_concurrency' else max
            base[key]=combine(base[key],value)
    if pilot:
        for floor,upper in (('navigation_min_seconds','navigation_seconds'),('cdn_min_seconds','cdn_seconds')):
            base[floor]*=2
            base[upper]=max(base[floor],base[upper])
        base['slow_navigation_seconds']=max(base['slow_navigation_seconds'],base['navigation_seconds'])
    return BrowserPacing.model_validate(base)


def read_navigation_batch(directory):
    path=directory/"batch.json"
    return json.loads(path.read_bytes()) if path.exists() else {}


class AccountPacing:
    def navigation_activity(self):
        path=self.account_directory/'activity.json'
        state=json.loads(path.read_bytes()) if path.exists() else {}
        kind=state.pop('navigation_pause_kind',None)
        old_marker=state.pop('next_batch_rest_navigation',None)
        if kind=='batch_rest' and 'last_navigation' in state:
            now=time.time()
            interval=self.pacing.navigation_seconds if self.metrics else LEGACY_PAGE_INTERVAL
            if state.get('slow_until',0)>now:interval=max(interval,self.pacing.slow_navigation_seconds)
            state['next_navigation_at']=max(state['last_navigation']+interval,state.get('verification_cooldown_until',0))
        if kind is not None or old_marker is not None:
            write_json(path,state)
            if self.metrics:
                self.metrics.data['legacy_batch_rest_cleared']=True
                self.metrics.save()
        return state

    def check_owner(self):
        if guard := self.options.get('collection_guard'):
            guard()

    def batch_state_directory(self):
        # Only accounts enrolled by the second Alibaba platform have a shared batch.
        shared = self.account_directory/'navigation-batch'
        return shared if shared != self.batch_directory and (shared/'batch.json').is_file() else self.batch_directory

    def save_batch(self, state):
        directory = self.batch_state_directory()
        write_json(directory/'batch.json', state)
        if directory != self.batch_directory:
            write_json(self.batch_directory/'batch.json', state)

    def batch_rest_due(self):
        state=read_navigation_batch(self.batch_state_directory())
        if state.get("pending"):
            duration=max(state.pop("rest_seconds",0),self.pacing.batch_rest_seconds)
            state.update(pending=False,rest_until=max(state["rest_until"],time.time()+duration))
            self.save_batch(state)
        return state.get("rest_until",0)

    def reserve_navigation_batch(self, now):
        state=read_navigation_batch(self.batch_state_directory())
        position=state.get("count",0)+1
        self.batch_boundary=position==BATCH_NAVIGATION_LIMIT
        if self.batch_boundary:
            duration=self.pacing.batch_rest_seconds
            state.update(count=0,pending=True,rest_seconds=duration,rest_until=max(state.get("rest_until",0),now+duration))
        else:
            state={"count":position}
        self.save_batch(state)
        return position

    def finish_navigation_batch(self):
        if not self.batch_boundary:return
        due=self.batch_rest_due()
        if hasattr(self,'log_operation'):self.log_operation('internal','batch_rest_start',at=time.time(),until=due)
        self.batch_boundary=False
        if self.metrics:
            self.metrics.data['navigations'][-1]['batch_rest_until']=due
            self.metrics.save()

    def wait_until(self, due):
        while (remaining := due - time.time()) > 0:
            self.check_owner()
            time.sleep(min(remaining, 1))
        self.check_owner()

    def charge(self,action,*,commit=True):
        if self.metrics and action != 'navigate':
            self.check_owner()
            return
        path=self.account_directory/"activity.json";now=time.time()
        state=json.loads(path.read_text()) if path.exists() else {}
        collection_navigation=self.metrics or (action=='navigate' and self.options.get('collection_dataset_version')==1)
        limits = (self.pacing.navigation_per_ten_minutes,self.pacing.navigation_per_hour) if collection_navigation or action in {'navigate','manual_login'} else (60,120)
        for key in ("navigation_times","other_operation_times"):
            state[key]=[at for at in state.get(key,[]) if at>now-3600]
        timestamps=state["navigation_times"]+state["other_operation_times"]
        counts={}
        retry_at=0
        for key,seconds,limit in (("ten_minutes",600,limits[0]),("hour",3600,limits[1])):
            expires=sorted(at+seconds for at in timestamps if at>now-seconds)
            # Carry the old bucket as a group until it expires. Its individual operation times are unknown.
            if bucket:=state.get(key):
                old_expiry=bucket["start"]+seconds
                if old_expiry>now:
                    expires=sorted(expires+[old_expiry]*bucket["count"])
                else:
                    state.pop(key)
            if len(expires)>=limit:
                retry_at=max(retry_at,expires[len(expires)-limit])
            counts[key]=len(expires)+1
        if retry_at:
            raise NeedsInput("platform_budget","Platform account operation budget exhausted; wait for the window to reset",retry_at=retry_at)
        kind="navigation_times" if action in {"navigate","manual_login"} else "other_operation_times"
        if not commit:return counts
        state[kind].append(now)
        state["last_action"]=action;write_json(path,state)
        return counts

    def wait_collection_navigation(self, *, access_check=False):
        state=self.navigation_activity()
        batch_due=self.batch_rest_due();started=time.time()
        last=state.get('last_navigation')
        floor=last+self.pacing.navigation_min_seconds if last is not None else 0
        self.wait_until(max(state.get('next_navigation_at',0),batch_due,floor))
        if batch_due>started and hasattr(self,'log_operation'):self.log_operation('internal','batch_rest_end',at=time.time())
        while True:
            self.check_account_pause()
            if not access_check:self.check_risk()
            try:
                self.charge('navigate',commit=False)
                return
            except NeedsInput as error:
                if error.reason != 'platform_budget' or error.retry_at is None:
                    raise
                self.metrics.data.setdefault('budget_waits',[]).append({'at':time.time(),'retry_at':error.retry_at})
                self.metrics.save()
                self.wait_until(error.retry_at)

    def before_collection_navigation(self, kind, *, access_check=False):
        self.wait_collection_navigation(access_check=access_check)
        self.commit_collection_navigation(kind)

    def commit_collection_navigation(self, kind):
        activity=self.account_directory/'activity.json'
        account_counts=self.charge('navigate')
        state=json.loads(activity.read_bytes())
        now=state['navigation_times'][-1]
        slow=state.get('slow_until',0)>now
        if slow:
            delay=floor=max(self.pacing.navigation_seconds,self.pacing.slow_navigation_seconds)
        else:
            floor=self.pacing.navigation_min_seconds
            delay=floor if floor==self.pacing.navigation_seconds else self.random.uniform(floor,self.pacing.navigation_seconds)
        position=self.reserve_navigation_batch(now)
        if hasattr(self,'note_navigation'):self.note_navigation(state,kind,now)
        state.update(last_navigation=now,next_navigation_at=now+delay,navigation_count=state.get('navigation_count',0)+1)
        write_json(activity,state)
        rest=self.pacing.batch_rest_seconds if position==BATCH_NAVIGATION_LIMIT else 0
        self.metrics.navigation(kind,now,slow=slow,interval=max(delay,rest),min_interval=max(floor,rest),
            account_counts=account_counts,batch_position=position,sampled_interval=delay)
        self.deadline=time.monotonic()+self.timeout

    def record_navigation_duration(self, elapsed):
        if self.metrics or self.options.get('collection_dataset_version')==1:
            # The verified seed navigation counts toward the same slow-page streak
            # when its open browser is handed off to measured collection.
            self.slow_navigation_count=self.slow_navigation_count+1 if elapsed>8 else 0
        if not self.metrics:
            return
        self.metrics.data['navigations'][-1]['load_seconds']=round(elapsed,3)
        if self.slow_navigation_count>=3:
            now=time.time()
            activity=self.account_directory/'activity.json'
            state=json.loads(activity.read_bytes())
            state.update(slow_until=now+600,next_navigation_at=max(state['next_navigation_at'],state['last_navigation']+self.pacing.slow_navigation_seconds))
            write_json(activity,state)
        self.metrics.save()

    def before_media_request(self):
        if not self.metrics:
            self.charge('download_media')
            time.sleep(self.random.uniform(1.5,4))
            return
        path=self.account_directory/'cdn.json'
        bucket=json.loads(path.read_bytes()) if path.exists() else {'start':0,'count':0,'next_at':0}
        due=bucket['next_at']
        if bucket['count']>=self.pacing.cdn_per_ten_minutes:
            due=max(due,bucket['start']+600)
            if (now:=time.time())<due:
                self.metrics.data.setdefault('budget_waits',[]).append({'at':now,'retry_at':due,'kind':'cdn'})
                self.metrics.save()
        self.wait_until(due)
        self.check_risk()
        now=time.time()
        if now>=bucket['start']+600:
            bucket.update(start=now,count=0)
        delay=self.random.uniform(self.pacing.cdn_min_seconds,self.pacing.cdn_seconds)
        bucket.update(count=bucket['count']+1,next_at=now+delay)
        write_json(path,bucket)
        self.metrics.data['cdn'].setdefault('pacing',[]).append({'at':now,'sampled_interval_seconds':delay})
