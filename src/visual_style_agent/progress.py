from __future__ import annotations

import json
import time

from langgraph.errors import GraphInterrupt

from .domain import Cancelled, LeaseLost, NeedsInput, NodeSnapshot
from .storage import canonical, digest


def graph_key(name: str, state: dict):
    generation=f"generation-{state.get('review_revision',1)}"
    if name=="reference":return f"round-{state['round']+1}/reference"
    if name=="package":return f"skill-{state['skill_revision']}/package"
    if name=='learning_changes':return f"skill-{state['skill_revision']+1}/learning_changes"
    if name=='learning_review' and state.get('skill_revision',1)>1:return f"skill-{state['skill_revision']}/learning_review"
    if name=="generate":return f"{generation}-attempt-{state['attempt']}/generate"
    if name in {"task_input","production_input","analyze_target","retry_input"}:return f"{generation}/{name}"
    if name in {"review","notify","wait","changes"}:return f"review-{state.get('review_revision',1)}/{name}"
    if name=='set_review':return f"image-set-review-{state.get('review_revision',1)}/{name}"
    if name=='batch_review':return f"image-set-batch-{state.get('image_set_batch')}-{state.get('review_revision',1)}/{name}"
    if name=='set_plan' and state.get('image_set_batch') and state.get('image_set_plan'):return f"set_plan/{state['image_set_batch']}"
    return name


def workflow_definition(config=None,reuse=False):
    if (config or {}).get('collection_only'):
        return {'schema_version':1,'nodes':[{'id':key,'kind':'graph'} for key in ('prepare','collect_set')],
                'edges':[{'from':'prepare','to':'collect_set'}],'transitions':[],'dynamic_nodes':''}
    count=(config or {}).get("reference_count",5)
    if not 1<=count<=20:raise ValueError("reference_count must be between 1 and 20")
    planned=["prepare"]+(["reuse"] if reuse else ["seed",*[f"round-{i}/reference" for i in range(1,count+1)],"synthesize","skill-1/package"])+[
        "generation-1/task_input","generation-1/analyze_target","generation-1-attempt-0/generate","review-1/review","review-1/notify","review-1/wait"]
    if (config or {}).get("learning_only"):planned=planned[:planned.index("generation-1/task_input")]+["learning_review"]
    elif (config or {}).get('require_learning_review'):planned.insert(planned.index('generation-1/task_input'),'learning_review')
    if (config or {}).get('controlled_production') and not (config or {}).get('learning_only'):
        planned.insert(planned.index('generation-1/analyze_target'),'generation-1/production_input')
    return {"schema_version":1,"nodes":[{"id":key,"kind":"graph"} for key in planned],
        "edges":[{"from":a,"to":b} for a,b in zip(planned,planned[1:])],
        "transitions":[{'event':'approve_learning','action':'accept_current_learning_hash_and_complete'},{'event':'learning_changes','action':'revise_and_package_new_learning_version'},{'event':'reject_learning','action':'cancel_learning_run'}] if (config or {}).get("learning_only") else [{"event":"quality_failed","action":"new_generation_attempt_or_wait_revision"},
            {"event":"task_changes","action":"analyze_target_with_new_review_revision"},
            {"event":"skill_changes","action":"package_new_skill_then_reload"},
            {"event":"approve","action":"complete_current_run"},{"event":"reject","action":"cancel_current_run"}]+([
                {'event':'approve_learning','action':'continue_to_target_input'},
                {'event':'learning_changes','action':'revise_and_package_new_learning_version'},
                {'event':'reject_learning','action':'cancel_before_generation'}] if (config or {}).get('require_learning_review') else []),
        "dynamic_nodes":"New review revisions and repair attempts appear with distinct node keys; model/tool/check nodes link to parent."}


