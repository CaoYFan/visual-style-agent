from __future__ import annotations

import threading
import uuid
from contextlib import ExitStack
from pathlib import Path

from .domain import AgentConfig, AgentError, Cancelled, LeaseLost, NeedsInput, QueuePolicy
from .engine import Agent
from .scheduler import Scheduler
from .storage import digest, file_hash, single_task_lock


class Worker:
    def __init__(self, root: Path, project: Path | None=None, policy: QueuePolicy | None=None, *, collection_links=True):
        self.root=root.resolve();self.project=project
        self.scheduler=Scheduler(self.root,policy)
        self.owner=uuid.uuid4().hex
        self.collection_links=collection_links
        self._links=None

    def close(self):
        if self._links:self._links.close()
        self.scheduler.close()

    def materialize(self, agent: Agent, run: dict):
        if not run["command"] or run["command"]["kind"] not in {'reconcile','model_budget'}:agent.store.check_cancel(run["id"])
        if agent.store.db.execute("SELECT 1 FROM jobs WHERE id=?",(run["id"],)).fetchone():return None
        snapshot=run["snapshot"]
        items=snapshot["items"]
        if snapshot.get("skill_artifact"):
            artifact=snapshot["skill_artifact"]
            source_id=snapshot.get('effect_source_run')
            seed=snapshot.get('effect_seed')
            if source_id and not seed:seed=agent.store.job(source_id)['request']['seed']
            if snapshot.get('target_sha256'):
                if file_hash(Path(snapshot['target']))!=snapshot['target_sha256']:
                    raise AgentError('Frozen effect target changed')
            agent.create(AgentConfig.model_validate({'collection_design_version':None}|run["config"]),mode=run["mode"],brief=run["brief"],
                **({'seed':seed} if seed else {}),
                target=snapshot.get("target"),job_id=run["id"],managed=True,
                skill_archive=artifact["archive"],skill_hash=artifact["sha256"],
                request_extra={"queue_run":run["id"],"learning_scope":snapshot["scope"],"batch_inputs":[],**({'effect_source_run':source_id} if source_id else {}),**({'budget_parent':snapshot['budget_parent']} if snapshot.get('budget_parent') else {}),**({'album_generation':snapshot['album_generation']} if snapshot.get('album_generation') else {})})
            return None
        for item in items:
            if item["kind"]=="image" and file_hash(Path(item["value"]))!=item["asset_sha256"]:
                raise AgentError("Frozen intake image changed")
        references=[i for i in items if i["role"]=="reference" and i["kind"]!="text"]
        command=run["command"] or {"kind":"resume","payload":{}}
        if not references and command["kind"]=="references":
            for index,candidate in enumerate(command["payload"].get("candidates") or []):
                value=candidate.get("source_url")
                if not value and run["config"]["execution"]=="mock":
                    value=f"mock://catalog/{candidate['brand']}/{candidate['category']}/{candidate['id']}"
                if value:
                    references.append({"item_id":f"supplement-{index}","kind":"url","value":value,"role":"reference",
                        "product_id":candidate["id"],"brand":None,"category":candidate["category"],"series":candidate["series"],"substyle":"unspecified"})
        if not references:
            return {"status":"waiting_input","reason":"needs_evidence"}
        targets=[i["value"] for i in items if i["role"]=="target" and i["kind"]=="image"]
        inputs=command["payload"] if command["kind"]=="input" else {}
        if len(targets)>1 and not inputs.get("target"):
            return {"status":"waiting_input","reason":"target_selection"}
        brief=inputs.get("brief") or "\n".join([run["brief"]]+[i["value"] for i in items if i["role"]=="brief"])
        mapped=[]
        for index,item in enumerate(references):
            mapped.append(item | {"id":"seed" if not index else "input-"+digest(item["item_id"])[:20]})
        agent.create(AgentConfig.model_validate({'collection_design_version':None}|run["config"]),seed=references[0]["value"],
            mode=run["mode"],target=inputs.get("target") or (targets[0] if targets else None),brief=brief,
            job_id=run["id"],managed=True,request_extra={"queue_run":run["id"],"learning_scope":snapshot["scope"],"batch_inputs":mapped,**{k:snapshot[k] for k in ("skill_lineage","learning_parent","parent_skill_sha256","reuse_observations") if k in snapshot}})
        return None

    def auto_distill(self):
        """Hand the first completed collection to distillation (one at a time); see collection_handoff."""
        from .collection_handoff import auto_tick
        store=self.scheduler.store
        try:self.last_auto=auto_tick(store,self.scheduler,self.root)
        except (AgentError,ValueError,OSError) as error:
            # Never block queued work; the reason stays visible to operators.
            self.last_auto={'action':'error','error':str(error)[:300]}
        return self.last_auto

    def once(self, *, claimed=None, collection_session=None, workspace_locked=False):
        from .model_maintenance import sweep
        sweep(self.scheduler.store)
        if claimed is None:self.auto_distill()
        run=claimed if claimed is not None else self.scheduler.claim(self.owner)
        if not run:
            from .platforms.repair import dispatch_one
            if repair:=dispatch_one(self.root,self.project or Path(__file__).resolve().parents[2]):return repair
            if not self.collection_links:return None
            if self._links is None:
                from .links import LinkWorker
                self._links=LinkWorker(self.root)
            with ExitStack() as workspace:
                try:workspace.enter_context(single_task_lock(self.root,reentrant=False))
                except AgentError as error:
                    if 'Another task is running' not in str(error):raise
                    return None
                return self._links.once(collection_worker=self)
        if run['owner']!=self.owner:raise LeaseLost('This worker did not claim the run')
        if collection_session is not None and not run['config'].get('collection_only'):
            raise AgentError('Verified browser sessions can only continue collection-only runs')
        from .notify_desktop import notify_run
        notify_run(self.scheduler.store,run)
        stop=threading.Event()
        def beat():
            scheduler=Scheduler(self.root,self.scheduler.policy)
            try:
                while not stop.wait(self.scheduler.policy.heartbeat_seconds):
                    try:scheduler.heartbeat(run["id"],self.owner,run["token"])
                    except LeaseLost:return
            finally:scheduler.close()
        heartbeat=threading.Thread(target=beat,daemon=True);heartbeat.start()
        agent=Agent(self.root,self.project)
        agent.store.guard=lambda:self.scheduler.assert_lease(run["id"],self.owner,run["token"])
        try:
            # Bridge the old standalone CLI's execution lock. Intake remains independent of this lock.
            with single_task_lock(self.root,reentrant=workspace_locked):
                historical=agent.store.get(run['id'],'collection_recovery','import')
                if run.get('stage_owner'):
                    from .pipeline_workers import execute
                    result=execute(agent,run,collection_session)
                elif run['config'].get('collection_only'):
                    from .collection_recovery import collect_only
                    result=collect_only(agent.store,run,session=collection_session)
                elif historical:
                    from .collection_recovery import collect_imported
                    result=collect_imported(agent.store,run,historical)
                else:
                    with agent.store.node(run["id"],"prepare","graph",run["snapshot"]) as preparation:
                        result=self.materialize(agent,run);preparation.result=result
                if result is None:
                    command=run["command"] or {"kind":"resume","payload":{}}
                    kind=command["kind"];payload=command["payload"]
                    if kind=="input":
                        job=agent.store.job(run["id"])
                        result=agent.run(run["id"]) if job["status"]=="created" else agent.provide_input(run["id"],**payload,resume_reason=command.get("wait_reason"))
                    elif kind=="decision":result=agent.decide(run["id"],**payload)
                    elif kind=='refine_learning':result=agent.refine_learning(run['id'],**payload)
                    elif kind=='learning_decision':result=agent.decide_learning(run['id'],**payload)
                    elif kind=='image_set_decision':result=agent.decide_image_set(run['id'],**payload)
                    elif kind=='album_copy':result=agent.run(run['id'],resume=payload,resume_reason='album_copy_review')
                    elif kind=='model_budget':result=agent.run(run['id']) if command.get('applied') else agent.model_budget_action(run['id'],**payload)
                    elif kind=="notify":
                        from .review import deliver
                        with agent.store.node(run["id"],payload["review_id"]+"/notification-retry","tool",payload):
                            deliver(agent.store,run["id"],payload["review_id"])
                        result=agent.summary(run["id"])
                    elif kind=="references":
                        result=agent.refresh_references(run["id"],**payload) if not command.get("applied") and agent.store.job(run["id"])["status"]=="waiting_input" else agent.run(run["id"])
                    elif kind in {"reconcile","poll_image"}:
                        with agent.store.node(run["id"],payload["stage"]+"/reconcile","tool",payload) as reconciliation:
                            operation=agent.store.get(run["id"],"image_operations",payload["stage"],{})
                            result=agent.run(run["id"]) if operation.get("status")=="succeeded" or operation.get("retry_authorized") else agent.reconcile_image(run["id"],**payload)
                            reconciliation.result=result
                    elif kind=="budget":
                        result=agent.run(run["id"]) if command.get("applied") else agent.increase_budget(run["id"],**payload)
                        # Future resumes use the explicitly revised limits, never reset usage.
                        with self.scheduler.store.db:
                            self.scheduler.store.db.execute("UPDATE runs SET config=? WHERE id=?",(
                                agent.store.db.execute("SELECT config FROM jobs WHERE id=?",(run["id"],)).fetchone()[0],run["id"]))
                    else:result=agent.run(run["id"])
        except LeaseLost:
            return {"id":run["id"],"status":"lease_lost"}
        except Cancelled:
            agent.store.status(run["id"],"cancelled","user_cancelled")
            result={"status":"cancelled","reason":"user_cancelled"}
        except NeedsInput as error:
            if error.reason=='needs_platform_update':
                from .platforms.repair import record_issue
                from .collection_recovery import attempt_options
                assets=attempt_options(agent.store,run['id'],agent.store.root/'jobs'/run['id']/'assets')['asset_directory']
                snapshots=sorted((Path(assets)/'.diagnostics').glob('*.json'),key=lambda path:path.stat().st_mtime_ns)
                with agent.store.transaction():
                    record_issue(agent.store,run['id'],run['config']['platform_options'],str(error),snapshots[-1] if snapshots else None)
            agent.store.status(run["id"],"waiting_input",error.reason)
            waiting={"reason":error.reason,"message":str(error)}
            if error.retry_at is not None:waiting["retry_at"]=error.retry_at
            agent.store.put(run["id"],"waiting","current",waiting)
            result={"status":"waiting_input","reason":error.reason,"waiting":waiting}
        except Exception as error:
            if isinstance(error,AgentError) and "Another task is running" in str(error):
                result={"status":"waiting_input","reason":"resource_busy"}
            else:
                agent.store.status(run["id"],"failed",str(error))
                result={"status":"failed","reason":str(error)}
        finally:
            stop.set();heartbeat.join(timeout=2);agent.close()
        finished=self.scheduler.finish(run["id"],self.owner,run["token"],result)
        notify_run(self.scheduler.store,finished,result.get('waiting'),result.get('model_budget'))
        return finished

    def drain(self, max_runs: int=100):
        results=[]
        for _ in range(max_runs):
            result=self.once()
            if result is None:break
            results.append(result)
        return results
