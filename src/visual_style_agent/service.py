from __future__ import annotations

from .platforms import registry
import base64
import json
import os
import re
import tempfile
import time
import uuid
from pathlib import Path

from .domain import AggregateBudget, AgentConfig, AgentError, PLATFORM_ACCESS_PAUSES, PLATFORM_ACCOUNT_PAUSES
from .links import Ingress, requeue_collection_links
from .intake import freeze_image
from .progress import nodes, workflow_definition
from .review import validate_decision
from .relay_images import operation_view
from .skills import load_skill
from .scheduler import Scheduler
from .storage import canonical, digest, file_hash
from .collection_recovery import collection_hold


class ServiceError(AgentError):
    def __init__(self, status: int, message: str):super().__init__(message);self.status=status


class Service:
    """The JSON/CLI application boundary; writes only enqueue durable work."""
    def __init__(self, root: Path):
        self.scheduler=Scheduler(root);self.store=self.scheduler.store;self.ingress=Ingress(self.store)

    def close(self):self.scheduler.close()

    def cursor(self):return self.store.db.execute("SELECT COALESCE(MAX(id),0) FROM change_events").fetchone()[0]

    def versioned(self, kind, value):return value | {"version":self.store.version(kind,value["id"])}

    def batch(self, ident):
        try:result=self.scheduler.batch(ident)
        except AgentError as error:raise ServiceError(404,str(error)) from error
        for item in result["items"]:
            item["version"]=self.store.version("item",item["id"])
            check=self.store.db.execute("SELECT * FROM link_checks WHERE item_id=?",(item["id"],)).fetchone()
            item["validation"]=(dict(check) | {"result":json.loads(check["result"]) if check["result"] else None}) if check else None
            if item["validation"]:
                for key in ("owner","token"):item["validation"].pop(key,None)
        result["processing_settled"]=result["processing_settled"] and not any(i["status"]=="validating" for i in result["items"])
        return self.versioned("batch",result)

    def run(self, ident):
        try:row=self.scheduler.run(ident)
        except AgentError as error:raise ServiceError(404,str(error)) from error
        result={k:v for k,v in row.items() if k not in {"config","owner","token","command"}}
        result["config"]={k:row["config"][k] for k in ("execution","model_id","reference_count","output_count","width","height","limits")}
        result["command_pending"]=bool(row["command"])
        result['collection_recovery_actions']=self.scheduler.collection_recovery_actions(row)
        result['collection_result']=self.store.get(ident,'reference_sets','complete') if self.store.get(ident,'collection_recovery','import') else None
        job=self.store.db.execute("SELECT status,reason FROM jobs WHERE id=?",(ident,)).fetchone()
        result["execution_state"]=dict(job) if job else None
        result["waiting"]=self.store.get(ident,"waiting","current") if row["status"] in {"waiting_input","waiting_confirmation"} else None
        result["reviews"]=[self.review(ident,r["id"]) for r in self.store.records(ident,"reviews")]
        result["artifacts"]=self.artifacts(ident)
        result["provider_usage"]=self.store.records(ident,"provider_usage")
        from .model_budget import ModelLedger
        result['model_budget']=ModelLedger(self.store).snapshot(ident)
        result['learning_reviews']=sorted(self.store.records(ident,'learning_reviews'),key=lambda r:r['snapshot']['artifact']['revision'])
        if self.store.records(ident,'skill_reviews'):result['skill_review_url']='/skill-review?run='+ident
        result['accepted_learning']=self.store.records(ident,'accepted_learning')
        result['codex_skill_exports']=self.store.records(ident,'codex_skill_exports')
        if row['config'].get('production_workflow_version')==2:
            result['production_start']={'mode':'A' if row['config']['learning_only'] else 'B','products':row['config']['reference_count']+1,
                'total_tokens':row['config']['total_token_limit'],'max_redo_rounds':row['config']['max_redo_rounds']}
            if row['reason']=='production_start':
                from .learning_forecast import start_estimate
                try:result['production_start']['estimate']=start_estimate(self.store,AgentConfig.model_validate(row['config']))
                except AgentError as error:result['production_start']['estimate']={'error':str(error)[:300]}
                from .codex_skill import store_skill_name
                result['store_skill_name_preview']=row['config'].get('store_skill_name')
                seed=self.store.db.execute("""SELECT c.result,i.data FROM batch_items i JOIN link_checks c ON c.item_id=i.id
                    WHERE i.run_id=? AND c.status='valid' ORDER BY i.position LIMIT 1""",(ident,)).fetchone()
                if seed and not result['store_skill_name_preview']:
                    observed=json.loads(seed['result']);item=json.loads(seed['data'])
                    display=observed.get('shop_name') or (item['brand'].get('name') if row['config']['execution']=='mock' else None)
                    if display:result['store_skill_name_preview']=store_skill_name(display,observed.get('shop_url'))
            review_id=(result['waiting'] or {}).get('review_id')
            review=self.store.get(ident,'image_set_reviews',review_id) if review_id else None
            if review:
                result['image_set_review']={'id':review['id'],'hash':review['hash'],'revision':review['snapshot']['revision'],
                    'passed':review['snapshot']['report']['complete'],'skill':review['snapshot']['store_skill']['summary'],'slots':[]}
                if review['snapshot'].get('batch'):
                    from .image_sets import batch_forecast
                    result['image_set_review']['batch']=review['snapshot']['batch']
                    result['image_set_review']['next_batch']=batch_forecast(self.store,ident,review)
                report=review['snapshot']['report']
                outputs={output['slot_id']:output for output in report['ordered_outputs']}
                for slot in report['plan']['slots']:
                    output=outputs.get(slot['id']);result['image_set_review']['slots'].append({
                        'id':slot['id'],'position':slot['position'],'title':slot['title'],'rule':slot['brief'],
                        'blocked_reason':slot['blocked_reason'],'image_sha256':output['sha256'] if output else None,
                        'checks':[check for check in report['evaluation']['checks'] if check['slot_id']==slot['id']],
                        'issues':[issue['reason'] for issue in report['overview']['issues'] if issue['slot_id']==slot['id']]})
            result['image_set_deliveries']=self.store.records(ident,'image_set_deliveries')
            accepted={asset.get('candidate_sha256'):asset for asset in self.store.records(ident,'accepted_store_skill_exports')}
            renderer=self.store.job(ident)['request'].get('store_skill_renderer_version',1) if job else None
            result['store_skill_exports']=[accepted.get(asset['sha256'],asset) for asset in self.store.records(ident,'store_skill_exports')
                                          if asset.get('renderer_version',1)==renderer]
        result['production_selection']=self.store.get(ident,'production_selection','current')
        result['style_acceptance']=self.store.records(ident,'style_acceptance')
        result["external_operations"]=[operation_view(op) for op in self.store.records(ident,"image_operations")]
        reuse=bool((row["snapshot"] or {}).get("skill_artifact"))
        result["workflow"]=workflow_definition(row["config"],reuse)
        result["nodes"]=nodes(self.store,ident,row["config"] | {"reuse_skill":reuse})
        result["progress"]={"reference_rounds":len(self.store.rounds(ident)),"reference_target":0 if reuse else row["config"]["reference_count"],"learning_source":"archive" if reuse else "job",
            "archived_reference_count":(row["snapshot"].get("skill_artifact") or {}).get("reference_count") if reuse else None,
            "nodes_by_status":{status:sum(n["status"]==status for n in result["nodes"]) for status in {n["status"] for n in result["nodes"]}}}
        return self.versioned("run",result)

    def tasks(self):
        result=[]
        for task in self.scheduler.tasks():
            task["identities"]=[dict(r) for r in self.store.db.execute("SELECT namespace,kind,value FROM brand_keys WHERE brand_id=?",(task["brand_id"],))]
            states=[r["status"] for r in task["runs"]]
            task["status"]=next((s for s in ("running","cancelling","queued","waiting_input","waiting_confirmation","failed") if s in states),states[-1] if states else "created")
            task["runs"]=[self.versioned("run",r) for r in task["runs"]]
            result.append(self.versioned("task",task))
        return result

    def pending(self):
        result=[]
        for row in self.store.db.execute("SELECT id,status,reason FROM runs WHERE status IN ('waiting_input','waiting_confirmation','failed','queued') ORDER BY created_at"):
            item=dict(row);run=self.scheduler.run(row["id"])
            actions=[]
            recovery=self.scheduler.collection_recovery_actions(run)
            if recovery is not None:actions=recovery+['cancel']
            elif row["status"]=="waiting_confirmation":actions=["approve","changes","reject"]
            elif row["status"]=="failed":actions=["inspect_error","new_run"]
            elif row["status"]=="queued":
                resources=self.scheduler.resources(run)
                held=[key for key in resources if collection_hold(self.store,key) not in {None,row['id']}]
                paused=[r for r in resources if self.store.db.execute("SELECT 1 FROM resource_pauses WHERE resource=?",(r,)).fetchone()]
                if held:
                    item['resources']=sorted(set(held+paused))
                    result.append({'kind':'run','run_id':row['id'],'task_id':run['task_id'],'status':row['status'],
                        'reason':'collection_recovery_pending','actions':[],'resources':item['resources'],'version':self.store.version('run',row['id'])})
                    continue
                if not paused:continue
                item["resources"]=paused
                restricted=any(self.store.db.execute("SELECT reason FROM resource_pauses WHERE resource=?",(r,)).fetchone()[0] in PLATFORM_ACCESS_PAUSES for r in paused)
                actions=[] if restricted else ["unblock_resource"]
            else:
                reason=row["reason"]
                actions={"target_input":["provide_target"],"target_selection":["provide_target"],"design_brief":["provide_brief"],
                    "target_is_learning_sample":["replace_target"],"needs_evidence":["provide_references"],"needs_revision":["provide_feedback"],
                    "budget_exceeded":["increase_budget","resume"],"uncertain_external":["reconcile"],
                    "image_auth":["configure_credentials","reconcile"],"image_timeout":["reconcile","cancel"],"image_failed":["inspect_error","reconcile","cancel"],
                    "provider_disabled":["configure_provider"],"asset_policy":["confirm_asset_policy"],"platform_configuration":["configure_platform","new_run"],
                    "learning_review":["inspect_learning_package","approve_learning","request_learning_changes","reject_learning","cancel"],
                    'model_budget_unknown':['reconcile_model_usage','cancel'],'model_budget_exceeded':['increase_model_budget','cancel'],
                    'quality_evidence':['inspect_quality_evidence','resume','cancel'],
                    'production_selection':['choose_template','choose_strategy','cancel'],
                    'target_mask':['upload_mask','cancel'],'clean_background':['upload_background','cancel'],
                    'label_font':['configure_font','cancel'],'label_design':['inspect_label_design','new_run','cancel'],
                    'label_overflow':['shorten_label','cancel'],'provider_capability':['choose_supported_strategy','cancel'],
                    "platform_restricted":["inspect_platform_restriction","cancel"],
                    "platform_detail_missing":["inspect_platform_restriction","cancel"],
                    "platform_budget":["wait_for_platform_budget","resume","cancel"],"login":["resolve_login","unblock_resource","resume"]}.get(reason,["resume","cancel"])
            result.append({"kind":"run","run_id":row["id"],"task_id":run["task_id"],"status":row["status"],"reason":row["reason"],
                           "actions":actions,"version":self.store.version("run",row["id"]),**({"resources":item["resources"]} if "resources" in item else {})})
        for row in self.store.db.execute("SELECT id,batch_id,status,reason FROM batch_items WHERE status IN ('received','validating','needs_identity','invalid') ORDER BY batch_id,position"):
            check=self.store.db.execute("SELECT status FROM link_checks WHERE item_id=?",(row["id"],)).fetchone()
            actions=["provide_reference"] if row["status"]=="received" else [] if row["status"]=="validating" else ["identify"] if not check or check[0]=="valid" else ["retry_validation","replace_link"]
            if row["reason"] in PLATFORM_ACCESS_PAUSES:actions=[]
            result.append({"kind":"item","item_id":row["id"],"batch_id":row["batch_id"],"status":row["status"],"reason":row["reason"],
                           "actions":actions,"version":self.store.version("item",row["id"])})
        for row in self.store.db.execute("SELECT job,key,data FROM records WHERE kind='outbox' AND json_extract(data,'$.status')='failed'"):
            result.append({"kind":"notification","run_id":row["job"],"notification_id":row["key"],"actions":["retry_notification"],
                           "version":self.store.version("run",row["job"])})
        return result

    def snapshot(self):
        # The cursor is read first in a single SQLite snapshot, so reconnect cannot miss a concurrent change.
        self.store.db.execute("BEGIN")
        try:
            cursor=self.cursor()
            result={"cursor":cursor,"tasks":self.tasks(),"runs":[self.run(r[0]) for r in self.store.db.execute("SELECT id FROM runs ORDER BY created_at")],
                    "batches":[self.batch(r[0]) for r in self.store.db.execute("SELECT id FROM batches ORDER BY created_at")],"pending":self.pending(),"standalone_jobs":self.standalone_jobs()}
            self.store.db.commit();return result
        except BaseException:self.store.db.rollback();raise

    def standalone_jobs(self):
        result=[]
        for row in self.store.db.execute("SELECT j.* FROM jobs j LEFT JOIN runs r ON r.id=j.id WHERE r.id IS NULL ORDER BY j.id"):
            config=json.loads(row["config"])
            products=self.store.records(row['id'],'products')
            result.append({"id":row["id"],"status":row["status"],"reason":row["reason"],"is_mock":config.get("execution")=="mock",
                'name':(products[0]['brand']+' 参考任务') if products else '独立执行',
                "nodes":nodes(self.store,row["id"],config),"provider_usage":self.store.records(row["id"],"provider_usage"),
                "actions":["use_standalone_cli"],"version":self.store.version("job",row["id"])})
        return result

    def standalone_detail(self,ident):
        if not self.store.db.execute('SELECT 1 FROM jobs WHERE id=?',(ident,)).fetchone() or self.store.db.execute('SELECT 1 FROM runs WHERE id=?',(ident,)).fetchone():
            raise ServiceError(404,'Unknown standalone job')
        from .engine import Agent
        agent=Agent(self.store.root)
        try:summary=agent.summary(ident)
        finally:agent.close()
        row=self.store.job(ident)
        return summary | {'id':ident,'read_only':True,'nodes':nodes(self.store,ident,row['config']),
            'artifacts':self.artifacts(ident),'reviews':[summary['review']] if summary.get('review') else [],
            'version':self.store.version('job',ident)}

    def learning_inputs(self,ident):
        if not self.store.db.execute('SELECT 1 FROM jobs WHERE id=?',(ident,)).fetchone():raise ServiceError(404,'Unknown job')
        items=[]
        for receipt in self.store.records(ident,'visual_inputs'):
            rows=[{k:r[k] for k in ('asset_id','role','source_order','source_sha256','preview_sha256','crop')} |
                  {'preview_url':f"/v1/runs/{ident}/artifacts/{r['preview_sha256']}"} |
                  ({'source_size':r['source_size'],'full_preview_sha256':r['full_preview_sha256'],
                    'full_preview_url':f"/v1/runs/{ident}/artifacts/{r['full_preview_sha256']}"} if 'full_preview' in r else {}) for r in receipt['images']]
            items.append({'product_id':receipt['product_id'],'coverage':receipt.get('coverage'),
                          'selection_policy':receipt.get('selection_policy','legacy_frozen'),
                          'selection_version':receipt.get('selection_version',1),'images':rows,
                          **({'selection_review':receipt['selection_review']} if receipt.get('selection_review') else {})})
        return {'items':items,'selected_images':sum(len(r['images']) for r in items),
                'whole_album_analyzed':False}

    def presentation(self,ident):
        if not self.store.db.execute('SELECT 1 FROM jobs WHERE id=?',(ident,)).fetchone():raise ServiceError(404,'Unknown job')
        reviews=self.store.records(ident,'learning_reviews')
        artifacts=self.store.records(ident,'skill_artifacts')
        artifact=max(reviews,key=lambda r:r['snapshot']['artifact']['revision'])['snapshot']['artifact'] if reviews else max(artifacts,key=lambda r:r['revision']) if artifacts else None
        loaded=load_skill(artifact) if artifact else {}
        layout=loaded.get('presentation')
        overlays={r['asset_id']:f"/v1/runs/{ident}/artifacts/{r['sha256']}" for r in loaded.get('presentation_previews',[])}
        frames={r['asset_id']:r['full_preview_sha256'] for p in loaded.get('learning_evidence',{}).get('visual_inputs',{}).values() for r in p['images'] if 'full_preview' in r}
        return {'available':bool(layout),'skill_hash':artifact['sha256'] if artifact else None,
                'is_mock':loaded.get('is_mock'),'whole_album_analyzed':False,'effectiveness_validated':False,
                'version':layout['version'] if layout else None,'groups':layout.get('groups',[]) if layout else [],
                'templates':[t|{'overlay_url':overlays.get(t['asset_id']),'full_preview_url':f"/v1/runs/{ident}/artifacts/{frames[t['asset_id']]}" if t['asset_id'] in frames else None} for t in layout['templates']] if layout else []}

    def events(self, after: int=0, limit: int=100, run_id: str | None=None):
        if after<0 or limit<1 or limit>1000 or after>self.cursor():raise ServiceError(400,"Invalid event cursor or limit")
        rows=list(self.store.db.execute("SELECT * FROM change_events WHERE id>? ORDER BY id LIMIT ?",(after,limit)))
        events=[]
        for row in rows:
            if run_id and row["run_id"]!=run_id:continue
            event=dict(row);event["data"]=json.loads(event["data"]);events.append(event)
        cursor=rows[-1]["id"] if rows else after
        return {"events":events,"next_cursor":cursor,"has_more":self.cursor()>cursor}

    def review(self, job, ident):
        row=self.store.get(job,"reviews",ident)
        if not row:raise ServiceError(404,"Unknown review")
        return {"id":row["id"],"hash":row["hash"],"status":row["status"],"run_id":job,
                "run_version":self.store.version("run",job),"bundle":row["bundle"],"notification":self.store.get(job,"outbox",ident)}

    def artifacts(self, job, *, review_preview=False):
        result={}
        for operation in self.store.records(job,'image_operations'):
            if operation['status']=='succeeded':
                for output in operation['result']['outputs']:result[output['sha256']]=output | {'kind':'image'}
        for run in self.store.records(job,"generation_runs"):
            for output in run["outputs"]:result[output["sha256"]]=output | {"kind":"image"}
        selection=self.store.get(job,'production_selection','current')
        if selection:result.setdefault(selection['reference']['sha256'],selection['reference']|{'kind':'selected_reference'})
        reviews=self.store.records(job,'skill_reviews')
        approved={r['result']['package']['sha256'] for r in reviews if (r.get('decision') or {}).get('action')=='approve'}
        approved.update(r['sha256'] for r in self.store.records(job,'accepted_store_skill_exports'))
        approved_runtime={r['sha256'] for r in self.store.records(job,'accepted_learning')}
        for artifact in self.store.records(job,"skill_artifacts"):
            if reviews and artifact['sha256'] not in approved_runtime and not review_preview:continue
            result[artifact["sha256"]]={"path":artifact["archive"],"sha256":artifact["sha256"],"kind":"skill"}
        for artifact in self.store.records(job,'codex_skill_exports'):
            if reviews and artifact['sha256'] not in approved and not review_preview:continue
            result[artifact['sha256']]={'path':artifact['archive'],'sha256':artifact['sha256'],'kind':'codex_skill'}
        for artifact in self.store.records(job,'store_skill_exports')+self.store.records(job,'accepted_store_skill_exports'):
            if reviews and artifact['sha256'] not in approved and not review_preview:continue
            result[artifact['sha256']]={'path':artifact['archive'],'sha256':artifact['sha256'],'kind':'store_skill'}
        for delivery in self.store.records(job,'deliveries'):
            result[delivery['sha256']]={'path':delivery['archive'],'sha256':delivery['sha256'],'kind':'delivery'}
        for delivery in self.store.records(job,'image_set_deliveries'):
            result[delivery['sha256']]={'path':delivery['path'],'sha256':delivery['sha256'],'kind':'image_set_delivery'}
        request=self.store.db.execute("SELECT request FROM jobs WHERE id=?",(job,)).fetchone()
        if request:
            request=json.loads(request[0])
            if request.get("target"):result.setdefault(request["target_hash"],{"path":request["target"],"sha256":request["target_hash"],"kind":"target"})
        for product in self.store.records(job,"products"):
            asset=result.setdefault(product["sha256"],{"path":product["asset"],"sha256":product["sha256"],"kind":"reference"})
            asset.setdefault("product_ids",[]).append(product["id"])
        for receipt in self.store.records(job,'visual_inputs'):
            for row in receipt['images']:
                path=self.store.root/'jobs'/job/'learning-inputs'/receipt['product_id']/row['preview']
                result.setdefault(row['preview_sha256'],{'path':str(path),'sha256':row['preview_sha256'],'kind':'learning_preview','product_ids':[receipt['product_id']]})
                if 'full_preview' in row:
                    path=self.store.root/'jobs'/job/'learning-inputs'/receipt['product_id']/row['full_preview']
                    result.setdefault(row['full_preview_sha256'],{'path':str(path),'sha256':row['full_preview_sha256'],'kind':'learning_full','product_ids':[receipt['product_id']]})
        for row in self.store.records(job,'presentation_previews'):
            result.setdefault(row['sha256'],row|{'kind':'presentation_overlay'})
        for row in self.store.records(job,'production_previews'):
            result.setdefault(row['sha256'],row|{'kind':'production_overlay'})
        for row in self.store.records(job,'image_set_sources'):
            result.setdefault(row['sha256'],{'path':row['path'],'sha256':row['sha256'],'kind':'source_album'})
        return [{"id":key,"kind":value["kind"],"sha256":key,"product_ids":value.get("product_ids",[]),"url":f"/v1/runs/{job}/artifacts/{key}"} for key,value in result.items()]

    def artifact(self, job, ident, *, review_preview=False):
        if not any(a["id"]==ident for a in self.artifacts(job,review_preview=review_preview)):raise ServiceError(404,"Unknown artifact")
        candidates=[]
        for operation in self.store.records(job,'image_operations'):
            if operation['status']=='succeeded':candidates.extend(o['path'] for o in operation['result']['outputs'] if o['sha256']==ident)
        for receipt in self.store.records(job,'visual_inputs'):
            for row in receipt['images']:
                if row['preview_sha256']==ident:candidates.append(str(self.store.root/'jobs'/job/'learning-inputs'/receipt['product_id']/row['preview']))
                if row.get('full_preview_sha256')==ident:candidates.append(str(self.store.root/'jobs'/job/'learning-inputs'/receipt['product_id']/row['full_preview']))
        candidates.extend(r['path'] for r in self.store.records(job,'presentation_previews') if r['sha256']==ident)
        candidates.extend(r['path'] for r in self.store.records(job,'production_previews') if r['sha256']==ident)
        candidates.extend(r['path'] for r in self.store.records(job,'image_set_sources') if r['sha256']==ident)
        selection=self.store.get(job,'production_selection','current')
        if selection and selection['reference']['sha256']==ident:candidates.insert(0,selection['reference']['path'])
        for run in self.store.records(job,"generation_runs"):candidates.extend(o["path"] for o in run["outputs"] if o["sha256"]==ident)
        candidates.extend(a["archive"] for a in self.store.records(job,"skill_artifacts") if a["sha256"]==ident)
        candidates.extend(a['archive'] for a in self.store.records(job,'codex_skill_exports') if a['sha256']==ident)
        candidates.extend(a['archive'] for a in self.store.records(job,'store_skill_exports') if a['sha256']==ident)
        candidates.extend(a['archive'] for a in self.store.records(job,'accepted_store_skill_exports') if a['sha256']==ident)
        candidates.extend(a['archive'] for a in self.store.records(job,'deliveries') if a['sha256']==ident)
        candidates.extend(a['path'] for a in self.store.records(job,'image_set_deliveries') if a['sha256']==ident)
        candidates.extend(p["asset"] for p in self.store.records(job,"products") if p["sha256"]==ident)
        request=self.store.job(job)["request"]
        if request.get("target_hash")==ident:candidates.append(request["target"])
        path=Path(candidates[0]).resolve()
        if not any(path.is_relative_to(base) for base in (self.store.root/"jobs"/job,self.store.root/"intake"/"assets")) or file_hash(path)!=ident:
            raise ServiceError(409,"Artifact changed after it was registered")
        return path

    def asset_path(self, ident):
        if not re.fullmatch(r"[0-9a-f]{64}",ident):raise ServiceError(400,"Invalid asset ID")
        path=self.store.root/"intake"/"assets"/(ident+".png")
        if not path.resolve().is_relative_to(self.store.root/"intake"/"assets"):raise ServiceError(400,"Asset escaped its directory")
        if not path.is_file():raise ServiceError(404,"Unknown asset")
        if file_hash(path)!=ident:raise ServiceError(409,"Frozen asset changed")
        return path

    def upload_asset(self, body):
        try:data=base64.b64decode(body['data'],validate=True)
        except (ValueError,KeyError,TypeError):raise ServiceError(400,'Expected base64 image data') from None
        if len(data)>5_000_000:raise ServiceError(413,'Image is too large')
        with tempfile.NamedTemporaryFile() as temp:
            temp.write(data);temp.flush()
            return Path(freeze_image(self.store.root,temp.name))

    def collection_item(self, ident):
        row = self.store.db.execute('''SELECT i.id, i.data, i.status, i.reason, b.request, i.run_id, i.evidence, i.batch_id FROM batch_items i
            JOIN batches b ON b.id=i.batch_id WHERE i.id=?''', (ident,)).fetchone()
        config = json.loads(row['request'])['config'] if row else {}
        if not config.get('collection_only') or row['status'] not in {'needs_identity','invalid','grouped'}:
            raise ServiceError(404, '找不到待校验的采集任务。')
        run = self.scheduler.run(row['run_id']) if row['status']=='grouped' else None
        if run and run['status'] not in {'waiting_input','failed'}:
            raise ServiceError(409, '该采集任务当前无需恢复。')
        return row, run, config['platform_options']

    def retry_collection_item(self, row, run, options):
        resource='account:'+options['account_id']
        if not self.scheduler.collection_session_recovered(resource,options):
            raise ServiceError(409, '请先在专用浏览器完成天猫登录或商品验证。')
        if run:
            action = 'restart' if run['reason']=='collection_checkpoint' else 'retry'
            self.scheduler.recover_collection(run['id'], action)
            requeue_collection_links(self.store,options['account_id'])
            return {'status':'queued'}
        if row['reason'] in PLATFORM_ACCOUNT_PAUSES:
            self.scheduler.unblock(resource)
            if row['id'] in requeue_collection_links(self.store,options['account_id']):return {'status':'validating'}
        self.ingress.retry(row['id'])
        return {'status':'validating'}

    def delete_workbench_item(self, path, body):
        from .workbench_collection import remove, row_for
        parts=path.strip('/').split('/')
        if len(parts)==6 and parts[:3]==['v1','workbench','items'] and parts[4]=='page-imports' and not body:
            from .page_imports import remove as remove_product
            with self.store.transaction():return remove_product(self.store,parts[3],parts[5])
        if len(parts)!=4 or parts[:3]!=['v1','workbench','items']:
            raise ServiceError(404,'Unknown endpoint')
        if body!={}:raise ServiceError(400,'Unknown request fields')
        with self.store.transaction():
            row=row_for(self.store,parts[3])
            if not row:raise ServiceError(404,'找不到该采集任务。')
            return remove(self,row)

    def _dispatch(self, path: str, body: dict, key: str):
        parts=path.strip("/").split("/")
        if parts[:3]==['v1','workbench','items'] and parts[4:5]==['page-imports']:
            from .page_imports import upload
            return upload(self,parts[3],parts[5:],body)
        if len(parts)==5 and parts[:3]==['v1','workbench','pipeline']:
            from .pipeline_workbench import action
            return action(self,parts[3],parts[4],body)
        if len(parts)==5 and parts[:3]==['v1','workbench','platform-repairs']:
            from .platforms.repair import decide,directory_for
            if parts[4] in {'approve','reject'}:
                return 200,decide(self.store.root,parts[3],body.get('sha256'),parts[4]=='approve')
            if parts[4]=='recollect':
                issue=json.loads((directory_for(self.store.root,parts[3])/'ticket.json').read_bytes())
                if issue['status']!='published' or issue['candidate_sha256']!=body.get('sha256'):
                    raise ServiceError(409,'请选择已批准的平台包')
                package=registry.installed()[issue['platform']]
                if package.sha256!=issue['candidate_sha256']:raise ServiceError(409,'当前平台包已变化')
                from .workbench_collection import ROWS,options_for
                row=self.store.db.execute(ROWS+' AND (i.id=? OR i.run_id=?)',(issue['owner'],issue['owner'])).fetchone()
                if not row or (row['run_reason'] or row['reason'])!='needs_platform_update':
                    raise ServiceError(409,'仅能重新采集等待更新平台包的任务')
                options=options_for(row)
                request={'url':json.loads(row['data'])['value']}
                if options.get('visual_pipeline') or options.get('deferred_visual_pipeline'):request['pipeline_version']=4
                if options.get('supplements'):
                    request['supplements']=[s['canonical_url'] for s in options['supplements'] if 'canonical_url' in s]
                status,payload=self._dispatch('/v1/workbench/collections',request,key)
                return status,payload|{'previous_item':row['id']}
        if len(parts)==4 and parts[:3]==['v1','workbench','platform-accounts']:
            from .platforms.accounts import register,login
            try:
                if parts[3]=='add':return 201,register(self.store.root,body.get('platform'),body.get('label'))
                if parts[3] in {'login','confirm'}:
                    return 202,login(self.store.root,body.get('platform'),body.get('profile_id'),parts[3]=='confirm')
            except AgentError as exc:raise ServiceError(400,str(exc)) from exc
        if path == '/v1/workbench/collections':
            from .domain import BrowserPacing
            from .production import REFERENCE_COUNT, REFERENCE_OPTIONS
            from .workbench_collection import existing_item, queue_position, options_for as options_for_existing
            url = body.get('url')
            try:
                link = registry.resolve(url.strip()) if not body.get('manual') and isinstance(url, str) and len(url) <= 8192 else None
            except (AgentError, ValueError):
                link = None
            if body.get('manual') or not link:
                from .page_imports import create_manual
                if url is not None and (not isinstance(url,str) or len(url)>8192):raise ServiceError(400,'网址无效')
                return create_manual(self,key,body.get('shop_name'),url if not body.get('manual') else None)
            package=registry.installed()[link['platform']]
            if package.config.id!=registry.LEGACY:
                from .platforms.admission import missing_evidence
                missing=missing_evidence(package)
                if missing:raise ServiceError(503, package.config.display_name+'尚未开放。缺少'+'、'.join(missing))
            if os.environ.get(package.config.live_env)!='1':
                raise ServiceError(503,'本机服务尚未启用真实'+package.config.display_name+'采集。')
            from .pipeline_workers import configuration_file
            ready = configuration_file(self.store.root).is_file()
            pipeline = body.get('pipeline_version',4 if ready else None)
            if pipeline not in (None,4):raise ServiceError(400,'未知流水线版本')
            existing=existing_item(self.store,link['canonical_url'],1 if pipeline else None)
            if existing and body.get('profile_id') and Path(options_for_existing(existing).get('profile_directory','')).name!=body['profile_id']:
                existing=None
            if existing and (existing['run_reason'] or existing['reason'])=='needs_platform_update' and options_for_existing(existing).get('platform_package_sha256')!=package.sha256:
                existing=None
            if existing and body.get('supplements') and options_for_existing(existing).get('supplement_request_hash')!=digest(body['supplements']):
                existing=None
            if existing:
                return 202,self.batch(existing['batch_id']) | {
                    'platform':package.config.id,'queue_position':queue_position(self.store,existing['id']),'duplicate':True}
            from .platforms.alibaba_identity import session_root, workbench_profile
            profile = workbench_profile()
            options = REFERENCE_OPTIONS | {'account_id':None, 'profile_directory':str(profile), 'workbench_live':True,
                'session_directory':str(session_root(self.store.root)), 'source_mode':'browser',
                'discovery_scope':'same_store', 'collection_dataset_version':1, 'pacing':BrowserPacing().model_dump()}
            if body.get('supplements'):
                from .platforms.supplements import prepare
                options.update(supplements=prepare(body['supplements'],self.store.root),supplement_request_hash=digest(body['supplements']))
            if package.config.id!=registry.LEGACY:
                from .platforms.accounts import choose
                options.update(choose(self.store.root,package.config.id,body.get('profile_id')))
            if pipeline:
                # The workbench can collect before a model profile is configured.
                # Its frozen album will enter the same distill worker when authorized.
                options['visual_pipeline' if ready else 'deferred_visual_pipeline']=1
                options['max_images']=120
            config = {'execution':'custom', 'collection_only':True, 'collect_full_reference_set':True,
                'platform_adapter':package.spec, 'image_adapter':'disabled',
                'reference_count':REFERENCE_COUNT, 'platform_options':options, 'limits':{'image_calls':0}}
            ident = self.ingress.submit({'items':[link['canonical_url']], 'config':config}, 'collection-'+digest(key)[:24])
            payload=self.batch(ident)
            from .workbench_collection import operation
            operation(self.store,payload['items'][0]['id'],'user','enqueue')
            return 202,payload | {'platform':package.config.id,'queue_position':queue_position(self.store,payload['items'][0]['id'])}
        if len(parts)==5 and parts[:3]==['v1','workbench','items'] and parts[4]=='distill':
            # Bearer-only (see api._auth): creating a paid run is never a workbench-cookie action.
            from .collection_handoff import start_distillation
            from .production import production_config
            from .workbench_collection import row_for
            row=row_for(self.store,parts[3])
            if not row or row['status']=='removed':raise ServiceError(404,'找不到该采集任务。')
            if 'config' not in body:raise ServiceError(400,'请提供蒸馏使用的模型与预算配置。')
            if any(body.get(k) for k in ('target_asset','brief','product_info')):
                raise ServiceError(409,'请在 Skill 通过验收后提交出图资料。')
            try:value=start_distillation(self.store,self.scheduler,row,production_config(body['config']))
            except AgentError as error:raise ServiceError(409,str(error)) from None
            return 202,value|{'batch':self.batch(value['batch_id'])}
        if len(parts)==5 and parts[:3]==['v1','workbench','items'] and parts[4]=='model-switch':
            from .collection_handoff import current_distillation, handoff_state
            from .model_recovery import confirm_model_switch
            from .workbench_collection import row_for
            row=row_for(self.store,parts[3])
            if not row or row['status']=='removed':raise ServiceError(404,'找不到该采集任务。')
            handoff=handoff_state(self.store,row['id'])
            run=handoff and current_distillation(self.store,handoff)
            hash_value=body.get('hash')
            if not isinstance(hash_value,str):raise ServiceError(400,'请提供模型变更的确认编号。')
            if not run or not run.get('id'):raise ServiceError(409,'当前没有可确认的蒸馏任务。')
            try:
                confirmed=self.store.get(run['id'],'model_switch_confirmations',hash_value)
                if not confirmed:
                    confirm_model_switch(self.store,run['id'],hash_value)
                    self.scheduler.enqueue(run['id'],'resume')
            except AgentError as error:raise ServiceError(409,str(error)) from None
            return 202,{'run_id':run['id'],'hash':hash_value}
        if len(parts)==5 and parts[:3]==['v1','workbench','items'] and parts[4]=='skill-wait':
            from .visual_wait import resolve
            return 202,resolve(self.store,parts[3],body.get('hash'),body.get('choice'),via='页面')
        if len(parts)==5 and parts[:3]==['v1','workbench','items'] and parts[4]=='skill-review':
            from .skill_release import decide
            ident=parts[3]
            review_id=body.get('review_id')
            if not self.store.get(ident,'skill_reviews',review_id or ''):
                from .workbench_collection import row_for
                from .collection_handoff import current_distillation, handoff_state
                item=row_for(self.store,ident)
                handoff=item and handoff_state(self.store,ident)
                if not handoff:raise ServiceError(409,'Skill 审核已更新，请刷新后重试。')
                ident=current_distillation(self.store,handoff).get('id')
                ident=self.store.get(ident,'visual_pipeline','result',{}).get('review_job',ident)
            row=self.store.get(ident,'skill_reviews',review_id or '',{})
            if row.get('snapshot',{}).get('pilot'):raise ServiceError(400,'请从唯品会准入审核页导出并导入决定')
            return 200,decide(self.store,ident,{k:v for k,v in body.items() if k!='expected_version'})
        if len(parts)==6 and parts[:3]==['v1','workbench','skills'] and parts[5]=='generation':
            from .workbench_skill_generation import start_generation
            try:
                return 202,start_generation(self,parts[3],parts[4],body)
            except ServiceError:raise
            except AgentError as error:raise ServiceError(409,str(error)) from None
        if len(parts)==5 and parts[:3]==['v1','workbench','runs']:
            from . import collection_handoff as handoff
            from .workbench_data import WorkbenchView
            from .workbench_effects import LIBRARY_GENERATION
            ident, action = parts[3:]
            effect = self.store.get(ident, LIBRARY_GENERATION, 'current')
            if not effect:raise ServiceError(404,'找不到该 Skill 出图任务。')
            try:
                if action=='effect-cancel':
                    return 202,handoff.cancel_effect(self.store,self.scheduler,effect,body.get('run_id'),body.get('run_version'))
                if action=='album-copy':
                    self.scheduler.enqueue(ident,'album_copy',body)
                    return 202,{'run_id':ident}
                if action=='tokens':
                    from .model_budget import grant_tokens
                    run=self.scheduler.run(ident)
                    if run['status']!='waiting_input' or run['reason']!='model_budget_exceeded' or not WorkbenchView(self).token_gate(ident):
                        raise AgentError('该任务当前没有因 token 上限暂停。')
                    receipt,limits=grant_tokens(self.store,ident,body.get('add_tokens'))
                    self.scheduler.enqueue(ident,'model_budget',{'scope':'run','limits':limits})
                    return 202,{'run_id':ident,'grant':receipt}
                if action=='final-review':
                    if not isinstance(body.get('review_hash'),str):raise AgentError('请重新读取当前效果图审核。')
                    return 202,handoff.review_effect(self.store,self.scheduler,ident,body.get('action'),reason=body.get('reason'),
                                                     feedback=body.get('feedback',''),review_hash=body['review_hash'],slots=body.get('slots'),partial=body.get('partial'))
            except AgentError as error:raise ServiceError(409,str(error)) from None
        if len(parts)==5 and parts[:3]==['v1','workbench','items'] and parts[4] in {'tokens','effects','effect-cancel','effect-assets','final-review','start-distill','redistill'}:
            # Workbench-cookie actions on an item's own distillation chain; each is an explicit user click.
            from . import collection_handoff as handoff
            from .workbench_collection import row_for
            row=row_for(self.store,parts[3])
            if not row or row['status']=='removed':raise ServiceError(404,'找不到该采集任务。')
            try:
                if parts[4] in {'start-distill','redistill'}:
                    start = handoff.restart_distillation if parts[4]=='redistill' else handoff.start_distillation
                    return 202,start(self.store,self.scheduler,row)
                if parts[4]=='tokens':
                    from .model_budget import grant_tokens
                    from .workbench_data import WorkbenchView
                    gate=WorkbenchView(self).handoff(row['run_id'],{'collection_only':True})['token_gate'] if row['run_id'] else None
                    if not gate:raise AgentError('该任务当前没有因 token 上限暂停。')
                    receipt,limits=grant_tokens(self.store,gate['run_id'],body.get('add_tokens'))
                    self.scheduler.enqueue(gate['run_id'],'model_budget',{'scope':'run','limits':limits})
                    return 202,{'run_id':gate['run_id'],'grant':receipt}
                if parts[4]=='effect-assets':
                    from .workbench_collection import record
                    from .workbench_effects import target_url
                    asset=self.upload_asset(body)
                    record(self.store,row['id'],'effect_assets',asset.stem,{'sha256':asset.stem})
                    return 201,{'id':asset.stem,'target_asset':asset.stem,'url':target_url(row['id'],asset.stem),
                                'kind':'uploaded','title':'已上传商品图'}
                if parts[4]=='effect-cancel':
                    from .workbench_collection import CONTROL
                    effect=self.store.get(row['id'],CONTROL,handoff.EFFECT,{})
                    return 202,handoff.cancel_effect(self.store,self.scheduler,effect,body.get('run_id'),body.get('run_version'))
                if parts[4]=='effects':
                    from .workbench_effects import target_path
                    from .workbench_history import WorkbenchHistory
                    linked=handoff.handoff_state(self.store,row['id'])
                    run=handoff.distill_run(self.store,linked) if linked else None
                    approved=handoff.approved_skill(self.store,run['id']) if run else None
                    if not approved or run['status']!='completed':
                        raise AgentError('Skill 尚未通过审核，暂不能生成效果图。')
                    if 'skill_sha256' in body and body['skill_sha256']!=approved['sha256']:
                        raise AgentError('Skill 已更新，请重新确认。')
                    history=body.get('history_image');asset=body.get('target_asset')
                    if (history is None)==(asset is None) or not isinstance(history if history is not None else asset,str):
                        raise AgentError('请选择一张商品图。')
                    handoff.product_brief(body.get('product_info'))
                    try:
                        path=(target_path(self,row['id'],asset) if asset is not None
                            else Path(freeze_image(self.store.root,str(WorkbenchHistory(self.store.root).file(history)))))
                    except ServiceError as error:raise AgentError(str(error)) from None
                    return 202,handoff.start_effect(self.store,self.scheduler,row,path,body.get('product_info'),self.store.root)
                return 202,handoff.final_review(self.store,self.scheduler,row,body.get('action'),reason=body.get('reason'),
                                                feedback=body.get('feedback',''),review_hash=body.get('review_hash'),slots=body.get('slots'))
            except AgentError as error:raise ServiceError(409,str(error)) from None
        if len(parts)==5 and parts[:3]==['v1','workbench','items'] and parts[4] in {'verify','recheck','retry','probe'}:
            from .workbench_collection import CONTROL, item_state, reset_check, row_for
            row=row_for(self.store,parts[3])
            if row and row['status']=='removed':raise ServiceError(404,'找不到该采集任务。')
            if row and item_state(self.store,row)['stage'] in {'queued','checking','awaiting_login','rechecking','collecting'}:
                return 202,item_state(self.store,row)
            if row and parts[4] in {'verify','recheck','probe'}:
                mode=parts[4]
                cooldown=self.store.get(row['id'],CONTROL,'last_recheck',{})
                current=item_state(self.store,row)
                from .page_imports import busy
                if busy(self.store,row['id']):raise ServiceError(409,'请等待网页上传和解析完成')
                if mode=='probe' and time.time()<current.get('probe_after',0):raise ServiceError(409,'尚未到专用浏览器复查时间')
                if current['stage'] in {'checking','awaiting_login','rechecking'}:return 202,current
                allowed=current['can_recheck'] if mode in {'recheck','probe'} else current['can_login']
                if not allowed:raise ServiceError(409,'该采集任务当前无需检测。')
                if mode=='probe':
                    from .workbench_collection import record
                    record(self.store,row['id'],CONTROL,'last_recheck',{'requested_at':time.time()})
                reset_check(self.store,row,mode)
                return 202,item_state(self.store,row_for(self.store,row['id']))
            if row and parts[4]=='retry' and row['run_id']:
                run=self.scheduler.run(row['run_id'])
                if run['config']['platform_options'].get('workbench_live'):
                    if item_state(self.store,row)['stage']!='failed' or not any(
                        action in {'restart_collection','retry_collection'} for action in (self.scheduler.collection_recovery_actions(run) or [])):
                        raise ServiceError(409,'该采集任务当前无法继续采集。')
                    reset_check(self.store,row,'retry')
                    return 202,{'status':'queued'}
            if row and parts[4]=='retry' and not row['run_id']:
                if item_state(self.store,row)['stage']!='failed':
                    raise ServiceError(409,'该采集任务当前无需重试。')
                reset_check(self.store,row,'retry')
                return 202,{'status':'queued'}
        if len(parts) == 5 and parts[:3] == ['v1','workbench','items'] and parts[4] in {'verify','retry'}:
            from .workbench_verification import start, status
            row, run, options = self.collection_item(parts[3])
            current = status(self.store, options)
            if current and current['status']=='running':return 202, current
            resource='account:'+options['account_id']
            if parts[4]=='retry' or self.scheduler.collection_session_recovered(resource,options):
                return 202, self.retry_collection_item(row, run, options)
            reason = run['reason'] if run else row['reason']
            risk = self.scheduler.account_risk(resource, options)
            if risk.get('status')=='paused':reason=risk.get('reason')
            if reason not in {'login','captcha'}:
                raise ServiceError(409, '该链接当前无需天猫登录验证。')
            url = risk.get('verification_url') if risk.get('status')=='paused' else None
            return 202, start(self.store, options, row['id'], url or json.loads(row['data'])['value'])
        if path=="/v1/batches":
            request=json.loads(canonical(body))
            for item in request.get("items",[]):
                if isinstance(item,dict) and item.get("kind")=="image":item["value"]=str(self.asset_path(item["value"]))
            ident=self.ingress.submit(request,"batch-"+digest(key)[:24])
            return 202,self.batch(ident)
        if path=='/v1/productions':
            from .production import production_request,production_config
            target=str(self.asset_path(body['target_asset'])) if body.get('target_asset') else None
            request=production_request(body['url'],production_config(body['config']),brief=body.get('brief',''),target=target,product_info=body.get('product_info'))
            ident=self.ingress.submit(request,'production-'+digest(key)[:24])
            return 202,self.batch(ident)
        if path=="/v1/assets":
            asset=self.upload_asset(body)
            return 201,{"id":asset.stem,"url":"/v1/assets/"+asset.stem}
        if path=="/v1/generations":
            source=self.scheduler.run(body["source_run_id"])
            artifact=self.store.get(source["id"],"skill_artifacts",body["skill_hash"])
            if not artifact:raise ServiceError(404,"Skill is not registered in the source run")
            loaded=load_skill(artifact)
            if not loaded["learning_evidence"]:raise ServiceError(400,"Legacy skill needs complete learning evidence before reuse")
            artifact=artifact | {"reference_count":len(loaded["learning_evidence"]["rounds"])}
            config=AgentConfig.model_validate(body.get("config",source["config"]))
            if source['config'].get('controlled_production') and not config.controlled_production:
                raise ServiceError(400,'A controlled round cannot bypass its budget and review policy')
            from .model_budget import ModelLedger
            parent=source['id'] if source['config'].get('controlled_production') else None
            ModelLedger(self.store).validate_parent(parent,config)
            if loaded["is_mock"]!=(config.execution=="mock"):raise ServiceError(400,"Skill and execution provenance do not match")
            ident="run-"+uuid.uuid4().hex[:20];batch="batch-"+uuid.uuid4().hex[:20]
            snapshot={"scope":source["snapshot"]["scope"],"items":[],"skill_artifact":artifact}
            if parent:snapshot['budget_parent']=parent
            if body.get("target_asset"):snapshot["target"]=str(self.asset_path(body["target_asset"]))
            mode=body.get("mode","product_art")
            if mode not in {"product_art","concept_design"}:raise ServiceError(400,"Unsupported generation mode")
            self.store.db.execute("INSERT INTO batches VALUES(?,?,?,?)",(batch,digest(body),canonical(body),time.time()))
            self.scheduler.intake.budget("batch",batch,AggregateBudget.model_validate(body.get("budget",{})).model_dump())
            self.store.db.execute("""INSERT INTO runs(id,task_id,scope_id,batch_id,config,mode,brief,status,created_at,snapshot)
                VALUES(?,?,?,?,?,?,?,'queued',?,?)""",(ident,source["task_id"],source["scope_id"],batch,canonical(config.model_dump()),mode,body.get("brief",""),time.time(),canonical(snapshot)))
            return 202,{"batch_id":batch,"run":self.run(ident)}
        if len(parts)>=4 and parts[1]=="runs":
            ident=parts[2];action=parts[3]
            if action=="cancel":result=self.scheduler.cancel(ident)
            elif action=='collection-recovery':result=self.scheduler.recover_collection(ident,body.get('action'))
            elif action=='production-start':result=self.scheduler.enqueue(ident,'production_start')
            elif action=='delivery':
                from .delivery import export_delivery
                return 201,export_delivery(self.store,ident)
            elif action=="priority":self.scheduler.priority(ident,body["priority"]);result=self.scheduler.run(ident)
            elif action=="inputs":
                payload=dict(body);payload.pop("expected_version",None)
                if "target_asset" in payload:payload["target"]=str(self.asset_path(payload.pop("target_asset")))
                if payload.get("target") and not Path(payload["target"]).resolve().is_relative_to(self.store.root/"intake"/"assets"):
                    raise ServiceError(400,"Upload a target asset before submitting it")
                if 'production' in payload:
                    production=dict(payload['production'])
                    for name in ('mask','background'):
                        if name+'_asset' in production:production[name]=str(self.asset_path(production.pop(name+'_asset')))
                        if production.get(name) and not Path(production[name]).resolve().is_relative_to(self.store.root/'intake'/'assets'):
                            raise ServiceError(400,'Upload production assets before selecting them')
                    payload['production']=production
                result=self.scheduler.enqueue(ident,"input",payload)
            elif action in {"resume","references","reconcile","budget"}:
                payload={k:v for k,v in body.items() if k!="expected_version"}
                result=self.scheduler.enqueue(ident,action if action!="resume" else "resume",payload)
            elif action=='model-budget':
                result=self.scheduler.enqueue(ident,'model_budget',{k:v for k,v in body.items() if k!='expected_version'})
            elif action=='refine-learning':
                from .learning_refinement import validate_start
                payload={k:v for k,v in body.items() if k!='expected_version'}
                validate_start(self.store,ident,**payload)
                result=self.scheduler.enqueue(ident,'refine_learning',payload)
            elif action=='image-set-reviews' and len(parts)==6 and parts[5]=='decision':
                result=self.scheduler.enqueue(ident,'image_set_decision',{'review_id':parts[4],'decision':{k:v for k,v in body.items() if k!='expected_version'}})
            elif action=='learning-reviews' and len(parts)==6 and parts[5]=='decision':
                from .learning_review import validate_learning_decision
                if self.store.records(ident,'skill_reviews'):raise ServiceError(409,'请在 Skill 审核页提交决定')
                review_id=parts[4];row=self.store.get(ident,'learning_reviews',review_id)
                if not row:raise ServiceError(404,'Unknown learning review')
                decision={k:v for k,v in body.items() if k!='expected_version'}
                if row['status']!='pending' or row['hash']!=decision.get('hash'):raise ServiceError(409,'Learning review is stale or its hash does not match')
                validate_learning_decision(row,decision)
                result=self.scheduler.enqueue(ident,'learning_decision',{'review_id':review_id,'decision':decision})
            elif action=="reviews" and len(parts)==6 and parts[5]=="decision":
                review_id=parts[4];row=self.store.get(ident,"reviews",review_id)
                if not row:raise ServiceError(404,"Unknown review")
                decision={k:v for k,v in body.items() if k!="expected_version"}
                if row["status"]!="pending" or decision.get("hash")!=row["hash"]:raise ServiceError(409,"Review is stale or its hash does not match")
                validate_decision(row,decision)
                waiting=self.store.get(ident,"waiting","current",{})
                if waiting.get("review_id")!=review_id:raise ServiceError(409,"Review was superseded")
                result=self.scheduler.enqueue(ident,"decision",{"review_id":review_id,"decision":decision})
            elif action=="notifications" and len(parts)==6 and parts[5]=="retry":
                if not self.store.get(ident,"outbox",parts[4]):raise ServiceError(404,"Unknown notification")
                result=self.scheduler.enqueue(ident,"notify",{"review_id":parts[4]})
            else:raise ServiceError(404,"Unknown run action")
            return 202,{"run":self.run(result["id"])}
        if len(parts)==4 and parts[1]=="items":
            ident=parts[2]
            if parts[3]=="identify":result=self.ingress.identify(ident,{k:v for k,v in body.items() if k!="expected_version"})
            elif parts[3]=="retry-validation":self.ingress.retry(ident);result={"id":ident,"status":"validating"}
            elif parts[3]=="replace-link":self.ingress.replace(ident,{k:v for k,v in body.items() if k!="expected_version"});result={"id":ident,"status":"validating"}
            else:raise ServiceError(404,"Unknown item action")
            return 202,result
        if len(parts)==4 and parts[1]=="tasks" and parts[3]=="aliases":
            self.scheduler.intake.alias(parts[2],body["alias"],body.get("namespace","user"));return 200,{"id":parts[2]}
        if len(parts)==4 and parts[1]=="budgets":
            self.scheduler.increase_budget(parts[2],parts[3],body["limits"]);return 200,self.scheduler.budget(parts[2],parts[3])
        if path=="/v1/resources/unblock":self.scheduler.unblock(body["resource"]);return 200,{"resource":body["resource"]}
        raise ServiceError(404,"Unknown endpoint")

    def write(self, path: str, body: dict, key: str, expected: int | None=None):
        if not path.startswith("/v1/"):raise ServiceError(404,"Unknown endpoint")
        if not key or len(key)>128:raise ServiceError(400,"Idempotency-Key is required (max 128 characters)")
        if not isinstance(body,dict):raise ServiceError(400,"Expected a JSON object")
        allowed=None
        if path=="/v1/assets":allowed={"data"}
        elif path=='/v1/workbench/collections':allowed={'url','pipeline_version','profile_id','supplements','manual','shop_name'}
        elif path.startswith('/v1/workbench/platform-repairs/'):allowed={'sha256'}
        elif path=='/v1/workbench/platform-accounts/add':allowed={'platform','label'}
        elif path in {'/v1/workbench/platform-accounts/login','/v1/workbench/platform-accounts/confirm'}:allowed={'platform','profile_id'}
        elif path.startswith('/v1/workbench/skills/') and path.endswith('/generation'):allowed={'data','product_info','sample_id','sample_sha256','album_id','album_sha256','allow_partial_plan','overlays'}
        elif path.startswith('/v1/workbench/runs/'):
            allowed={'tokens':{'add_tokens'},'effect-cancel':{'run_id','run_version'},'album-copy':{'hash','points'},
                     'final-review':{'action','reason','feedback','review_hash','slots','partial'}}.get(path.rsplit('/',1)[-1],set())
        elif path.startswith('/v1/workbench/items/') and '/page-imports' in path:
            allowed={'page-imports':{'filename','relative_path','size','sha256'},'chunks':{'index','data'},
                'shop':{'shop_name'},'seed':{'product_id'},'review':{'product_id','list_hash','choices','brand'},'finish':{'list_hash'},'confirm':{'product_id'}}.get(path.rsplit('/',1)[-1],set())
        elif path.startswith('/v1/workbench/items/') and path.endswith('/distill'):allowed={'config','brief','target_asset','product_info'}
        elif path.startswith('/v1/workbench/items/') and path.endswith('/tokens'):allowed={'add_tokens'}
        elif path.startswith('/v1/workbench/items/') and path.endswith('/effects'):allowed={'history_image','target_asset','product_info','skill_sha256'}
        elif path.startswith('/v1/workbench/items/') and path.endswith('/effect-assets'):allowed={'data'}
        elif path.startswith('/v1/workbench/items/') and path.endswith('/effect-cancel'):allowed={'run_id','run_version'}
        elif path.startswith('/v1/workbench/items/') and path.endswith('/model-switch'):allowed={'hash'}
        elif path.startswith('/v1/workbench/items/') and path.endswith('/skill-wait'):allowed={'choice','hash'}
        elif path.startswith('/v1/workbench/items/') and path.endswith('/skill-review'):
            from .skill_release import DECISION_FIELDS
            allowed=DECISION_FIELDS
        elif path.startswith('/v1/workbench/items/') and path.endswith('/final-review'):allowed={'action','reason','feedback','review_hash','slots'}
        elif path.startswith('/v1/workbench/items/'):allowed=set()
        elif path=='/v1/productions':allowed={'url','config','brief','target_asset','product_info'}
        elif path=="/v1/generations":allowed={"source_run_id","skill_hash","mode","brief","target_asset","config","budget"}
        elif path=="/v1/resources/unblock":allowed={"resource"}
        pieces=path.strip("/").split("/")
        if len(pieces)>=4:
            if pieces[1]=="runs":
                allowed={"cancel":set(),'collection-recovery':{'action'},'delivery':set(),'production-start':set(),'image-set-reviews':{'action','hash','slots','feedback'},"priority":{"priority"},"inputs":{"target","target_asset","brief","feedback","production"},"resume":set(),
                    "references":{"candidates","retry_unavailable"},"reconcile":{"stage","manual","note","retry_failed","retry_unknown","recover_submission"},
                    "budget":{"model_requests","tool_calls","image_calls","stage_requests","stage_tools","timeout_seconds"},
                    'model-budget':{'scope','limits','call_id','receipt','allow_unknown_call','note'},'learning-reviews':{'action','hash','feedback','refresh_observations'},
                    "reviews":{"action","hash","scope","feedback","change_scope","output_ids","assessment"},"notifications":set()}.get(pieces[3])
            elif pieces[1]=="items":
                allowed={"identify":{"brand","category","product_id","series","substyle"},"retry-validation":set(),
                    "replace-link":{"value","brand","category","product_id","series","substyle"}}.get(pieces[3])
            elif pieces[1]=="tasks":allowed={"alias","namespace"}
            elif pieces[1]=="budgets":allowed={"limits"}
        if path.startswith('/v1/workbench/items/') and '/page-imports' not in path and not path.endswith(('/distill','/tokens','/effects','/final-review','/skill-review','/skill-wait','/model-switch','/effect-assets','/effect-cancel')) and body:raise ServiceError(400,"Unknown request fields")
        if allowed is not None and set(body)-allowed-{"expected_version"}:raise ServiceError(400,"Unknown request fields")
        fingerprint=digest({"path":path,"body":body})
        parts=path.strip("/").split("/")
        with self.store.transaction():
            prior=self.store.db.execute("SELECT * FROM api_requests WHERE key=?",(key,)).fetchone()
            if prior:
                if prior["request_hash"]!=fingerprint:raise ServiceError(409,"Idempotency key reused with different input")
                status,response=prior["status_code"],json.loads(prior["response"])
            else:
                if len(parts)>=4 and parts[1] in {"runs","items","tasks"}:
                    kind={"runs":"run","items":"item","tasks":"task"}[parts[1]]
                    table={"run":"runs","item":"batch_items","task":"brand_tasks"}[kind]
                    if not self.store.db.execute(f"SELECT 1 FROM {table} WHERE id=?",(parts[2],)).fetchone():raise ServiceError(404,"Unknown entity")
                    version=expected if expected is not None else body.get("expected_version")
                    if type(version) is not int:raise ServiceError(428,"If-Match or expected_version is required")
                    if version!=self.store.version(kind,parts[2]):raise ServiceError(409,"State changed; reload before writing")
                if (len(parts)==4 and parts[1]=="budgets") or path=="/v1/resources/unblock":
                    kind="budget" if parts[1]=="budgets" else "resource"
                    ident=parts[2]+"/"+parts[3] if kind=="budget" else body["resource"]
                    version=expected if expected is not None else body.get("expected_version")
                    if type(version) is not int:raise ServiceError(428,"An expected version is required")
                    if version!=self.store.version(kind,ident):raise ServiceError(409,"State changed; reload before writing")
                status,response=self._dispatch(path,body,key)
                self.store.db.execute("INSERT INTO api_requests VALUES(?,?,?,?,?)",(key,fingerprint,status,canonical(response),time.time()))
        if path.endswith('/skill-review'):
            from .learning_review import resume_review
            found=self.store.db.execute("SELECT job,data FROM records WHERE kind='skill_reviews' AND key=? AND json_extract(data,'$.hash')=?",
                                        (body['review_id'],body['hash'])).fetchone()
            if found:
                row=json.loads(found['data'])
                if row['snapshot']['profile']=='learning' and not self.store.db.execute('SELECT 1 FROM runs WHERE id=?',(found['job'],)).fetchone():
                    from .engine import Agent
                    agent=Agent(self.store.root)
                    try:resume_review(agent,found['job'],row,body,response)
                    finally:agent.close()
        return status,response