class NodeSpan:
    def __init__(self, store, job, key, kind, inputs, metadata):
        self.store,self.job,self.key,self.kind=store,job,key,kind
        self.inputs,self.metadata=inputs,metadata
        self.metadata["usage_scope"]="inclusive"
        self.result=None

    def __enter__(self):
        self.store.check_owner()
        self.parent=self.store.active_node
        self.started=time.time();self.clock=time.monotonic();self.used=self.store.counters(self.job)
        with self.store.transaction():
            self.store.db.execute("UPDATE node_runs SET status='retrying',reason='process_interrupted',ended_at=? WHERE job=? AND node_key=? AND status='running'",
                                  (self.started,self.job,self.key))
            self.attempt=self.store.db.execute("SELECT COALESCE(MAX(attempt),0)+1 FROM node_runs WHERE job=? AND node_key=?",(self.job,self.key)).fetchone()[0]
            self.store.db.execute("INSERT INTO node_runs VALUES(?,?,?,?,?,'running',?,NULL,NULL,?,?,NULL,NULL,NULL,?)",
                (self.job,self.key,self.attempt,self.kind,self.parent,self.started,digest(self.inputs),canonical({}),canonical(self.metadata)))
        self.store.active_node=self.key
        return self

    def __exit__(self, typ, error, traceback):
        self.store.active_node=self.parent
        if isinstance(error,LeaseLost):return False
        status="succeeded";reason=None;message=None
        if isinstance(error,GraphInterrupt):
            status="waiting_input"
            interrupts=error.args[0] if error.args else []
            reason=interrupts[0].value.get("reason") if interrupts else "input"
        elif isinstance(error,NeedsInput):status,reason,message="waiting_input",error.reason,str(error)
        elif isinstance(error,Cancelled):status,reason,message="cancelled","user_cancelled",str(error)
        elif error is not None:status,reason,message="failed","execution_error",str(error)
        result=self.result or {}
        if isinstance(result,dict) and (result.get("passed") is False):
            checks=result.get('checks') or result.get('run',{}).get('evaluation',{}).get('checks',[])
            uncertain=any(c['status']=='uncertain' for c in checks) and not any(c['status']=='mismatch' for c in checks)
            status,reason=('succeeded','quality_uncertain') if uncertain else ('failed','quality_not_passed')
        if isinstance(result,dict) and self.key.endswith("/notify") and result.get("notification_status")=="failed":
            status,reason="failed","notification_failed"
        if self.key=="prepare" and isinstance(result,dict) and result.get("status")=="waiting_input":
            status,reason="waiting_input",result.get("reason")
        outputs={}
        if isinstance(result,dict):
            run=result.get("run",result)
            if isinstance(run,dict):
                for field in ("outputs","evaluation","skill_hash","id"):
                    if field in run:outputs[field]=run[field]
            if result.get("artifact"):outputs["artifact"]=result["artifact"]
            if result.get("details"):outputs["outputs"]=result["details"].get("outputs",[])
            if self.kind=="model":outputs["stage_run_id"]=self.key
        usage={key:value-self.used.get(key,0) for key,value in self.store.counters(self.job).items()}
        try:
            self.store.check_owner()
            with self.store.transaction():
                self.store.db.execute("UPDATE node_runs SET status=?,ended_at=?,elapsed_ms=?,outputs=?,error=?,reason=?,usage=? WHERE job=? AND node_key=? AND attempt=?",
                    (status,time.time(),round((time.monotonic()-self.clock)*1000,2),canonical(outputs),message,reason,canonical(usage),self.job,self.key,self.attempt))
        except LeaseLost:
            if error is None:raise
        return False


