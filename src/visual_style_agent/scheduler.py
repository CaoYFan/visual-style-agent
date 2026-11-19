from __future__ import annotations

import json
import time
import uuid
from pathlib import Path

from .domain import AgentConfig, AgentError, Batch, BrandTask, LeaseLost, QueuePolicy, Run
from .intake import Intake, freeze_image
from .storage import Store, canonical, run_lock
from .relay_images import poll_command


class Scheduler:
    def __init__(self, root: Path, policy: QueuePolicy | None=None):
        self.store=Store(root)
        self.policy=policy or QueuePolicy()
        self.intake=Intake(self.store)

    def close(self):
        self.store.close()

    def run(self, ident: str):
        row=self.store.db.execute("SELECT * FROM runs WHERE id=?",(ident,)).fetchone()
        if not row:raise AgentError("Unknown queued run")
        result=dict(row)
        for field in ("config","snapshot","command","retry_policy"):
            result[field]=json.loads(result[field]) if result[field] else None
        result['config'].setdefault('collection_design_version',None)
        result['config'].setdefault('learning_refinement_version',None)
        result["usage"]=self.store.counters(ident)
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
                        pending=[op for op in self.store.records(run["id"],"image_operations") if op["status"] in {"running","failed"} and not op.get("retry_authorized")]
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
                        self.store.db.execute("UPDATE runs SET status=?,reason=?,owner=NULL,lease_until=NULL WHERE id=?",(status,reason,run["id"]))
                        if job and status!="queued":
                            self.store.db.execute("UPDATE jobs SET status=?,reason=? WHERE id=?",(status,reason,run["id"]))
                        if reason in {"login","platform_restricted"} and config["platform_options"].get("account_id"):
                            self.store.db.execute("INSERT OR REPLACE INTO resource_pauses VALUES(?,?)",(
                                "account:"+str(config["platform_options"]["account_id"]),reason))
                        self.store.db.execute("DELETE FROM leases WHERE run_id=? AND token=?",(run["id"],run["token"]))
                        self.store.db.execute("UPDATE node_runs SET status=?,reason=?,ended_at=?,elapsed_ms=NULL WHERE job=? AND status='running'",
                            ("retrying" if status=="queued" else "cancelled" if status=="cancelled" else "waiting_input",reason,now,run["id"]))
            except AgentError as error:
                if isinstance(error,LeaseLost):raise
                # A live owner still holds the kernel run lock. Expiry alone cannot authorize replay.
                if "Another task is running" not in str(error):raise

    def claim(self, owner: str | None=None):
        self.recover()
        owner=owner or uuid.uuid4().hex
        now=time.time()
        with self.store.transaction():
            candidates=list(self.store.db.execute("SELECT id FROM runs WHERE status='queued' AND next_run_at<=? ORDER BY priority DESC,created_at,id",(now,)))
            for entry in candidates:
                run=self.run(entry["id"])
                keys=self.resources(run)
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
            pending=[op for op in self.store.records(ident,"image_operations") if op["status"] in {"running","failed"} and not op.get("retry_authorized")]
            command=None
            if pending and not deferred and run["config"]["execution"]!="mock" and status not in {"cancelled","completed"}:
                command=poll_command(pending[0])
                reason="image_pending" if command else pending[0].get("external_state",{}).get("wait_reason") or "uncertain_external"
                status="waiting_input"
                self.store.db.execute("UPDATE jobs SET status=?,reason=? WHERE id=?",(status,reason,ident))
            if reason=="resource_busy":
                status="queued";next_at=time.time()+1
            elif command:
                status="queued";next_at=time.time()+pending[0]["external_state"]["poll_after_seconds"]
            elif status=="waiting_input" and reason=="platform_budget":
                due=(result.get("waiting") or {}).get("retry_at")
                if type(due) in {int,float} and time.time()<due<=time.time()+3600:status="queued";next_at=due
            elif status=="waiting_input" and reason in {"model_error","stage_timeout","pi_process_exit","execution_error","platform_timeout","platform_connection"} and retries<retry_policy["max_retries"]:
                next_at=time.time()+min(300,retry_policy["retry_delay"]*(2**retries));retries+=1
                status,reason="queued","retry_backoff"
            if result.get("reason") in {"login","platform_restricted"}:
                for key in self.resources(run):
                    if key.startswith("account:"):
                        self.store.db.execute("INSERT OR REPLACE INTO resource_pauses VALUES(?,?)",(key,result["reason"]))
            self.store.db.execute("UPDATE runs SET status=?,reason=?,next_run_at=?,retries=?,command=NULL,owner=NULL,lease_until=NULL WHERE id=?",
                (status,reason,next_at,retries,ident))
            if (reason=="resource_busy" or (reason=="platform_budget" and status=="queued")) and run["command"]:
                self.store.db.execute("UPDATE runs SET command=? WHERE id=?",(canonical(run["command"]),ident))
            elif command:self.store.db.execute("UPDATE runs SET command=? WHERE id=?",(canonical(command),ident))
            self.store.db.execute("DELETE FROM leases WHERE run_id=? AND owner=? AND token=?",(ident,owner,token))
        return self.run(ident)

    def priority(self, ident: str, value: int):
        if type(value) is not int or abs(value)>1_000_000:raise AgentError("Priority must be an integer within +/-1000000")
        with self.store.transaction():
            run=self.run(ident)
            if run["status"]!="queued":raise AgentError("Priority can only change for queued runs")
            self.store.db.execute("UPDATE runs SET priority=? WHERE id=?",(value,ident))

    def unblock(self, resource: str):
        with self.store.transaction():
            pause=self.store.db.execute("SELECT reason FROM resource_pauses WHERE resource=?",(resource,)).fetchone()
            if pause and pause[0]=="platform_restricted":
                from .browser_session import account_store
                path=account_store({"account_id":resource.removeprefix("account:"),"session_directory":str(self.store.root/"platform-sessions")})/"risk.json"
                state=json.loads(path.read_text()) if path.exists() else {}
                if state.get("status")!="active" or state.get("access_verified") is not True:
                    raise AgentError("Platform access remains paused; verify the original product details before unblocking")
            self.store.db.execute("DELETE FROM resource_pauses WHERE resource=?",(resource,))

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
                if reason not in {"model_error","stage_timeout","pi_process_exit","execution_error","login","platform_restricted","budget_exceeded","platform_budget","platform_timeout","platform_connection"} and not legacy_learning:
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
                    for scope,key in (("batch",run["batch_id"]),("task",run["task_id"])):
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
                if set(payload)-{'scope','limits','call_id','receipt'}:raise AgentError('Unknown model budget action fields')
                if payload.get('scope') is not None:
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
            if run["status"] in {"completed","cancelled","failed"}:return run
            status="cancelling" if run["owner"] else "cancelled"
            self.store.db.execute("UPDATE runs SET status=?,reason='user_cancelled',command=NULL WHERE id=?",(status,ident))
            self.store.db.execute("INSERT OR IGNORE INTO records VALUES(?,?,?,?)",(ident,"control","cancel",canonical({"requested":True})))
            job=self.store.db.execute("SELECT status FROM jobs WHERE id=?",(ident,)).fetchone()
            if job:
                self.store.db.execute("UPDATE jobs SET status=?,reason='user_cancelled' WHERE id=?",(status,ident))
        return self.run(ident)
