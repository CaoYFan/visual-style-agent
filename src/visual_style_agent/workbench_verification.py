import json
import os
import threading
import time
import uuid

from .browser_session import login, profile_key
from .domain import AgentError, BatchItem, LeaseLost, NeedsInput, PLATFORM_ACCOUNT_PAUSES
from .storage import canonical


KIND = 'workbench_verification'
WINDOW_TIMEOUT = 300
# Keep the request exclusive through the longest supported navigation wait,
# browser startup and the full manual verification window.
ACTIVE_TIMEOUT = WINDOW_TIMEOUT + 900 + 60


def account_key(options):
    return 'account:' + str(options.get('account_id'))


def verification_key(options):
    return profile_key(options) if options.get('workbench_live') else account_key(options)


def active(current):
    if current.get('status')!='running':return False
    if not current.get('automatic') and time.time()-current['started_at']>=ACTIVE_TIMEOUT:return False
    owner=current.get('owner')
    if type(owner) is not int or owner<=0:return False
    try:os.kill(owner,0)
    except ProcessLookupError:return False
    except PermissionError:pass
    return True


def in_progress(store,options,*,excluding=None):
    current=store.get(verification_key(options),KIND,'current',{})
    return active(current) and current.get('item')!=excluding


def status(store, options, item=None):
    current = store.get(verification_key(options), KIND, 'current', {})
    if current.get('automatic'):return None
    if current.get('status') == 'running':
        if active(current):
            return {'status':'running'} if item is None or current.get('item')==item else None
        return {'status':'failed', 'reason':'verification_timeout'} if item is None or current.get('item')==item else None
    if current.get('item') == item:
        return {key:current[key] for key in ('status','reason') if key in current}
    return None


def save(store, resource, value):
    store.db.execute('''INSERT INTO records VALUES(?,?,?,?) ON CONFLICT(job,kind,key)
        DO UPDATE SET data=excluded.data''', (resource,KIND,'current',canonical(value)))


def reserve(store, options, item, *, automatic=False):
    attempt = {'id':uuid.uuid4().hex, 'item':item, 'status':'running', 'started_at':time.time(), 'owner':os.getpid()}
    if automatic:attempt['automatic']=True
    save(store,verification_key(options),attempt)
    return attempt


def start(store, options, item, url):
    if in_progress(store,options):return {'status':'running'}
    attempt = reserve(store,options,item)
    threading.Thread(target=finish, args=(store.root, options, attempt, url), daemon=True).start()
    return {'status':'running'}


def promote(service, row, run, options, info):
    from .links import requeue_collection_links

    if run:
        service.retry_collection_item(row,run,options)
        return run['id']
    item=json.loads(row['data'])
    if item['value']!=info['source_url'] or item['product_id']!=info['id']:
        raise NeedsInput('platform_verification_evidence','Verified product differs from the submitted link')
    resource=account_key(options)
    if not service.scheduler.collection_session_recovered(resource,options):
        raise NeedsInput('platform_verification_evidence','The verified session is no longer available')
    service.scheduler.unblock(resource)
    identity={'brand':{'namespace':'tmall','name':info['brand']},'category':info['category'],'product_id':info['id']}
    item=BatchItem.model_validate(item | identity).model_dump()
    evidence=json.loads(row['evidence'] or '[]')+[{'source':'tmall_platform','value':identity}]
    service.ingress.intake.group(row['id'],row['batch_id'],item,evidence,json.loads(row['request']))
    grouped=service.store.db.execute('SELECT status,run_id FROM batch_items WHERE id=?',(row['id'],)).fetchone()
    if grouped['status']!='grouped':raise AgentError('Verified link could not enter the collection queue')
    result={'status':'valid','reason':'tmall_verified_product_page','identity':identity,'final_url':info['source_url']}
    service.store.db.execute("UPDATE link_checks SET status='valid',owner=NULL,lease_until=NULL,finished_at=?,result=? WHERE item_id=?",
        (time.time(),canonical(result),row['id']))
    requeue_collection_links(service.store,options['account_id'])
    return grouped['run_id']


