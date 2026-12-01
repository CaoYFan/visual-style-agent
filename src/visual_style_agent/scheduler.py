from __future__ import annotations

from .platforms import registry
import json
import time
import uuid
from pathlib import Path

from .domain import AgentConfig, AgentError, Batch, BrandTask, LeaseLost, PLATFORM_ACCESS_PAUSES, PLATFORM_ACCOUNT_PAUSES, QueuePolicy, Run
from .intake import Intake, freeze_image
from .storage import Store, canonical, run_lock
from .relay_images import poll_command
from .collection_recovery import account_resource, capture_complete, collection_failure, collection_hold, has_recovery_hold, keep_hold, release_hold


class Scheduler:
    def __init__(self, root: Path, policy: QueuePolicy | None=None):
        self.store=Store(root)
        self.policy=policy or QueuePolicy()
        self.intake=Intake(self.store)

    def close(self):
        self.store.close()

    def pending_images(self, ident, owner):
        statuses={'running'} if owner=='generation' else {'running','failed'}
        return [op for op in self.store.records(ident,'image_operations')
                if op['status'] in statuses and not op.get('retry_authorized')]

    def run(self, ident: str):
        row=self.store.db.execute("SELECT * FROM runs WHERE id=?",(ident,)).fetchone()
        if not row:raise AgentError("Unknown queued run")
        result=dict(row)
        for field in ("config","snapshot","command","retry_policy"):
            result[field]=json.loads(result[field]) if result[field] else None
        result['config'].setdefault('collection_design_version',None)
        result['config'].setdefault('learning_refinement_version',None)
        result["usage"]=self.store.counters(ident)
        from .pipeline_workers import stage_owner
        result['stage_owner']=stage_owner(result)
        return Run.model_validate(result).model_dump()

    def tasks(self):
        tasks=[]
        for row in self.store.db.execute("SELECT t.*,b.name FROM brand_tasks t JOIN brands b ON b.id=t.brand_id ORDER BY t.created_at"):
            task=dict(row)
            task["runs"]=[dict(r) for r in self.store.db.execute("SELECT id,task_id,scope_id,batch_id,status,reason FROM runs WHERE task_id=? ORDER BY created_at",(row["id"],))]
            task["scopes"]=[dict(r) for r in self.store.db.execute("SELECT * FROM learning_scopes WHERE task_id=?",(row["id"],))]
            task["budget"]=self.budget("task",row["id"])
            tasks.append(BrandTask.model_validate(task).model_dump())
        return tasks

    def budget(self, scope: str, ident: str):
        return {r["kind"]:{"limit":r["ceiling"],"used":r["used"]} for r in self.store.db.execute(
            "SELECT * FROM budget_accounts WHERE scope=? AND id=?",(scope,ident))}

    def batch(self, ident: str):
        row=self.store.db.execute("SELECT id,created_at FROM batches WHERE id=?",(ident,)).fetchone()
        if not row:raise AgentError("Unknown batch")
        items=[]
        for record in self.store.db.execute("SELECT * FROM batch_items WHERE batch_id=? ORDER BY position",(ident,)):
            item=dict(record)
            for field in ("source","data","evidence"):
                item[field]=json.loads(item[field]) if item[field] else None
            items.append(item)
        runs=[dict(r) for r in self.store.db.execute("""SELECT DISTINCT r.id,r.task_id,r.scope_id,r.batch_id,r.status,r.reason
          FROM runs r LEFT JOIN batch_items i ON i.run_id=r.id WHERE i.batch_id=? OR r.batch_id=? ORDER BY r.created_at""",(ident,ident))]
        unresolved=any(i["status"] in {"invalid","needs_identity","received","validating"} for i in items)
        result=dict(row) | {"items":items,"runs":runs,"budget":self.budget("batch",ident),
            "processing_settled":not any(r["status"] in {"queued","running","cancelling"} for r in runs) and not any(i["status"]=="validating" for i in items),
            "all_accepted":bool(runs) and not unresolved and all(r["status"]=="completed" for r in runs)}
        return Batch.model_validate(result).model_dump()

    def resources(self, run: dict):
        config=run["config"]
        keys=["slot:default","brand:"+run["task_id"],"model:"+config["model_id"]]
        account=config["platform_options"].get("account_id")
        if account:keys.append("account:"+str(account))
        return keys

    def snapshot(self, run: dict):
        db=self.store.db
        scope=dict(db.execute("""SELECT s.*,b.name AS brand FROM learning_scopes s
          JOIN brand_tasks t ON t.id=s.task_id JOIN brands b ON b.id=t.brand_id WHERE s.id=?""",(run["scope_id"],)).fetchone())
        aliases=[r[0] for r in db.execute("SELECT value FROM brand_keys WHERE brand_id=(SELECT brand_id FROM brand_tasks WHERE id=?)",(run["task_id"],))]
        scope["brand_aliases"]=aliases+[scope["brand"]]
        items=[{"item_id":r["id"]} | json.loads(r["data"]) for r in db.execute(
            "SELECT id,data FROM batch_items WHERE run_id=? AND status='grouped' ORDER BY position",(run["id"],))]
        if not any(i["role"]=="reference" and i["kind"]!="text" for i in items):
            # A new target may use references re-submitted as duplicates in this batch.
            items.extend({"item_id":r["id"]} | json.loads(r["data"]) for r in db.execute(
                "SELECT id,data FROM batch_items WHERE batch_id=? AND scope_id=? AND status='duplicate' ORDER BY position",
                (run["batch_id"],run["scope_id"])) if json.loads(r["data"])["role"]=="reference")
        return {"scope":scope,"items":items,"brief":run["brief"],"mode":run["mode"]}

    def assert_lease(self, ident: str, owner: str, token: int):
        row=self.store.db.execute("SELECT owner,token,lease_until,status FROM runs WHERE id=?",(ident,)).fetchone()
        if not row or row["owner"]!=owner or row["token"]!=token or row["lease_until"]<=time.time() or row["status"] not in {"running","cancelling"}:
            raise LeaseLost("Worker lease expired or ownership changed")

    def recover(self, now: float | None=None):
        now=time.time() if now is None else now
        expired=list(self.store.db.execute("SELECT id FROM runs WHERE status IN ('running','cancelling') AND lease_until<=?",(now,)))
        for entry in expired:
            try:
                with run_lock(self.store.root,entry["id"]):
                    with self.store.transaction():
                        row=self.store.db.execute("SELECT * FROM runs WHERE id=? AND lease_until<=? AND status IN ('running','cancelling')",(entry["id"],now)).fetchone()
                        if not row:continue
                        run=dict(row)
                        job=self.store.db.execute("SELECT * FROM jobs WHERE id=?",(run["id"],)).fetchone()
                        status="queued";reason="worker_recovered"
                        config=json.loads(run["config"])
                        pending=self.pending_images(run['id'],json.loads(run['snapshot'] or '{}').get('stage_owner'))
                        if run["status"]=="cancelling" or self.store.get(run["id"],"control","cancel"):
                            status,reason="cancelled","user_cancelled"
                        elif pending and config["execution"]!="mock":
                            command=poll_command(pending[0])
                            explicit=json.loads(run["command"]) if run["command"] else None
                            if explicit and explicit["kind"]=="reconcile":command=explicit
                            status,reason=("queued","image_pending") if command else ("waiting_input","uncertain_external")
                            if command:
                                wait_reason=pending[0].get("external_state",{}).get("wait_reason") or "uncertain_external"
                                delay=pending[0]["external_state"]["poll_after_seconds"] if command["kind"]=="poll_image" else 0
                                self.store.db.execute("UPDATE runs SET command=?,next_run_at=? WHERE id=?",(canonical(command),now+delay,run["id"]))
                                if job:self.store.db.execute("UPDATE jobs SET status='waiting_input',reason=? WHERE id=?",(wait_reason,run["id"]))
                        elif run["command"] and job and job["status"] not in {"completed","cancelled","failed"}:
                            status,reason="queued","command_recovered"
                        elif job and job["status"] in {"waiting_input","waiting_confirmation","completed","cancelled","failed"}:
                            status,reason=job["status"],job["reason"]
                        snapshot=json.loads(run['snapshot'] or '{}')
                        if (snapshot.get('stage_owner') or config['platform_options'].get('visual_pipeline')==1) and status=='completed':
                            status,reason='queued','worker_recovered'
                        self.store.db.execute("UPDATE runs SET status=?,reason=?,owner=NULL,lease_until=NULL WHERE id=?",(status,reason,run["id"]))
                        if job and status!="queued":
                            self.store.db.execute("UPDATE jobs SET status=?,reason=? WHERE id=?",(status,reason,run["id"]))
                        if reason in PLATFORM_ACCOUNT_PAUSES and config["platform_options"].get("account_id"):
                            self.store.db.execute("INSERT OR REPLACE INTO resource_pauses VALUES(?,?)",(
                                "account:"+str(config["platform_options"]["account_id"]),reason))
                        scoped=run | {'config':config}
                        if collection_failure(self.store,scoped,status,reason):
                            risk=self.account_risk(account_resource(scoped),config['platform_options']) if (
                                reason in PLATFORM_ACCESS_PAUSES | {'captcha'} or reason=='login' and config.get('collection_only')) else None
                            keep_hold(self.store,scoped,risk)
                        if status=='cancelled' or capture_complete(self.store,run['id']):release_hold(self.store,run['id'])
                        self.store.db.execute("DELETE FROM leases WHERE run_id=? AND token=?",(run["id"],run["token"]))
                        self.store.db.execute("UPDATE node_runs SET status=?,reason=?,ended_at=?,elapsed_ms=NULL WHERE job=? AND status='running'",
                            ("retrying" if status=="queued" else "cancelled" if status=="cancelled" else "waiting_input",reason,now,run["id"]))
            except AgentError as error:
                if isinstance(error,LeaseLost):raise
                # A live owner still holds the kernel run lock. Expiry alone cannot authorize replay.
                if "Another task is running" not in str(error):raise

    def claim(self, owner: str | None=None, *, run_id=None, verification_item=None):
        self.recover()
        owner=owner or uuid.uuid4().hex
        now=time.time()
        with self.store.transaction():
            self.resume_verified_collections()
            candidates=list(self.store.db.execute("SELECT id FROM runs WHERE status='queued' AND next_run_at<=? ORDER BY priority DESC,created_at,id",(now,)))
            for entry in candidates:
                if run_id is not None and entry['id']!=run_id:continue
                run=self.run(entry["id"])
                if run['config']['platform_options'].get('workbench_live') and verification_item is None:continue
                keys=self.resources(run)
                account=next((key for key in keys if key.startswith('account:')),None)
                blocking=collection_hold(self.store,account) if account else None
                if blocking and blocking!=run['id']:continue
                if account and run['config'].get('collection_only'):
                    from .workbench_verification import in_progress
                    if in_progress(self.store,run['config']['platform_options'], excluding=verification_item):continue
                if account and registry.for_adapter(run['config']['platform_adapter']):
                    risk=self.account_risk(account,run['config']['platform_options'])
                    if risk.get('status')=='paused' and risk.get('reason') in PLATFORM_ACCOUNT_PAUSES | {'captcha'}:
                        reason=risk['reason'] if risk['reason']!='captcha' or run['config'].get('collection_only') else 'platform_restricted'
                        self.store.db.execute("INSERT OR IGNORE INTO resource_pauses VALUES(?,?)",(account,reason))
                        if blocking:
                            keep_hold(self.store,run,risk)
                            self.store.db.execute("UPDATE runs SET status='waiting_input',reason=?,command=NULL WHERE id=?",(reason,run['id']))
                            self.store.db.execute("UPDATE jobs SET status='waiting_input',reason=? WHERE id=?",(reason,run['id']))
                        continue
                if account and self.store.db.execute('''SELECT 1 FROM link_checks c JOIN batch_items i ON i.id=c.item_id
                    JOIN batches b ON b.id=i.batch_id WHERE c.status='running' AND c.lease_until>?
                    AND json_extract(b.request,'$.config.collection_only')=1
                    AND 'account:' || json_extract(b.request,'$.config.platform_options.account_id')=? LIMIT 1''', (now,account)).fetchone():continue
                if any(self.store.db.execute("SELECT 1 FROM leases WHERE resource=? UNION ALL SELECT 1 FROM resource_pauses WHERE resource=?",(k,k)).fetchone() for k in keys):
                    continue
                token=run["token"]+1;until=now+self.policy.lease_seconds
                snapshot=run["snapshot"] or self.snapshot(run)
                retry_policy=run["retry_policy"] or {"max_retries":self.policy.max_retries,"retry_delay":self.policy.retry_delay}
                self.store.db.execute("UPDATE runs SET status='running',reason=NULL,owner=?,token=?,lease_until=?,snapshot=?,retry_policy=? WHERE id=?",
                    (owner,token,until,canonical(snapshot),canonical(retry_policy),run["id"]))
                for key in keys:self.store.db.execute("INSERT INTO leases VALUES(?,?,?,?,?)",(key,owner,run["id"],token,until))
                return self.run(run["id"])
        return None

    def heartbeat(self, ident: str, owner: str, token: int):
        with self.store.transaction():
            self.assert_lease(ident,owner,token)
            until=time.time()+self.policy.lease_seconds
            self.store.db.execute("UPDATE runs SET lease_until=? WHERE id=?",(until,ident))
            self.store.db.execute("UPDATE leases SET expires_at=? WHERE run_id=? AND owner=? AND token=?",(until,ident,owner,token))

    def finish(self, ident: str, owner: str, token: int, result: dict):
        with self.store.transaction():
            self.assert_lease(ident,owner,token)
            run=self.run(ident)
            status=result["status"];reason=result.get("reason");retries=run["retries"];next_at=0
            retry_policy=run["retry_policy"]
            if run["status"]=="cancelling" or self.store.get(ident,"control","cancel"):
                status,reason="cancelled","user_cancelled"
                self.store.db.execute("UPDATE jobs SET status=?,reason=? WHERE id=?",(status,reason,ident))
            if status not in {"waiting_input","waiting_confirmation","failed","completed","cancelled"}:
                status,reason="failed","Workflow returned a nonterminal execution state"
            deferred=reason=="resource_busy"
            pending=self.pending_images(ident,run.get('stage_owner'))
            command=None
            if pending and not deferred and run["config"]["execution"]!="mock" and status not in {"cancelled","completed"}:
                command=poll_command(pending[0])
                reason="image_pending" if command else pending[0].get("external_state",{}).get("wait_reason") or "uncertain_external"
                status="waiting_input"
                self.store.db.execute("UPDATE jobs SET status=?,reason=? WHERE id=?",(status,reason,ident))
            collection_failed=collection_failure(self.store,run,status,reason)
            if collection_failed:
                risk=self.account_risk(account_resource(run),run['config']['platform_options']) if (
                    reason in PLATFORM_ACCESS_PAUSES | {'captcha'} or reason=='login' and run['config'].get('collection_only')) else None
                keep_hold(self.store,run,risk)
                if status=='failed' or reason not in PLATFORM_ACCOUNT_PAUSES:
                    failure=reason
                    reason=reason if reason in {'collection_checkpoint','needs_evidence','platform_timeout','platform_connection','product_unavailable'} else 'collection_failed'
                    if status=='failed':
                        self.store.db.execute("""INSERT INTO records VALUES(?,?,?,?) ON CONFLICT(job,kind,key) DO UPDATE SET data=excluded.data""",
                            (ident,'waiting','current',canonical({'reason':reason,'message':failure})))
                    status='waiting_input'
                    self.store.db.execute("UPDATE jobs SET status=?,reason=? WHERE id=?",(status,reason,ident))
            if status in {'completed','cancelled'} or capture_complete(self.store,ident):release_hold(self.store,ident)
            if reason=="resource_busy":
                status="queued";next_at=time.time()+1
            elif command:
                status="queued";next_at=time.time()+pending[0]["external_state"]["poll_after_seconds"]
            elif status=="waiting_input" and reason=="platform_budget":
                due=(result.get("waiting") or {}).get("retry_at")
                if type(due) in {int,float} and time.time()<due<=time.time()+3600:status="queued";next_at=due
            elif not collection_failed and status=="waiting_input" and reason in {"model_error","stage_timeout","pi_process_exit","execution_error","platform_timeout","platform_connection"} and retries<retry_policy["max_retries"]:
                next_at=time.time()+min(300,retry_policy["retry_delay"]*(2**retries));retries+=1
                status,reason="queued","retry_backoff"
            account_pauses=PLATFORM_ACCOUNT_PAUSES-{'login'} if run['config']['platform_options'].get('workbench_live') else PLATFORM_ACCOUNT_PAUSES
            if result.get("reason") in account_pauses:
                for key in self.resources(run):
                    if key.startswith("account:"):
                        self.store.db.execute("INSERT OR REPLACE INTO resource_pauses VALUES(?,?)",(key,result["reason"]))
            self.store.db.execute("UPDATE runs SET status=?,reason=?,next_run_at=?,retries=?,command=NULL,owner=NULL,lease_until=NULL WHERE id=?",
                (status,reason,next_at,retries,ident))
            if (reason=="resource_busy" or (reason=="platform_budget" and status=="queued")) and run["command"]:
                self.store.db.execute("UPDATE runs SET command=? WHERE id=?",(canonical(run["command"]),ident))
            elif command:self.store.db.execute("UPDATE runs SET command=? WHERE id=?",(canonical(command),ident))
            self.store.db.execute("DELETE FROM leases WHERE run_id=? AND owner=? AND token=?",(ident,owner,token))
            from .pipeline_workers import finish
            finish(self.store,run,result,status,reason)
        return self.run(ident)

    def priority(self, ident: str, value: int):
        if type(value) is not int or abs(value)>1_000_000:raise AgentError("Priority must be an integer within +/-1000000")
        with self.store.transaction():
            run=self.run(ident)
            if run["status"]!="queued":raise AgentError("Priority can only change for queued runs")
            self.store.db.execute("UPDATE runs SET priority=? WHERE id=?",(value,ident))

    def account_risk(self, resource: str, options=None):
        from .browser_session import account_store
        path=account_store({"session_directory":str(self.store.root/"platform-sessions")} | (options or {}) |
            {"account_id":resource.removeprefix("account:")})/"risk.json"
        return json.loads(path.read_text()) if path.exists() else {}

    def unblock(self, resource: str):
        with self.store.transaction():
            if collection_hold(self.store,resource):
                raise AgentError('Authorize retry or skip of the interrupted collection before releasing its account queue')
            pause=self.store.db.execute("SELECT reason FROM resource_pauses WHERE resource=?",(resource,)).fetchone()
            cancelled=self.store.get(resource,'collection_recovery','cancelled_pause')
            run=self.run(cancelled['run_id']) if cancelled else None
            original_restriction=run and self.store.get(run['id'],'collection_recovery','restriction')
            if pause and (pause[0] in PLATFORM_ACCESS_PAUSES | {'captcha'} or original_restriction):
                state=self.account_risk(resource,run['config']['platform_options'] if run else None)
                if state.get("status")!="active" or state.get("access_verified") is not True or (
                    run and (not state.get('verification_url') or not self.matches_restriction(run['id'],state))):
                    raise AgentError("Platform access remains paused; verify the original product details before unblocking")
            if pause and pause[0]=='login' and run and not original_restriction and not self.collection_login_verified(run):
                raise AgentError('Platform login remains paused; verify the dedicated browser session before unblocking')
            self.store.db.execute("DELETE FROM resource_pauses WHERE resource=?",(resource,))
            self.store.db.execute("DELETE FROM records WHERE job=? AND kind='collection_recovery' AND key='cancelled_pause'",(resource,))

    def matches_restriction(self,ident,risk):
        requirement=self.store.get(ident,'collection_recovery','restriction')
        if not requirement:return True
        verified_at=risk.get('verified_at')
        detected_at=requirement['detected_at']
        return risk.get('verification_url')==requirement['verification_url'] and isinstance(verified_at,(int,float)) and (
            not isinstance(detected_at,(int,float)) or verified_at>=detected_at)

    def collection_login_verified(self,run):
        from .platforms.accounts import session_report as session_status
        state=session_status({'session_directory':str(self.store.root/'platform-sessions')} | run['config']['platform_options'])
        return state['status']=='authenticated' and not state['verification_required']

    def collection_session_recovered(self,resource,options):
        from .platforms.accounts import session_report as session_status
        risk=self.account_risk(resource,options)
        pause=self.store.db.execute('SELECT reason FROM resource_pauses WHERE resource=?',(resource,)).fetchone()
        return (risk.get('status')!='paused'
            and (not pause or pause[0] not in PLATFORM_ACCESS_PAUSES | {'captcha'} or (
                risk.get('status')=='active' and risk.get('access_verified') is True and bool(risk.get('verification_url'))))
            and not session_status(options)['verification_required'])

    def resume_verified_collections(self):
        holds=self.store.db.execute('''SELECT h.resource,h.run_id FROM collection_holds h JOIN runs r ON r.id=h.run_id
            WHERE r.status='waiting_input' AND r.reason IN ('login','captcha','platform_restricted','platform_detail_missing')
            AND json_extract(r.config,'$.collection_only')=1''').fetchall()
        for hold in holds:
            run=self.run(hold['run_id'])
            options=run['config']['platform_options']
            if options.get('workbench_live'):continue
            from .workbench_verification import in_progress
            if in_progress(self.store,options):continue
            if (self.collection_session_recovered(hold['resource'],options)
                and 'retry_collection' in (self.collection_recovery_actions(run) or [])):
                from .links import requeue_collection_links
                self.recover_collection(run['id'],'retry')
                requeue_collection_links(self.store,options['account_id'])

    def collection_recovery_actions(self,run):
        resource=account_resource(run)
        if not resource or not has_recovery_hold(self.store,run) or run['status'] not in {'waiting_input','failed'}:
            return None
        options=run['config']['platform_options']
        risk=self.account_risk(resource,options)
        pause=self.store.db.execute('SELECT reason FROM resource_pauses WHERE resource=?',(resource,)).fetchone()
        reason=pause[0] if pause else run['reason']
        if reason in PLATFORM_ACCESS_PAUSES | {'captcha'} and options.get('workbench_live') and risk.get('status')=='paused':
            return ['inspect_platform_restriction','manual_import']
        if risk.get('status')=='paused' or (reason in PLATFORM_ACCESS_PAUSES | {'captcha'} and
            (risk.get('status')!='active' or risk.get('access_verified') is not True or not risk.get('verification_url'))):
            return ['inspect_platform_restriction']
        if reason in PLATFORM_ACCESS_PAUSES | {'captcha'} and not self.matches_restriction(run['id'],risk):
            return ['inspect_platform_restriction']
        if reason=='login' and (not self.collection_login_verified(run) or not self.matches_restriction(run['id'],risk)):
            return ['inspect_platform_restriction']
        return (['restart_collection'] if run['reason']=='collection_checkpoint' else ['retry_collection'])+['skip_collection']

    def recover_collection(self,ident,action):
        labels={'retry':'retry_collection','restart':'restart_collection','skip':'skip_collection'}
        with self.store.transaction():
            run=self.run(ident);resource=account_resource(run)
            actions=self.collection_recovery_actions(run) or []
            if not isinstance(action,str) or action not in labels or labels[action] not in actions:
                raise AgentError('Collection recovery is unavailable; verify the original product access or reload the task state')
            self.store.db.execute("INSERT INTO events(job,stage,type,data) VALUES(?,?,?,?)",(
                ident,'queue','collection_recovery_authorized',canonical({'action':action,'prior_reason':run['reason']})))
            self.store.db.execute('DELETE FROM resource_pauses WHERE resource=?',(resource,))
            if action=='skip':
                self.store.db.execute("UPDATE runs SET status='cancelled',reason='collection_skipped',command=NULL WHERE id=?",(ident,))
                self.store.db.execute("UPDATE jobs SET status='cancelled',reason='collection_skipped' WHERE id=?",(ident,))
                release_hold(self.store,ident)
            else:
                prior=self.store.get(ident,'collection_recovery','attempt',{})
                requires_checkpoint = action=='retry'
                if requires_checkpoint and run['config'].get('collection_only'):
                    from .collection_recovery import attempt_options
                    directory = Path(attempt_options(self.store, ident, self.store.root/'jobs'/ident/'assets')['asset_directory'])
                    requires_checkpoint = (directory/'.reference-set-seed.json').is_file()
                attempt={'require_checkpoint':requires_checkpoint,'fresh_id':uuid.uuid4().hex if action=='restart' else prior.get('fresh_id')}
                self.store.db.execute("""INSERT INTO records VALUES(?,?,?,?) ON CONFLICT(job,kind,key) DO UPDATE SET data=excluded.data""",
                    (ident,'collection_recovery','attempt',canonical(attempt)))
                self.store.db.execute("UPDATE runs SET status='queued',reason=NULL,next_run_at=0,command=? WHERE id=?",
                    (canonical({'kind':'resume','payload':{}}),ident))
        return self.run(ident)

    def increase_budget(self, scope: str, ident: str, limits: dict):
        with self.store.transaction():
            prior=self.budget(scope,ident)
            if not prior or not limits or any(k not in prior or type(v) is not int or v<=prior[k]["limit"] or v>1_000_000_000 for k,v in limits.items()):
                raise AgentError("Known aggregate budget fields must explicitly increase")
            for kind,value in limits.items():
                self.store.db.execute("UPDATE budget_accounts SET ceiling=? WHERE scope=? AND id=? AND kind=?",(value,scope,ident,kind))

    def enqueue(self, ident: str, kind: str="resume", payload: dict | None=None):
        payload=payload or {}
        if kind=="input" and payload.get("target"):
            payload=payload | {"target":freeze_image(self.store.root,payload["target"])}
        command={"kind":kind,"payload":payload}
        with self.store.transaction():
            run=self.run(ident)
            resource=account_resource(run)
            if resource and collection_hold(self.store,resource)==ident:
                raise AgentError('Use explicit collection recovery to retry or skip this task')
            if run["command"] and all(run["command"].get(k)==v for k,v in command.items()):return run
            if kind=="resume" and run["status"]=="queued":return run
            if run["status"] in {"running","cancelling","queued"}:
                raise AgentError("Run is already queued or executing")
            job=self.store.db.execute("SELECT * FROM jobs WHERE id=?",(ident,)).fetchone()
            status=job["status"] if job else run["status"]
            reason=job["reason"] if job else run["reason"]
            command["wait_reason"]=reason
            if kind=='refine_learning':
                from .learning_refinement import validate_start
                validate_start(self.store,ident,**payload)
            required={"input":"waiting_input","references":"waiting_input","budget":"waiting_input","decision":"waiting_confirmation","notify":"waiting_confirmation",'learning_decision':'waiting_input','model_budget':'waiting_input'}
            cancelled_model_reconcile=kind=='model_budget' and status=='cancelled' and payload.get('call_id') and not payload.get('scope') and not payload.get('limits')
            if kind in required and status!=required[kind] and not cancelled_model_reconcile:raise AgentError("Run is not awaiting this action")
            if kind=='production_start':
                if payload or status!='waiting_input' or reason!='production_start' or job or run['config'].get('production_workflow_version')!=2:
                    raise AgentError('Run is not awaiting its initial production confirmation')
                items=[json.loads(row[0]) for row in self.store.db.execute("SELECT data FROM batch_items WHERE run_id=? AND status='grouped'",(ident,))]
                if sum(i['kind']=='url' and i['role']=='reference' for i in items)!=1 or sum(i['kind']=='image' and i['role']=='target' for i in items)!=int(not run['config']['learning_only']):
                    raise AgentError('Validated seed or frozen target is missing')
            elif kind=="resume":
                if status!="waiting_input":raise AgentError("Only a waiting run can resume")
                legacy_learning=reason=='learning_review' and run['config'].get('learning_only') and not self.store.get(ident,'waiting','current',{}).get('review_id')
                from .frozen_platform import FROZEN_ADAPTER
                issues=(self.store.get(ident,'learning_quality','1') or {}).get('issues',[]) if reason=='learning_quality' else []
                scope_recovery=(run['config'].get('learning_only') and run['config']['platform_adapter']==FROZEN_ADAPTER
                                and issues and all(issue['error']=='single_product_general' for issue in issues))
                proposal=self.store.get(ident,'model_switch','current') if reason=='model_switch' else None
                approved_switch=proposal and self.store.get(ident,'model_switch_confirmations',proposal['hash'])
                waiting=self.store.get(ident,'waiting','current',{})
                before_submission=(reason in {'provider_disabled','authorization'} and
                    (waiting.get('message') or '').startswith(('relay_live_disabled:', 'relay_key_missing:')))
                album_quality=reason=='quality_evidence' and bool(run['snapshot'].get('album_generation'))
                if reason not in PLATFORM_ACCOUNT_PAUSES | {"model_error","stage_timeout","pi_process_exit","execution_error","budget_exceeded","platform_budget","platform_timeout","platform_connection"} and not (legacy_learning or scope_recovery or approved_switch or before_submission or album_quality):
                    raise AgentError("Supply the required input, references or reconciliation before resuming")
                if reason=="budget_exceeded":
                    config=AgentConfig.model_validate(run["config"])
                    if any(used>=getattr(config.limits,k) for k,used in self.store.counters(ident).items()):
                        raise AgentError("Increase the run budget before resuming")
                    for counter in self.store.db.execute("SELECT kind,used FROM counters WHERE job=? AND kind LIKE 'stage:%'",(ident,)):
                        stage_key=counter["kind"][len("stage:"):].rsplit(":",1)[0]
                        stage=self.store.db.execute("SELECT status FROM stages WHERE job=? AND key=?",(ident,stage_key)).fetchone()
                        if stage and stage[0]=="succeeded":continue
                        ceiling=config.limits.stage_requests if counter["kind"].endswith(":model_requests") else config.limits.stage_tools
                        if counter["used"]>=ceiling:raise AgentError("Increase the exhausted stage budget before resuming")
                    for scope,key in self.store.queue_budget_scopes(ident):
                        if any(b["used"]>=b["limit"] for b in self.budget(scope,key).values()):
                            raise AgentError("Increase the aggregate budget before resuming")
            elif kind=="references" and reason!="needs_evidence":raise AgentError("Run is not awaiting references")
            elif kind=="budget" and reason!="budget_exceeded":raise AgentError("Run is not awaiting budget")
            elif kind=='learning_decision':
                from .learning_review import validate_learning_decision
                review=self.store.get(ident,'learning_reviews',payload.get('review_id',''))
                waiting=self.store.get(ident,'waiting','current',{})
                if reason!='learning_review' or not review or waiting.get('review_id')!=review['id']:raise AgentError('Run is not awaiting this learning review')
                validate_learning_decision(review,payload.get('decision'))
            elif kind=='image_set_decision':
                from .image_sets import validate_review_decision
                validate_review_decision(self.store,ident,payload['review_id'],payload['decision'])
            elif kind=='album_copy':
                from .skill_layers import confirm_detected_copy
                preview=self.store.get(ident,'album_copy_review','current')
                if reason!='album_copy_review' or not preview:raise AgentError('该任务当前没有待核对的识别文案。')
                confirm_detected_copy(preview,payload)
            elif kind=='model_budget' and reason not in {'model_budget_unknown','model_budget_exceeded'} and not cancelled_model_reconcile:raise AgentError('Run is not awaiting model budget reconciliation')
            elif kind=="reconcile" and reason not in {"uncertain_external","image_pending","image_timeout","image_auth","image_failed","provider_disabled"} and status!="cancelled":raise AgentError("Run is not awaiting reconciliation")
            elif kind not in {"input","references","budget","decision","reconcile","notify",'learning_decision','model_budget','refine_learning'}:raise AgentError("Unknown queue action")
            if kind=="input" and not any(payload.get(k) for k in ("target","brief","feedback","production")):
                raise AgentError("Input must supply a target, brief or feedback")
            if kind=="input":
                needed={"target_input":"target","target_selection":"target","target_is_learning_sample":"target",
                        "design_brief":"brief","needs_revision":"feedback",**{r:'production' for r in ('production_selection','target_mask','clean_background','provider_capability','label_overflow','label_design','label_font')}}.get(reason)
                if not needed or not str(payload.get(needed) or "").strip():raise AgentError("Supply the specific missing input for this wait")
            if kind=="budget":
                config=AgentConfig.model_validate(run["config"])
                values={k:v for k,v in payload.items() if v is not None}
                if not values or any(k not in type(config.limits).model_fields or v<=getattr(config.limits,k) for k,v in values.items()):
                    raise AgentError("Run budget fields must explicitly increase")
                AgentConfig.model_validate(config.model_dump() | {"limits":config.limits.model_dump() | values})
            if kind=='model_budget':
                from .domain import CostLimits
                from .relay import validated_usage
                if 'allow_unknown_call' in payload:
                    call=payload['allow_unknown_call'];note=payload.get('note')
                    if (set(payload)!={'allow_unknown_call','note'} or reason!='model_budget_unknown'
                            or not isinstance(call,str) or not isinstance(note,str) or not note.strip() or len(note)>1000
                            or not self.store.db.execute("SELECT 1 FROM model_calls WHERE job=? AND id=? AND status='unknown'",(ident,call)).fetchone()):
                        raise AgentError('Supply the unknown call identity and explicit continuation reason')
                elif set(payload)-{'scope','limits','call_id','receipt'}:raise AgentError('Unknown model budget action fields')
                elif payload.get('scope') is not None:
                    if payload.get('scope') not in {'run','task','batch'} or payload.get('call_id') is not None or payload.get('receipt') is not None:raise AgentError('Supply exactly one model budget action')
                    CostLimits.model_validate(payload.get('limits'))
                else:
                    if payload.get('limits') is not None or not isinstance(payload.get('call_id'),str):raise AgentError('Supply a model call identity and receipt')
                    receipt=validated_usage(payload.get('receipt'))
                    call=self.store.db.execute('SELECT reservation FROM model_calls WHERE job=? AND id=?',(ident,payload['call_id'])).fetchone()
                    if not call:raise AgentError('Unknown model call identity')
                    image=json.loads(call['reservation']).get('kind')=='image_calls'
                    if not all(k in receipt for k in (['model','cost','billing_unit'] if image else ['model','prompt_tokens','completion_tokens'])):raise AgentError('Manual reconciliation needs complete model or image usage')
            if any(self.store.db.execute("SELECT 1 FROM resource_pauses WHERE resource=?",(key,)).fetchone() for key in self.resources(run)):
                raise AgentError("Resource is paused; explicitly unblock it after resolving login/risk")
            self.store.db.execute("UPDATE runs SET status='queued',reason=NULL,next_run_at=0,command=? WHERE id=?",(canonical(command),ident))
            self.store.db.execute("INSERT INTO events(job,stage,type,data) VALUES(?,?,?,?)",(ident,"queue","command_enqueued",canonical(command)))
        return self.run(ident)

    def cancel(self, ident: str):
        with self.store.transaction():
            run=self.run(ident)
            resource=account_resource(run)
            held=has_recovery_hold(self.store,run)
            if run["status"] in {"completed","cancelled"} or run['status']=='failed' and not held:return run
            status="cancelling" if run["owner"] else "cancelled"
            if held and status=='cancelled':
                if run['reason'] in PLATFORM_ACCOUNT_PAUSES:
                    self.store.db.execute("INSERT OR IGNORE INTO resource_pauses VALUES(?,?)",(resource,run['reason']))
                pause=self.store.db.execute('SELECT reason FROM resource_pauses WHERE resource=?',(resource,)).fetchone()
                if pause and pause[0] in PLATFORM_ACCOUNT_PAUSES:
                    self.store.db.execute("""INSERT INTO records VALUES(?,?,?,?) ON CONFLICT(job,kind,key) DO UPDATE SET data=excluded.data""",
                        (resource,'collection_recovery','cancelled_pause',canonical({'run_id':ident})))
                release_hold(self.store,ident)
            self.store.db.execute("UPDATE runs SET status=?,reason='user_cancelled',command=NULL WHERE id=?",(status,ident))
            self.store.db.execute("INSERT OR IGNORE INTO records VALUES(?,?,?,?)",(ident,"control","cancel",canonical({"requested":True})))
            job=self.store.db.execute("SELECT status FROM jobs WHERE id=?",(ident,)).fetchone()
            if job:
                self.store.db.execute("UPDATE jobs SET status=?,reason='user_cancelled' WHERE id=?",(status,ident))
        return self.run(ident)
