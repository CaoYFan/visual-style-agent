"""Live workbench queue and its durable item controls."""
from .platforms import registry
import json
import time
import uuid
from pathlib import Path

from .browser_session import ChromiumSession, account_store, detect_identity, profile_key
from .domain import AgentError, BatchItem, Cancelled, LeaseLost, LinkVerdict, NeedsInput, PLATFORM_ACCESS_PAUSES, ProductUnavailable
from .storage import canonical, write_json
from .platforms.registry import identify as product_link
from .workbench_verification import KIND, WINDOW_TIMEOUT, active, continue_queued_collection, reserve, verification_key

ROWS = """SELECT i.*, b.request, b.created_at AS submitted_at, c.status AS check_status, c.lease_until,
    c.token, c.result, c.finished_at AS checked_at, r.status AS run_status, r.reason AS run_reason, r.next_run_at, r.config AS run_config
    FROM batch_items i JOIN batches b ON b.id=i.batch_id LEFT JOIN link_checks c ON c.item_id=i.id
    LEFT JOIN runs r ON r.id=i.run_id WHERE i.batch_id GLOB 'collection-*'
    AND json_extract(b.request,'$.config.collection_only')=1"""
CONTROL = 'collection_control'
IDENTITY = 'collection_identity'
LEASE_SECONDS = 90


def record(store, item, kind, key, data):
    store.db.execute("""INSERT INTO records VALUES(?,?,?,?) ON CONFLICT(job,kind,key)
        DO UPDATE SET data=excluded.data""", (item,kind,key,canonical(data)))


def row_for(store, ident):
    return store.db.execute(ROWS+' AND i.id=?',(ident,)).fetchone()


def options_for(row):
    return json.loads(row['request'])['config'].get('platform_options',{})


def live_options(row):
    options=options_for(row)
    account=options.get('account_id') if options.get('platform',registry.LEGACY)!=registry.LEGACY else None
    return options | {'workbench_live':True,'account_id':account,'headless':False,'collection_auth_check':True}


def queued(store):
    rows=store.db.execute(ROWS+""" AND i.status!='removed'
        ORDER BY c.created_at,i.position,i.id""").fetchall()
    return [r for r in rows if r['check_status']=='running' or r['run_status'] in {'queued','running','cancelling'}
        or r['check_status']=='pending' and (not r['run_id'] or store.get(r['id'],CONTROL,'check'))]


def existing_item(store, url, pipeline=None):
    return store.db.execute(ROWS+''' AND json_extract(i.data,'$.value')=?
        AND COALESCE(json_extract(b.request,'$.config.platform_options.visual_pipeline'),
                     json_extract(b.request,'$.config.platform_options.deferred_visual_pipeline')) IS ?
        AND i.status IN ('validating','needs_identity','grouped')
        AND (r.status IS NULL OR r.status NOT IN ('failed','cancelled'))
        AND NOT EXISTS (SELECT 1 FROM records WHERE job=i.id AND kind='collection_control' AND key='stop')
        ORDER BY c.created_at,i.id LIMIT 1''',(url,pipeline)).fetchone()


def queue_position(store, ident):
    return next((index for index,row in enumerate(queued(store)) if row['id']==ident),0)


def operation(store,item,group,kind,**fields):
    with store.transaction():record(store,item,'collection_operations',uuid.uuid4().hex,{'at':time.time(),'group':group,'kind':kind,**fields})