def nodes(store, job: str, config: dict | None=None):
    grouped={}
    for record in store.db.execute("SELECT * FROM node_runs WHERE job=? ORDER BY started_at,attempt",(job,)):
        row=dict(record)
        for field in ("outputs","metadata"):
            row[field]=json.loads(row[field]) if row[field] else {}
        row["usage"]=json.loads(row["usage"]) if row["usage"] else None
        grouped.setdefault(row["node_key"],[]).append(row)
    # Historical ledgers supply outcomes, never invented timings; merge them with new spans.
    job_row=store.db.execute("SELECT status,reason FROM jobs WHERE id=?",(job,)).fetchone()
    run_row=store.db.execute("SELECT status FROM runs WHERE id=?",(job,)).fetchone()
    terminal=job_row["status"] if job_row else run_row["status"] if run_row else None
    recovered={}
    if job_row:recovered["prepare"]=("succeeded",None)
    for stage in store.db.execute("SELECT * FROM stages WHERE job=?",(job,)):
        status=stage["status"]
        if status=="running" and job_row and job_row["status"]!="running":status="waiting_input"
        grouped.setdefault(stage["key"],[{"job":job,"node_key":stage["key"],"attempt":1,"kind":"model","status":status,
            "started_at":None,"ended_at":None,"elapsed_ms":None,"metadata":{"source":"legacy_stage_ledger","task":stage["task"]},
            "usage":None,"reason":job_row["reason"] if status=="waiting_input" else None}])
        if stage["task"]=="synthesize" and status=="succeeded":recovered["synthesize"]=("succeeded",None)
    if store.get(job,"seed_learning","seed"):recovered["seed"]=("succeeded",None)
    for record in store.rounds(job):recovered[f"round-{record['index']}/reference"]=("succeeded",None)
    if store.records(job,"load_receipts"):recovered["skill-1/package"]=("succeeded",None)
    for generation in store.records(job,"generation_runs"):
        revision=generation["id"].split("-attempt-")[0]
        recovered[revision+"/task_input"]=("succeeded",None)
        recovered[revision+"/analyze_target"]=("succeeded",None)
        if generation.get('quality_pending'):
            recovered[generation['id']+'/generate']=('running' if job_row and job_row['status']=='running' else 'waiting_input','quality_evidence')
        else:
            checks=generation['evaluation'].get('checks',[])
            uncertain=any(c['status']=='uncertain' for c in checks) and not any(c['status']=='mismatch' for c in checks)
            recovered[generation["id"]+"/generate"]=("succeeded" if generation["evaluation"]["passed"] or uncertain else "failed",'quality_uncertain' if uncertain else None)
    for review in store.records(job,"reviews"):
        recovered[review["id"]+"/review"]=("succeeded",None)
        recovered[review["id"]+"/wait"]=("waiting_input","confirmation") if review["status"]=="pending" else ("succeeded",None)
        notice=store.get(job,"outbox",review["id"],{})
        if notice.get("status") in {"sent","failed"}:recovered[review["id"]+"/notify"]=("succeeded" if notice["status"]=="sent" else "failed",None)
    if job_row and job_row["status"]=="waiting_input":
        waiting=store.get(job,"waiting","current",{})
        if job_row["reason"] in {"target_input","design_brief","target_is_learning_sample"}:
            recovered["generation-1/task_input"]=("waiting_input",job_row["reason"])
        elif job_row["reason"]=="needs_evidence":recovered[f"round-{len(store.rounds(job))+1}/reference"]=("waiting_input","needs_evidence")
    for key,(status,reason) in recovered.items():
        grouped.setdefault(key,[{"job":job,"node_key":key,"attempt":1,"kind":"graph","status":status,"reason":reason,
            "started_at":None,"ended_at":None,"elapsed_ms":None,"metadata":{"source":"legacy_business_ledger"},"usage":None}])
    result=[]
    request=store.db.execute("SELECT request FROM jobs WHERE id=?",(job,)).fetchone()
    reuse=bool((config or {}).get("reuse_skill") or (request and json.loads(request[0]).get("skill_artifact")))
    planned=[n["id"] for n in workflow_definition(config,reuse)["nodes"]]
    for key in list(dict.fromkeys(planned+list(grouped))):
        attempts=grouped.get(key,[])
        head=attempts[-1] if attempts else {"job":job,"node_key":key,"kind":"graph","status":"pending"}
        if not attempts and terminal in {"failed","cancelled"}:
            head["status"]="skipped";head["reason"]="run_"+terminal
        reason=head.get("reason")
        actions={"confirmation":["approve","changes","reject"],"target_input":["provide_target"],"design_brief":["provide_brief"],
                 "needs_evidence":["provide_references"],"needs_revision":["provide_feedback"],"budget_exceeded":["increase_budget"],
                 'learning_review':['approve_learning','request_learning_changes','reject_learning'],
                 'production_selection':['choose_template','choose_strategy'],'label_overflow':['shorten_label'],'provider_capability':['choose_supported_strategy'],
                 'model_budget_unknown':['reconcile_model_usage'],'model_budget_exceeded':['increase_model_budget'],
                 "platform_budget":["wait_for_platform_budget","resume"],"platform_timeout":["resume","cancel"],"platform_connection":["resume","cancel"],
                 "uncertain_external":["reconcile"],"image_timeout":["reconcile","cancel"],"image_auth":["configure_credentials","reconcile"],
                 "image_failed":["inspect_error","reconcile"],"provider_disabled":["configure_provider"],"asset_policy":["confirm_asset_policy"],
                 "platform_restricted":["inspect_platform_restriction"],"platform_detail_missing":["inspect_platform_restriction"],"login":["resolve_login"]}.get(reason,[])
        if head["status"]=="failed":actions=["inspect_error"]
        result.append(NodeSnapshot.model_validate(head | {"attempts":attempts,"conditional":key not in planned,
            "version":store.version("node",job+"/"+key),"actions":actions}).model_dump())
    return result
