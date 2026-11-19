from contextlib import contextmanager
import json
import math
from pathlib import Path
import threading
import time
import uuid

from .storage import write_json
from .domain import NeedsInput


M2_OUTSIDE_PROFILE = (
    '3–15 秒三角分布、相邻间隔差与随机页内节奏',
    '拟人落点、鼠标轨迹、悬停/按压与分段滚轮',
    '随机验证冷却和恢复后的随机换页节奏',
    '链接预检、无界面采集或确认不了可见挑战的人工原地恢复',
)

# 与 BrowserPacing 的下限一致：正常换页至少 20 秒，降速阶段至少 60 秒；改小配置也不能通过判定。
NAVIGATION_FLOOR = 20
SLOW_NAVIGATION_FLOOR = 60
# 实际间隔按记录时刻计算，允许时钟与写盘带来的少量误差。
GAP_TOLERANCE = 0.5


def m2_report(collection, *, mock, scope='references'):
    if scope not in {'seed','references'}:
        raise ValueError('Unknown M2 evidence scope')
    names=('shared_session','collection_time','batch_rest_removed','click_evidence','cdn_concurrency',
        'hard_restrictions_absent','manual_window_and_notification','read_only_recovery','verification_cooldown')
    checks=dict.fromkeys(names)
    result={'scope':scope,'profile':'standard_browser','checks':checks,'not_applicable':{},
        'outside_profile':list(M2_OUTSIDE_PROFILE)}
    if mock or not collection:
        return result|{'status':'not_run' if mock else 'missing_evidence'}
    nav=collection.get('navigations',[])
    checks['shared_session']=collection.get('browser_launches')==1
    events=collection.get('verifications',[])
    wall=collection.get('wall_seconds')
    checks['collection_time']=collection.get('status')=='completed' and type(wall) in (int,float) and 0<=wall<=1200
    def number(value):
        return type(value) in (int,float) and math.isfinite(value)
    def ordinary_interval(row):
        value=row.get('interval_seconds');floor=row.get('min_interval_seconds')
        required=SLOW_NAVIGATION_FLOOR if row.get('stage')=='soft_slow' else NAVIGATION_FLOOR
        return number(value) and number(floor) and floor>=required and value>=floor and 'batch_rest' not in (
            row.get('kind'),row.get('pacing'),row.get('navigation_pause_kind')) and 'next_batch_rest_navigation' not in row
    def waited(previous,row):
        gap=row.get('gap_seconds')
        return number(gap) and gap>=previous['interval_seconds']-GAP_TOLERANCE
    checks['batch_rest_removed']=bool(nav) and 'next_batch_rest_navigation' not in collection and (
        collection.get('navigation_pause_kind')!='batch_rest') and all(ordinary_interval(row) for row in nav) and all(
        waited(previous,row) for previous,row in zip(nav,nav[1:]))
    click_positions={position for position,row in enumerate(nav,1) if row['kind']=='click'}
    clicks=collection.get('clicks',[])
    def valid_click(row):
        elapsed=row.get('duration_ms')
        if type(elapsed) not in (int,float) or not math.isfinite(elapsed) or elapsed<0:return False
        if row.get('status')=='clicked':
            return row.get('dispatched') is True and row.get('verified') is True and all(
                type(row.get(key)) in (int,float) and 0<=row[key]<=1 for key in ('x_ratio','y_ratio'))
        return row.get('status') in {'interrupted','blocked','target_changed'} and row.get('dispatched') is False
    if scope=='seed' and len(nav)==1 and not click_positions and not clicks:
        result['not_applicable']['click_evidence']='seed scope opens one product directly'
    else:
        checks['click_evidence']=scope=='references' and bool(click_positions) and len(clicks)==len(click_positions) and {
            row['navigation_index'] for row in clicks}==click_positions and all(valid_click(row) for row in clicks) and any(
            row.get('status')=='clicked' for row in clicks)
    cdn=collection.get('cdn',{})
    observed=cdn.get('measured_requests',0)
    measured=cdn.get('measurement')=='request_lifetime' and observed==cdn.get('requests')==cdn.get('finished') and (
        cdn.get('in_flight')==cdn.get('abandoned')==0 and 1<=cdn.get('limit',0)<=2)
    if measured and observed==cdn.get('max_concurrency')==0 and cdn.get('cache_hits',0)>0:
        result['not_applicable']['cdn_concurrency']='all media were served by the browser cache'
    elif cdn:
        checks['cdn_concurrency']=measured and observed>0 and 1<=cdn.get('max_concurrency',0)<=cdn['limit']
    checks['hard_restrictions_absent']='risk_events' in collection and not any(
        row.get('kind')=='platform_restricted' for row in collection['risk_events'])
    challenge_count=sum(row.get('kind')=='captcha' for row in collection.get('risk_events',[]))
    if challenge_count or events:
        checks['manual_window_and_notification']=challenge_count==len(events)==1 and all(
            'fronted_at' in event and 'notified_at' in event and
            0<=event['notified_at']-event['detected_at']<=5 and event['fronted_at']>=event['detected_at'] for event in events)
        checks['read_only_recovery']=challenge_count==len(events)==1 and all(
            event['status']=='recovered' and event.get('read_only_checks',0)>=2 and
            event.get('confirmed_at',0)>=event['detected_at'] for event in events)
        checks['verification_cooldown']=bool(checks['read_only_recovery']) and all(
            event.get('resumed_at',0)>=event.get('resume_after',math.inf)>=event['confirmed_at']+120 for event in events)
    elif checks['hard_restrictions_absent']:
        for key in ('manual_window_and_notification','read_only_recovery','verification_cooldown'):
            result['not_applicable'][key]='no visible verification was encountered in this collection'
    missing=any(value is None and key not in result['not_applicable'] for key,value in checks.items())
    return result|{'status':'failed' if False in checks.values() else 'partial' if missing else 'passed'}