def operation_history(store,row):
    events=store.records(row['id'],'collection_operations')
    if not any(e['kind']=='enqueue' for e in events):
        events.append({'at':row['submitted_at'],'kind':'enqueue','group':'user'})
    if row['run_id']:
        from .collection_recovery import attempt_options
        run=row['run_id']
        assets=Path(attempt_options(store,run,store.root/'jobs'/run/'assets')['asset_directory'])
        metrics=assets/'collection-metrics.json'
        if metrics.is_file():
            data=json.loads(metrics.read_bytes())
            known={e['at'] for e in events if e['group']=='navigation' or e['kind']=='not_dispatched'}
            # Older metrics charged a click before its hit test. Only the click receipt establishes dispatch.
            first_new=min(known,default=float('inf'))
            clicks={r.get('navigation_index'):r for r in data.get('clicks',[])}
            previous=None
            for i,nav in enumerate(data.get('navigations',[]),1):
                at=nav['at']
                if at>=first_new:break
                if nav.get('kind')=='click' and clicks.get(i,{}).get('dispatched') is False:
                    events.append({'at':at,'group':'internal','kind':'not_dispatched','dispatched':False,'url':nav.get('url')})
                    continue
                events.append({'at':at,'group':'navigation','kind':nav['kind'],'url':nav.get('url'),'dispatched':True,
                    'gap_seconds':round(at-previous,3) if previous is not None else None})
                previous=at
            for r in data.get('stage_history',[]):
                if r['at']<first_new:events.append({'at':r['at'],'group':'internal','kind':r['stage']})
    return sorted(events,key=lambda e:e['at'])


def reset_check(store, row, mode):
    now=time.time()
    operation(store,row['id'],'user',mode)
    record(store,row['id'],CONTROL,'check',{'mode':mode,'requested_at':now})
    store.db.execute("""UPDATE link_checks SET status='pending',owner=NULL,lease_until=NULL,result=NULL,
        finished_at=NULL,created_at=? WHERE item_id=?""",(now,row['id']))
    if not row['run_id']:
        store.db.execute("UPDATE batch_items SET status='validating',reason=NULL WHERE id=?",(row['id'],))


def item_state(store, row, positions=None):
    item=row['id']
    stop=store.get(item,CONTROL,'stop')
    checking=row['check_status']=='running' and (row['lease_until'] or 0)>time.time()
    progress=store.get(item,CONTROL,'stage',{})
    reason=row['run_reason'] if row['run_id'] else row['reason']
    identity=store.get(item,IDENTITY,'current',{})
    verdict_reason=json.loads(row['result'] or '{}').get('reason')
    risk={}
    if identity.get('account_id') and reason in PLATFORM_ACCESS_PAUSES:
        path=account_store(options_for(row) | {'account_id':identity['account_id']})/'risk.json'
        if path.is_file():risk=json.loads(path.read_bytes())
    diagnostics=store.root/'intake'/'platform-diagnostics'/item
    if reason in PLATFORM_ACCESS_PAUSES | {'login','captcha'} and (diagnostics/'risk.json').is_file():
        risk=json.loads((diagnostics/'risk.json').read_bytes())
    obstruction={}
    if reason in {'page_obstructed','page_abnormal','login','captcha'} and (diagnostics/'obstruction.json').is_file():
        obstruction=json.loads((diagnostics/'obstruction.json').read_bytes())
    stage='failed'
    if row['status']=='removed':stage='removed'
    elif stop:stage='stopping'
    elif row['status']=='cancelled' or row['run_status']=='cancelled':stage='cancelled'
    elif checking or row['run_status']=='running' and progress.get('stage') in {'rechecking','awaiting_login'}:
        stage=progress.get('stage','checking')
    elif row['check_status'] in {'pending','running'} or row['run_status']=='queued':stage='queued'
    elif row['run_status']=='running':stage='collecting'
    elif row['run_status']=='completed':stage='completed'
    elif reason in PLATFORM_ACCESS_PAUSES or verdict_reason in PLATFORM_ACCESS_PAUSES:stage='restricted'
    elif reason in {'login','captcha'} or verdict_reason in {'login','captcha'}:stage='needs_login'
    elif reason=='needs_platform_update' or verdict_reason=='needs_platform_update':stage='needs_platform_update'
    options=options_for(row)
    package=registry.manual_package() if options.get('platform')=='manual-page' else registry.installed()[options.get('platform',registry.LEGACY)]
    from .page_imports import eligible,state
    if reason=='manual_pages':stage='restricted'
    panel=state(store,row) if stage in {'restricted','needs_login','failed'} and eligible(store,row) else None
    shot=obstruction.get('screenshot') or risk.get('screenshot')
    recovery_time=max(risk.get('restricted_until') or (risk.get('detected_at') or row['checked_at'] or row['submitted_at'])+7200,
        store.get(item,CONTROL,'last_recheck',{}).get('requested_at',0)+7200)
    return {'manual_import':panel,'risk_evidence':{k:v for k,v in risk.items() if k not in {'screenshot','verification_url'}},
        'obstruction':obstruction.get('element'),'pause_reason':reason,
        'screenshot_url':f"/v1/workbench/items/{item}/pause-image" if shot else None,'probe_after':recovery_time,
        'stage':stage,'platform':package.config.id,'platform_label':package.config.display_name,'item_id':item,
        'platform_issue':(json.loads(row['result'] or '{}').get('reason_detail') or
                          store.get(row['run_id'],'waiting','current',{}).get('message') if stage=='needs_platform_update' else None),
        'platform_package_version':options.get('platform_package_version'),
        'platform_package_sha256':options.get('platform_package_sha256'),
        'account_display':identity.get('nick_display'),'restricted_until':risk.get('restricted_until'),
        'deadline':progress.get('deadline') if stage=='awaiting_login' else None,
        'challenge':stage=='awaiting_login' and progress.get('reason')=='captcha',
        'queue_position':(positions[item] if positions is not None and item in positions else queue_position(store,item)) if stage=='queued' else None,
        'can_delete':stage not in {'stopping','removed'},'can_recheck':stage=='restricted' and reason!='manual_pages',
        'can_login':stage=='needs_login','stop_timeout':bool(stop and time.time()-stop['requested_at']>=60)}