def continue_collection(service, options, attempt, session, info):
    from .worker import Worker

    resource=account_key(options)
    with service.store.transaction():
        current=service.store.get(resource,KIND,'current',{})
        if current.get('id')!=attempt['id']:raise LeaseLost('Verification request was replaced')
        row,run,options=service.collection_item(attempt['item'])
        ident=promote(service,row,run,options,info)

    worker=Worker(service.store.root)
    try:
        return continue_queued_collection(worker,options,attempt,session,ident)
    finally:worker.close()


def continue_queued_collection(worker, options, attempt, session, ident):
    from playwright.sync_api import Error as BrowserError
    from .collection_recovery import keep_hold

    scheduler=worker.scheduler
    store=scheduler.store
    resource=verification_key(options)
    account=account_key(options)
    def pause_handoff(reason):
        with store.transaction():
            run=scheduler.run(ident)
            current=store.get(resource,KIND,'current',{})
            if run['status']!='queued' or current.get('id')!=attempt['id']:return
            account_pause=reason in PLATFORM_ACCOUNT_PAUSES
            keep_hold(store,run,scheduler.account_risk(account,options) if account_pause else None)
            if account_pause:
                store.db.execute('INSERT OR REPLACE INTO resource_pauses VALUES(?,?)',(account,reason))
            store.db.execute("UPDATE runs SET status='waiting_input',reason=? WHERE id=?",(reason,ident))
            store.db.execute("UPDATE jobs SET status='waiting_input',reason=? WHERE id=?",(reason,ident))

    claim_deadline=time.monotonic()+5 if options.get('workbench_live') else None
    while True:
        try:session.check_risk()
        except BrowserError as error:
            pause_handoff('platform_connection')
            raise NeedsInput('platform_connection','The verified product tab became unavailable') from error
        except NeedsInput as error:
            if error.reason in PLATFORM_ACCOUNT_PAUSES:pause_handoff(error.reason)
            raise
        with store.transaction():
            if scheduler.run(ident)['status']!='queued':return
            current=store.get(resource,KIND,'current',{})
            if current.get('id')!=attempt['id']:raise LeaseLost('Verification request was replaced')
            save(store,resource,attempt | {'started_at':time.time()})
            claimed=scheduler.claim(worker.owner,run_id=ident,verification_item=attempt['item'])
            if claimed:
                if not options.get('workbench_live'):save(store,resource,attempt | {'status':'verified'})
                break
        if claim_deadline is not None and time.monotonic()>=claim_deadline:
            pause_handoff('resource_busy')
            raise NeedsInput('resource_busy','Collection could not acquire its run resources')
        time.sleep(.5)
    if attempt.get('automatic'):
        return worker.once(claimed=claimed,collection_session=session,workspace_locked=True)
    return worker.once(claimed=claimed,collection_session=session)


def finish(root, options, attempt, url):
    from playwright.sync_api import Error as BrowserError
    from .service import Service, ServiceError
    service = Service(root)
    resource=account_key(options)
    try:
        with service.store.transaction():
            current = service.store.get(resource, KIND, 'current', {})
            if current.get('id') != attempt['id']:return
        update={'status':'failed','reason':'verification_failed'}
        try:
            login(options | {'collection_auth_check':True},url,WINDOW_TIMEOUT,
                on_verified=lambda session,info:continue_collection(service,options,attempt,session,info))
            update={'status':'verified'}
        except NeedsInput as error:
            update={'status':'failed','reason':error.reason}
        except (ServiceError, AgentError, OSError, ValueError, BrowserError):pass
        finally:
            with service.store.transaction():
                current=service.store.get(resource,KIND,'current',{})
                if current.get('id')==attempt['id'] and current['status']=='running':
                    save(service.store,resource,attempt | update)
    finally:
        service.close()