class CollectionMetrics:
    def __init__(self, directory, cdn_limit=2):
        self.path = Path(directory) / 'collection-metrics.json'
        self.data = json.loads(self.path.read_bytes()) if self.path.exists() else {
            'collection_id': uuid.uuid4().hex, 'browser_launches': 0, 'attempts': 0,
            'navigations': [], 'risk_events': [], 'stage_history': [], 'clicks': [], 'verifications': [],
            'cdn': {'requests': 0, 'cache_hits': 0, 'max_concurrency': 0},
            'wall_seconds': 0,
        }
        self.media_limit=threading.BoundedSemaphore(cdn_limit)
        self.media_lock=threading.Lock()
        cdn=self.data['cdn']
        if cdn.get('measurement')!='request_lifetime':
            cdn.update(measurement='request_lifetime', measured_requests=0, finished=0, abandoned=0, in_flight=0, max_concurrency=0)
        cdn['abandoned']+=cdn['in_flight']
        cdn.update(in_flight=0,limit=cdn_limit)

    @contextmanager
    def attempt(self):
        self.started = time.monotonic()
        self.prior_wall = self.data['wall_seconds']
        self.data['attempts'] += 1
        self.data['status'] = 'running'
        self.save()
        try:
            yield self
        except BaseException as error:
            self.data['status'] = 'interrupted'
            if isinstance(error,NeedsInput):
                self.data.setdefault('interruptions',[]).append({'at':time.time(),'reason':error.reason})
            raise
        else:
            self.data['status'] = 'completed'
        finally:
            self.save()

    def save(self):
        self.data['wall_seconds'] = round(self.prior_wall + time.monotonic() - self.started, 3)
        write_json(self.path, self.data)

    def navigation(self, kind, started_at, *, slow, interval, min_interval, account_counts=None):
        rows = self.data['navigations']
        gap = started_at - rows[-1]['at'] if rows else None
        stage='soft_slow' if slow else 'normal'
        rows.append({'at': started_at, 'gap_seconds': round(gap, 3) if gap is not None else None, 'kind': kind,
            'pacing':'fixed_no_batch_rest','stage':stage,'interval_seconds':interval,'min_interval_seconds':min_interval})
        if account_counts is not None:rows[-1]['account_counts']=account_counts
        history=self.data.setdefault('stage_history',[])
        if not history or history[-1]['stage']!=stage:
            history.append({'stage':stage,'at':started_at})
        self.save()

    def click(self, started, state, point=None, *, dispatched=False):
        rows=self.data.setdefault('clicks',[])
        rows.append({'navigation_index':len(self.data['navigations']), 'status':state,
            'verified':point is not None, 'dispatched':dispatched,
            'x_ratio':point['x_ratio'] if point else None, 'y_ratio':point['y_ratio'] if point else None,
            'duration_ms':round((time.monotonic()-started)*1000,3)})
        self.save()

    def cache_hit(self):
        with self.media_lock:
            self.data['cdn']['cache_hits']+=1
            self.save()

    @contextmanager
    def media_request(self):
        cdn=self.data['cdn']
        with self.media_limit:
            with self.media_lock:
                cdn['requests']+=1
                cdn['measured_requests']+=1
                cdn['in_flight']+=1
                cdn['max_concurrency']=max(cdn['max_concurrency'],cdn['in_flight'])
            try:
                with self.media_lock:self.save()
                yield
            finally:
                with self.media_lock:
                    cdn['in_flight']-=1
                    cdn['finished']+=1
                    self.save()