def remove(service, row):
    store=service.store
    if row['status']=='removed':return 200,{'status':'removed'}
    item=row['id']
    stop=store.get(item,CONTROL,'stop')
    if not stop:
        stop={'requested_at':time.time()}
        record(store,item,CONTROL,'stop',stop)
    if row['run_id']:service.scheduler.cancel(row['run_id'])
    if complete_stop(store,row_for(store,item)):
        return 200,{'status':'removed'}
    return 202,{'status':'stopping','stop_timeout':time.time()-stop['requested_at']>=60}


def complete_stop(store, row):
    # A running browser check retains its reservation through browser teardown.
    options=live_options(row)
    if options.get('platform')!='manual-page':
        for key in {verification_key(options),verification_key(options_for(row))}:
            current=store.get(key,KIND,'current',{})
            if current.get('item')==row['id'] and active(current):return False
    if row['run_status'] in {'running','cancelling'}:return False
    if row['check_status']=='running' and (row['lease_until'] or 0)>time.time():return False
    if row['run_id']:
        record(store,row['run_id'],CONTROL,'hidden',{'item':row['id']})
    store.db.execute("""UPDATE link_checks SET status='removed',owner=NULL,lease_until=NULL,
        token=token+1,finished_at=? WHERE item_id=?""",(time.time(),row['id']))
    store.db.execute("UPDATE batch_items SET status='removed',reason='user_removed' WHERE id=?",(row['id'],))
    return True


def check_one(worker, collection_worker):
    store=collection_worker.scheduler.store
    now=time.time()
    with store.transaction():
        migrate_unchecked(store)
        for row in store.db.execute(ROWS+""" AND i.status!='removed' AND EXISTS (
            SELECT 1 FROM records WHERE job=i.id AND kind='collection_control' AND key='stop')""").fetchall():
            complete_stop(store,row)
        candidates=queued(store)
        if not candidates:return False,None
        # The first task for each profile owns its place. Other profiles may run independently.
        blocked_profiles=set()
        for row in candidates:
            options=live_options(row)
            resource=profile_key(options)
            if resource in blocked_profiles:continue
            blocked_profiles.add(resource)
            if store.get(row['id'],CONTROL,'stop') or row['run_status'] in {'running','cancelling'}:continue
            if row['run_status']=='queued' and (row['next_run_at']>now or
                not json.loads(row['run_config'])['platform_options'].get('workbench_live')):continue
            if row['check_status']=='running' and (row['lease_until'] or 0)>now:continue
            if (json.loads(row['result'] or '{}').get('retry_at') or 0)>now:continue
            if not active(store.get(resource,KIND,'current',{})):break
        else:
            return False,None
        item=row['id']
        token=row['token']+1
        attempt=reserve(store,options,item,automatic=True)
        store.db.execute("""UPDATE link_checks SET status='running',owner=?,lease_until=?,token=?,
            started_at=?,attempts=attempts+1 WHERE item_id=?""",(worker.owner,now+LEASE_SECONDS,token,now,item))
        stage(store,item,'checking')

    def guard():
        current=store.db.execute("SELECT owner,token,lease_until FROM link_checks WHERE item_id=?",(item,)).fetchone()
        now=time.time()
        if current['owner']!=worker.owner or current['token']!=token or (current['lease_until'] or 0)<=now:
            raise LeaseLost('Workbench detection lease lost')
        if store.get(item,CONTROL,'stop'):raise Cancelled('Workbench collection removed')
        if current['lease_until']-now<LEASE_SECONDS-5:
            with store.transaction():
                store.db.execute("UPDATE link_checks SET lease_until=? WHERE item_id=? AND owner=? AND token=?",
                    (now+LEASE_SECONDS,item,worker.owner,token))

    request=store.get(item,CONTROL,'check',{})
    options['inspect_open_tab']=bool(request)
    options['collection_event']=lambda group,kind,**fields:operation(store,item,group,kind,**fields)
    options['collection_guard']=guard
    options['asset_directory']=str(store.root/'intake'/'platform-diagnostics'/item)
    options['diagnostic_directory']=options['asset_directory']
    try:
        try:
            package=registry.pinned(options)
            if package.config.id==registry.LEGACY:
                session_type=ChromiumSession  # Operational pacing and access holds also apply to pinned extraction rules.
            else:
                from .platforms.dom_session import ProductSession
                options['manual_product_recheck']=request.get('mode') in {'verify','recheck'}
                session_type=ProductSession
            with session_type(options) as session:
                def progress(value, **metadata):
                    with store.transaction():stage(store,item,value,**metadata)

                from playwright.sync_api import Error as BrowserError
                session.workbench_progress=progress
                try:
                    result=inspect(store,row,session,request,progress)
                except NeedsInput as error:
                    result=verdict(error)
                except ProductUnavailable:
                    result={'status':'invalid','reason':'product_unavailable','identity':{}}
                except (BrowserError,OSError,ValueError,AgentError) as error:
                    if isinstance(error,(LeaseLost,Cancelled)):raise
                    result={'status':'error','reason':'platform_connection','identity':{}}
                guard()
                with store.transaction():
                    run=save_result(store,row,result,session,collection_worker.scheduler)
                if run:
                    def guard_handoff():
                        if store.get(item,CONTROL,'stop'):raise Cancelled('Workbench collection removed')
                    session.options['collection_guard']=guard_handoff
                    try:
                        return True,continue_queued_collection(collection_worker,session.options,attempt,session,run)
                    except NeedsInput:
                        return True,collection_worker.scheduler.run(run)
        except NeedsInput as error:
            result=verdict(error)
            guard()
            with store.transaction():save_result(store,row,result,None,collection_worker.scheduler)
        if result['status'] in {'invalid','error'}:
            from .notify_desktop import notify_links
            notify_links(store,row['batch_id'],'custom')
        return True,{'item_id':item,**result}
    except (Cancelled,LeaseLost):
        return True,None
    finally:
        with store.transaction():
            store.db.execute("DELETE FROM records WHERE job=? AND kind=? AND key='current' AND json_extract(data,'$.id')=?",
                (resource,KIND,attempt['id']))
            store.db.execute("UPDATE link_checks SET lease_until=0 WHERE item_id=? AND status='running' AND owner=? AND token=?",
                (item,worker.owner,token))
            if store.get(item,CONTROL,'stop'):complete_stop(store,row_for(store,item))


def migrate_unchecked(store):
    rows=store.db.execute(ROWS+""" AND i.run_id IS NULL AND i.status IN ('validating','needs_identity')
        AND json_extract(b.request,'$.config.platform_options.account_id')='tmall-main'
        AND NOT EXISTS (SELECT 1 FROM records WHERE job=i.id AND kind='collection_identity' AND key='migration')""").fetchall()
    for row in rows:
        if row['check_status']=='running' and (row['lease_until'] or 0)>time.time():continue
        record(store,row['id'],IDENTITY,'migration',{'needs_resolve':True})
        if row['check_status']=='needs_input' and row['reason'] in PLATFORM_ACCESS_PAUSES | {'login','captcha'}:
            store.db.execute("UPDATE link_checks SET status='pending',result=NULL WHERE item_id=?",(row['id'],))
            store.db.execute("UPDATE batch_items SET status='validating',reason=NULL WHERE id=?",(row['id'],))


def stage(store,item,value,**metadata):
    operation(store,item,'internal',value)
    record(store,item,CONTROL,'stage',{'stage':value,**metadata})


def verdict(error):
    retry_at=error.retry_at
    if error.reason=='resource_busy' and retry_at is None:retry_at=time.time()+5
    return {'status':'needs_input','reason':error.reason,'identity':{}} | (
        {'retry_at':retry_at} if retry_at is not None else {})


def inspect(store,row,session,request,progress):
    url=json.loads(row['data'])['value']
    if session.options.get('platform',registry.LEGACY)!=registry.LEGACY:
        account=session.options['account_id']
        paused=store.db.execute("SELECT reason FROM resource_pauses WHERE resource=?",('account:'+account,)).fetchone()
        if paused and request.get('mode') not in {'recheck','verify'}:
            raise NeedsInput(paused[0], '平台账号等待人工复查')
        if row['run_status']=='queued' and frozen_account(row)!=account:
            raise NeedsInput('login','专用账号与任务冻结的身份不符')
        collector=registry.collector(session.options)
        risk_file=session.account_directory/'risk.json'
        risk=json.loads(risk_file.read_bytes()) if risk_file.is_file() else {}
        affected=(risk.get('verification_url') or url) if risk.get('status')=='paused' else url
        result=collector.validate_url(affected,session=session)
        if result['status']=='valid' and (paused or risk.get('status')=='paused'):
            session.confirm_access(affected)
            with store.transaction():
                store.db.execute("DELETE FROM resource_pauses WHERE resource=?",('account:'+account,))
        if result['status']=='valid' and affected!=url:
            result=collector.validate_url(url,session=session)
        return result
    mode=request.get('mode')
    preopened=False
    opened_for_identity=False
    if mode in {'recheck','probe'}:progress('rechecking')
    if mode and getattr(session,'borrowed_page',None) is not None:
        session.expected_url=url
        if mode!='probe':session.check_risk()
        observed=detect_identity(session.context,session.page)
        if observed:session.bind_identity(observed)
        preopened=bool(observed and product_link(session.page.url)==product_link(url))
        session.deadline=time.monotonic()+session.timeout
    if not session.identity:
        risk_file=session.account_directory/'risk.json'
        if risk_file.is_file():
            unresolved=json.loads(risk_file.read_bytes())
            if unresolved.get('reason')=='platform_restricted' and unresolved.get('status')=='paused' and mode not in {'recheck','probe'}:
                raise NeedsInput('platform_restricted','请先手动核对专用浏览器')
        session.navigate_for_access(url)
        opened_for_identity=True
        preopened=True
        observed=detect_identity(session.context,session.page)
        if observed:session.bind_identity(observed)
        else:wait_for_login(store,session,url,progress)
    with store.transaction():record(store,row['id'],IDENTITY,'current',session.identity | {'resolved_at':time.time()})
    account,risk_path,risk,reason=account_pause(store,session)
    switched=bool(row['run_id'] and frozen_account(row)!=session.identity['account_id'])
    if switched:preopened=False
    if (reason in PLATFORM_ACCESS_PAUSES and mode not in {'recheck','probe'}) or (reason=='captcha' and mode!='verify'):
        return {'status':'needs_input','reason':reason,'identity':{}}
    if not reason and row['run_reason'] in {'login','captcha'}:reason=row['run_reason']
    platform=registry.collector(session.options)
    access_check=reason in PLATFORM_ACCESS_PAUSES | {'captcha'}
    target=(risk.get('verification_url') or url) if access_check else url
    if mode=='probe' and not access_check and not opened_for_identity:
        session.navigate_for_access(target)
        preopened=True
    if access_check:
        reuse=bool(session.identity and not switched and mode and product_link(target)==product_link(session.page.url))
        if (mode=='probe' and not opened_for_identity) or not (reuse or preopened and target==url):session.navigate_for_access(target)
        session.expected_url=target
        preopened=True
    result=platform.validate_url(target,session=session,preopened=preopened)
    if result['reason'] in {'login','captcha'} and not mode and not getattr(session,'preserve_tab',False):
        wait_for_login(store,session,target,progress,captcha=result['reason']=='captcha')
        if account!='account:'+session.identity['account_id']:
            account,risk_path,risk,reason=account_pause(store,session)
            if reason in PLATFORM_ACCESS_PAUSES | {'captcha'}:
                return {'status':'needs_input','reason':reason,'identity':{}}
            access_check=False
        platform=registry.collector(session.options)
        result=platform.validate_url(target,session=session,preopened=True)
    if result['status']!='valid':
        if access_check and result['reason'] not in {'login','captcha','platform_budget'}:
            return {'status':'needs_input','reason':reason,'identity':{}}
        return result
    if detect_identity(session.context,session.page)!=session.identity:
        raise NeedsInput('login','The visible account changed while product access was being checked')
    if access_check or reason=='login':
        if reason=='platform_detail_missing':
            session.options['reuse_verified_collection_page']=True
            try:
                session.verify_product_access(target,deadline=time.monotonic()+15)
            except NeedsInput as error:
                if error.reason!='platform_verification_evidence':raise
                raise NeedsInput(reason,'The affected product still lacks confirmed detail access') from error
        write_json(risk_path,{'status':'active','access_verified':True,'verified_at':time.time(),'verification_url':target})
        with store.transaction():store.db.execute("DELETE FROM resource_pauses WHERE resource=?",(account,))
    if target!=url and (not row['run_id'] or session.identity['account_id']!=frozen_account(row)):
        result=platform.validate_url(url,session=session)

    return result


def frozen_account(row):
    return json.loads(row['run_config'])['platform_options'].get('account_id')


def account_pause(store,session):
    account='account:'+session.identity['account_id']
    path=session.account_directory/'risk.json'
    risk=json.loads(path.read_bytes()) if path.is_file() else {}
    pause=store.db.execute("SELECT reason FROM resource_pauses WHERE resource=?",(account,)).fetchone()
    return account,path,risk,risk.get('reason') if risk.get('status')=='paused' else pause[0] if pause else None


def wait_for_login(store,session,url,progress,*,captcha=False):
    from playwright.sync_api import Error as BrowserError

    deadline=time.time()+WINDOW_TIMEOUT
    initial_identity=session.identity
    progress('awaiting_login',deadline=deadline,reason='captcha' if captcha else 'login')
    while time.time()<deadline:
        session.check_owner()
        if session.page.is_closed():break
        try:
            signal=session.risk_signal()
        except BrowserError:
            # A user-driven sign-in can replace the document while the window stays open.
            session.wait_until(min(time.time()+1,deadline))
            continue
        session.enforce_access(signal,awaiting_login=True)
        if session.response_risk in {'login','captcha'}:session.response_risk=False
        for page in session.context.pages:
            try:
                if product_link(page.url)!=product_link(url):continue
                old=session.page
                session.page=page
                signal=session.risk_signal()
                session.enforce_access(signal,awaiting_login=True)
                if signal.get('login') or session.has_challenge(signal) or signal.get('verification_url_signal'):
                    session.page=old
                    continue
                identity=detect_identity(session.context,page)
                if identity:
                    session.bind_identity(identity)
                    session.deadline=time.monotonic()+session.timeout
                    progress('checking')
                    return
                session.page=old
            except (AgentError, ValueError, BrowserError) as error:
                if isinstance(error,(LeaseLost,Cancelled,NeedsInput)):raise
        identity=detect_identity(session.context) if not captcha else None
        if identity and identity!=initial_identity:
            session.bind_identity(identity)
            _,_,_,reason=account_pause(store,session)
            if reason in PLATFORM_ACCESS_PAUSES | {'captcha'}:
                raise NeedsInput(reason,'The newly signed-in account is paused')
            progress('checking')
            session.navigate_for_access(url)
            return
        session.wait_until(min(time.time()+1,deadline))
    session.pause_account('captcha' if captcha else 'login','The manual verification window expired')


def save_result(store,row,result,session,scheduler):
    from .intake import Intake

    result=LinkVerdict.model_validate(result).model_dump(exclude_none=True)
    item=row['id']
    current=row_for(store,item)
    if result['reason']=='needs_platform_update':
        from .platforms.repair import record_issue
        identity=registry.identify(json.loads(row['data'])['value'])
        snapshot=store.root/'intake'/'platform-diagnostics'/item/'.diagnostics'/(identity['product_id']+'.json')
        record_issue(store,item,options_for(row),result.get('reason_detail') or '主图区为空',snapshot)
    if store.get(item,CONTROL,'stop'):raise Cancelled('Workbench collection removed')
    if session and session.identity:
        record(store,item,IDENTITY,'current',session.identity | {'resolved_at':time.time()})
        if result['reason'] in PLATFORM_ACCESS_PAUSES:
            store.db.execute("INSERT OR REPLACE INTO resource_pauses VALUES(?,?)",
                ('account:'+session.identity['account_id'],result['reason']))
    deferred=result.get('retry_at') and result['reason'] in {'platform_budget','resource_busy'}
    store.db.execute("UPDATE link_checks SET status=?,finished_at=?,result=?,owner=NULL,lease_until=NULL WHERE item_id=?",
        ('pending' if deferred else result['status'],time.time(),canonical(result),item))
    if deferred:return None
    store.db.execute("DELETE FROM records WHERE job=? AND kind=? AND key='check'",(item,CONTROL))
    if result['status']!='valid':
        operation(store,item,'internal','paused',reason=result['reason'])
        if not row['run_id']:
            store.db.execute("UPDATE batch_items SET status=?,reason=? WHERE id=?",
                ('needs_identity' if result['status']=='needs_input' else 'invalid',result['reason'],item))
        elif current['run_status'] in {'queued','waiting_input','failed'}:
            if current['run_status']=='queued':
                from .collection_recovery import keep_hold
                run=scheduler.run(row['run_id'])
                keep_hold(store,run,scheduler.account_risk('account:'+frozen_account(row),run['config']['platform_options']))
            store.db.execute("UPDATE runs SET status='waiting_input',reason=? WHERE id=?",(result['reason'],row['run_id']))
            store.db.execute("UPDATE jobs SET status='waiting_input',reason=? WHERE id=?",(result['reason'],row['run_id']))
        return None
    account=session.identity['account_id']
    if row['run_id']:
        run=scheduler.run(row['run_id'])
        if run['config']['platform_options'].get('account_id')==account and run['config']['platform_options'].get('workbench_live'):
            if run['status']=='queued':return run['id']
            action='restart' if run['reason']=='collection_checkpoint' else 'retry'
            scheduler.recover_collection(run['id'],action)
            return run['id']
        scheduler.cancel(run['id'])
        record(store,run['id'],CONTROL,'hidden',{'item':item})
        store.db.execute("UPDATE batch_items SET status='validating',run_id=NULL WHERE id=?",(item,))
    from .production import REFERENCE_COUNT
    submission=json.loads(row['request'])
    # 种子 + 同店参考共六款，与生产蒸馏的商品数一致。
    submission['config']['reference_count']=REFERENCE_COUNT
    submission['config']['platform_options'].update(workbench_live=True,account_id=account,discovery_scope='same_store')
    identity=result['identity'] | {'product_id':options_for(row).get('platform',registry.LEGACY)+':'+result['identity']['product_id']}
    data=BatchItem.model_validate(json.loads(row['data']) | identity).model_dump()
    evidence=json.loads(row['evidence'] or '[]')+[{'source':options_for(row).get('platform',registry.LEGACY)+'_platform','value':identity}]
    Intake(store).group(item,row['batch_id'],data,evidence,submission)
    grouped=row_for(store,item)
    return grouped['run_id'] if grouped['status']=='grouped' else None
