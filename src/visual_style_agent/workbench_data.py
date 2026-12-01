"""Read-only business views over the queue, capture checkpoints and registered artifacts."""
import json
import time
from pathlib import Path
import re
from urllib.parse import quote
import zipfile

from .progress import nodes
from .service import ServiceError
from .domain import AgentError, PLATFORM_ACCESS_PAUSES, PLATFORM_ACCOUNT_PAUSES
from .storage import file_hash
from .platforms.registry import LEGACY, identify
from .workbench_history import WorkbenchHistory
from .workbench_reasons import reason_fields


SKILL_RECORDS = ("skill_artifacts", "codex_skill_exports", "store_skill_exports", "accepted_store_skill_exports")
CAPTURE_REASONS = PLATFORM_ACCESS_PAUSES | {"login", "captcha", "platform_budget", "platform_timeout", "platform_connection", "resource_busy", "needs_evidence"}


CHAIN_LABELS = {
    'collecting':'采集中', 'collect_failed':'采集未完成', 'waiting_distill':'待蒸馏',
    'distilling':'蒸馏中', 'distill_paused':'蒸馏已暂停', 'skill_review':'Skill 待审核',
    'skill_revising':'Skill 返修中', 'distill_ended':'蒸馏未完成，可重新蒸馏',
    'ready_to_generate':'待生成效果图', 'generating':'效果图生成中',
    'effect_review':'效果图待审核', 'effect_batch_review':'主图待确认', 'completed':'已完成',
    'effect_rejected':'效果图被拒绝', 'effect_failed':'出图失败', 'effect_cancelled':'出图已取消',
    'effect_changes':'效果图返修中', 'effect_paused':'出图已暂停',
}


def effect_state(item):
    effect = item['effect']
    if effect['verdict'] == 'approve' and effect['status'] == 'completed':return 'completed'
    if effect['verdict']=='reject' and effect['status'] in {'completed','cancelled'}:return 'effect_rejected'
    if effect['status']=='failed':return 'effect_failed'
    if effect['status']=='cancelled':return 'effect_cancelled'
    if item.get('final_review'):return 'effect_batch_review' if item['final_review'].get('batch') else 'effect_review'
    if effect['status']=='waiting_input' and effect.get('reason') not in {'image_pending',None}:return 'effect_paused'
    if effect.get('repairing') or (effect['verdict']=='changes' and effect['status'] in {'queued','running'}):
        return 'effect_changes'
    return 'generating'


def chain_state(item):
    if item['status'] in {'failed', 'cancelled', 'invalid', 'needs_identity'} or (
            item['status'] == 'waiting_input' and item.get('reason') not in {'platform_budget', 'resource_busy'}):
        return 'collect_failed'
    if item['status'] != 'completed':return 'collecting'
    if item.get('effect'):return effect_state(item)
    run = item.get('distill')
    if not run:return 'waiting_distill'
    if run.get('pipeline_state')=='skill_accepted':return 'completed'
    if item.get('can_redistill'):return 'distill_ended'
    review = item.get('skill_review') or {}
    if review.get('status') == 'submitting':return 'distilling'
    if item.get('collection_focus') and review.get('status') == 'approved':return 'completed'
    if (run['status'] in {'failed','cancelled'} or review.get('status')=='rejected'
            or run['status'] is None and run.get('item_status') in {'invalid','needs_identity','removed'}):
        return 'distill_ended'
    if item.get('can_generate'):return 'ready_to_generate'
    if run['status'] == 'waiting_input':
        if review.get('status') == 'queued_changes':return 'skill_revising'
        if run['reason'] == 'learning_review' and review.get('status') == 'pending':return 'skill_review'
        return 'distill_paused'
    if run['status'] in {'queued','running'} and review.get('status') in {'changes_requested','queued_changes'}:
        return 'skill_revising'
    return 'distilling' if run['status'] in {None,'queued','running','cancelling'} else 'distill_paused'


def model_usage(store, job):
    from decimal import Decimal
    from .model_budget import ModelLedger
    result = {}
    for call in ModelLedger(store).snapshot(job)['calls']:
        row = result.setdefault(call['model'], {'model':call['model'], 'calls':0, 'tokens':0, 'credit':'0', 'unknown':[]})
        receipt = call.get('receipt')
        if receipt:
            row['calls'] += 1
            row['tokens'] += receipt.get('prompt_tokens',0) + receipt.get('completion_tokens',0)
            cost = (store.get(job, 'model_call_details', call['id']) or {}).get('cost')
            if cost is not None:row['credit'] = str(Decimal(row['credit']) + Decimal(cost) / 1_000_000_000)
            elif 'cost' in receipt:row['credit'] = str(Decimal(row['credit']) + Decimal(receipt['cost']))
        elif call['status']=='written_off':
            estimate=(store.get(job,'model_call_details',call['id']) or {}).get('cost',0)
            row['estimated_cost']=str(Decimal(row.get('estimated_cost',0))+Decimal(estimate)/1_000_000_000)
            row['credit']=str(Decimal(row['credit'])+Decimal(estimate)/1_000_000_000)
        elif call['status'] in {'unknown','reserved'}:
            row['unknown'].append({'id':call['id'], 'stage':call['stage'], 'status':call['status']})
    return list(result.values())


def artifact_url(job, sha256):
    return f"/v1/runs/{quote(job, safe='')}/artifacts/{sha256}"


def read_checkpoint(path, root):
    try:
        if not path.resolve().is_relative_to(root) or path.stat().st_size > 4_000_000:
            return {}
        value = json.loads(path.read_bytes())
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def phase_for(node):
    name = (node.get("metadata") or {}).get("node") or node["node_key"].rsplit("/", 1)[-1]
    if node["node_key"].startswith("collect/") or name == "collect_set":
        return "capture"
    if node["kind"] != "graph":
        return None
    if name == "prepare":
        return "prepare"
    if name in {"seed", "reference", "synthesize", "learning_changes"}:
        return "learn"
    if name in {"task_input", "production_input", "analyze_target", "generate", "retry_input", "set_plan", "set_select", "set_advance"}:
        return "generate"
    # 候选 Skill 打包与最终人工确认同属第 ⑥ 节点：只有确认后才算完成。
    if name in {"package", "reuse", "learning_review", "review", "notify", "wait", "changes", "set_finish", "set_review"}:
        return "review"
    return None


CHAIN = ("prepare", "validate", "capture", "learn", "generate", "review")
WAITING = {"waiting_input", "waiting_confirmation"}
TARGET_REASONS = {"target_input", "target_selection"}
BUDGET_REASONS = {"budget_exceeded", "model_budget_exceeded"}


def public_product_id(row):
    item=json.loads(row['data'] or '{}')
    link=identify(item.get('value',''))
    return link['canonical_id'] if link else item.get('product_id')


class WorkbenchView:
    def __init__(self, service, real_only=False):
        self.service = service
        self.store = service.store
        self.real_only = real_only
        self.history = WorkbenchHistory(self.store.root)

    def jobs(self):
        rows = self.store.db.execute("""
            SELECT r.id AS id,r.status,r.reason,r.created_at AS created_at,r.priority AS priority,
                   r.next_run_at,b.name AS brand,l.category,COALESCE(j.config,r.config) AS config,j.request
            FROM runs r JOIN brand_tasks t ON r.task_id=t.id JOIN brands b ON t.brand_id=b.id
            JOIN learning_scopes l ON r.scope_id=l.id LEFT JOIN jobs j ON r.id=j.id
            UNION ALL
            SELECT j.id,j.status,j.reason,NULL,0,0,NULL,NULL,j.config,j.request
            FROM jobs j WHERE NOT EXISTS (SELECT 1 FROM runs r WHERE r.id=j.id)
            ORDER BY priority DESC,created_at,id
        """)
        results = []
        for row in rows:
            job = dict(row)
            if self.store.get(job['id'],'collection_control','hidden'):continue
            job["config"] = json.loads(job["config"] or "{}")
            if self.real_only and job['config'].get('execution') == 'mock':
                continue
            job["request"] = json.loads(job["request"] or "{}")
            if not job["brand"]:
                product = self.store.get(job["id"], "products", "seed") or next(iter(self.store.records(job["id"], "products")), {})
                job["brand"], job["category"] = product.get("brand"), product.get("category")
            results.append(job)
        return results

    def job_summary(self, job, *, effect_details=False, collection_focus=False):
        ident = job["id"]
        last = self.store.db.execute("SELECT MAX(created_at) FROM change_events WHERE run_id=?", (ident,)).fetchone()[0]
        active = self.store.db.execute("""
            SELECT node_key,kind,metadata FROM node_runs
            WHERE job=? AND status='running' AND (parent IS NULL OR node_key LIKE 'collect/%')
            ORDER BY CASE WHEN node_key LIKE 'collect/%' THEN 0 ELSE 1 END, started_at DESC LIMIT 1
        """, (ident,)).fetchone()
        phase = phase_for(dict(active) | {"metadata":json.loads(active["metadata"] or "{}")}) if active and job["status"] == "running" else None
        collection_state={}
        if job['config'].get('collection_only'):
            from .workbench_collection import ROWS, item_state
            item=self.store.db.execute(ROWS+' AND i.run_id=?',(ident,)).fetchone()
            if item:collection_state=item_state(self.store,item)
            if supplements:=self.store.get(ident,'collection_supplements','current'):
                collection_state['supplements']=supplements['items']
            if job['status']=='completed' and (shortfall:=self.shortfall(ident)):collection_state['shortfall']=shortfall
        from .workbench_effects import LIBRARY_GENERATION
        library_effect = self.store.get(ident, LIBRARY_GENERATION, 'current')
        result = {key:job[key] for key in ("id", "brand", "category", "status", "reason", "next_run_at")} | {
            "updated_at":last or job["created_at"], "active_phase":phase,
            "is_mock":job["config"].get("execution") == "mock",
            "collection_only":bool(job['config'].get('collection_only')),
            "learning_only":bool(job['config'].get('learning_only')),
        } | collection_state | self.handoff(ident, job['config'], collection_focus=collection_focus)
        result.update(reason_fields(result['reason']))
        if result['collection_only']:result['chain_state'] = chain_state(result)
        if library_effect:
            from .workbench_effects import effect_snapshot, REVIEW_REASONS
            effect = effect_snapshot(self.store, None, library_effect, include_versions=effect_details)
            result.update(library_generation=True, category=library_effect['product_info']['category'], effect=effect)
            if result['status']=='waiting_input' and result['reason'] in REVIEW_REASONS and not effect['repairing']:
                result['final_review'] = self.pending_set_review(ident, include_comparison=effect_details)
            result['chain_state'] = effect_state(result)
            if not effect_details:result['effect'] = {'progress':effect['progress']}
        return result

    def handoff(self, ident, config, *, collection_focus=False):
        """采集任务与其蒸馏任务的双向关联；蒸馏沿用已冻结的采集集，不重新采集。"""
        from .collection_handoff import EFFECT, HANDOFF, approved_skill, can_restart, current_distillation, current_skill_review
        from .workbench_collection import CONTROL
        if config.get('collection_only'):
            item = self.store.db.execute("SELECT id FROM batch_items WHERE run_id=?", (ident,)).fetchone()
            value = item and self.store.get(item[0], CONTROL, HANDOFF)
            if not value:
                return {"distill":None}
            run = current_distillation(self.store,value)
            distill = {"batch_id":value['batch_id'], "run_id":run.get('id'), "status":run.get('status'),
                "reason":run.get('reason') or run.get('item_reason'), "item_status":run.get('item_status'),
                "learning_only":bool(json.loads(run.get('config') or '{}').get('learning_only')), "auto":bool(value.get('auto'))}
            if run.get('stage_owner'):
                distill.update(stage_owner=run['stage_owner'],pipeline_state=run.get('pipeline_state'))
            result = {"distill":distill, "effect":None, "token_gate":None, "final_review":None, "can_generate":False, "can_redistill":False, "call_overrun":None}
            effect = None if collection_focus else self.store.get(item[0], CONTROL, EFFECT)
            from .workbench_effects import effect_snapshot
            effect_view=effect_snapshot(self.store,item[0],effect) if effect else None
            effect_run=effect_view and (effect_view|{'id':effect_view['run_id']})
            result['effect']=effect_view
            distill.update(reason_fields(distill['reason']))
            result['unknown_call_count']=len(self.unknown_calls(item[0], 'distill' if collection_focus else None))
            if collection_focus:result['collection_focus']=True
            ident = run.get('id')
            review_job=self.store.get(ident,'visual_pipeline','result',{}).get('review_job',ident)
            if review_job and self.store.records(review_job,'skill_reviews'):
                result['skill_review_url']='/skill-review?run='+review_job
            review = current_skill_review(self.store, ident) if ident else None
            command = json.loads(run.get('command') or '{}')
            if review:
                status = review['status']
                if command.get('kind') == 'learning_decision':
                    action = command['payload']['decision']['action']
                    status = 'queued_changes' if action == 'changes' else 'submitting'
                decided=self.store.db.execute("""SELECT created_at FROM change_events WHERE run_id=? AND entity_id=?
                    AND event='learning_decision_committed' ORDER BY id DESC LIMIT 1""",(ident,review['id'])).fetchone()
                result['skill_review'] = {'id':review['id'], 'hash':review['hash'], 'status':status,
                    'sha256':review['snapshot']['artifact'].get('sha256'), 'revision':review['snapshot']['artifact']['revision'],
                    'decided_at':decided[0] if decided else None}
            retry = not effect_run or effect_run['status'] in {'failed','cancelled'} or result['effect']['verdict'] == 'reject'
            result['can_generate'] = bool(not collection_focus and run.get('status') == 'completed' and retry and approved_skill(self.store, ident, review))
            ended = can_restart(run) or review and review['status']=='rejected'
            result['can_redistill'] = bool(ended and not effect)
            if ident and run['status'] == 'waiting_input':
                from .model_budget import ModelLedger
                result['distill']['used'] = ModelLedger(self.store).total_tokens(ident)['used']
                waiting = self.store.get(ident, 'waiting', 'current', {})
                result['distill']['message'] = waiting.get('message')
                if run['reason'] == 'model_switch':result['model_switch'] = self.store.get(ident,'model_switch','current')
            for linked in (effect_run, run.get('id') and run):
                if linked and linked['status'] == 'waiting_input' and linked['reason'] in {'model_budget_exceeded','model_call_overrun'}:
                    overrun = self.call_overrun(linked['id'])
                    if overrun:result["call_overrun"] = overrun
                    elif linked['reason'] == 'model_budget_exceeded':result["token_gate"] = self.token_gate(linked['id'])
                    break
            if effect_run and not effect_run['repairing'] and effect_run['status'] == 'waiting_input' and effect_run['reason'] in {'image_set_review', 'image_batch_review'}:
                result["final_review"] = self.pending_set_review(effect_run['id'])
            return result
        effect = self.store.db.execute("""SELECT i.run_id FROM records r JOIN batch_items i ON i.id=r.job
            WHERE r.kind=? AND ((r.key=? AND json_extract(r.data,'$.run_id')=?) OR
            (r.key='effect_history' AND EXISTS(SELECT 1 FROM json_each(r.data) h WHERE json_extract(h.value,'$.run_id')=?)))""", (CONTROL, EFFECT, ident, ident)).fetchone()
        if effect:
            return {"source_run":effect[0], "effect_of":True}
        pipeline = self.store.db.execute("""SELECT json_extract(snapshot,'$.collection_run') FROM runs WHERE id=?
            AND json_extract(snapshot,'$.stage_owner') IN ('distill','acceptance')""", (ident,)).fetchone()
        if pipeline and pipeline[0]:return {"source_run":pipeline[0]}
        batch = self.store.db.execute("SELECT batch_id FROM batch_items WHERE run_id=?", (ident,)).fetchone()
        source = batch and self.store.db.execute("""SELECT i.run_id FROM records r JOIN batch_items i ON i.id=r.job
            WHERE r.kind=? AND ((r.key=? AND json_extract(r.data,'$.batch_id')=?) OR
            (r.key='distill_history' AND EXISTS(SELECT 1 FROM json_each(r.data) h WHERE json_extract(h.value,'$.batch_id')=?)))""", (CONTROL, HANDOFF, batch[0], batch[0])).fetchone()
        return {"source_run":source[0]} if source else {}

    def distill_attempts(self,item):
        from .collection_handoff import distill_run, handoff_state
        from .workbench_collection import CONTROL
        current=handoff_state(self.store,item)
        for attempt in self.store.get(item,CONTROL,'distill_history',[])+([current] if current else []):
            run=distill_run(self.store,attempt)
            yield attempt,run,run['id'] if run else attempt.get('run_id')

    def unknown_calls(self,item,phase=None):
        """Unresolved calls of the item, each tagged with its phase (``distill`` or ``effect``)."""
        from .model_budget import unknown_calls
        from .workbench_collection import row_for
        row=row_for(self.store,item)
        if not row or row['status']=='removed':raise ServiceError(404,'找不到该采集任务。')
        from .workbench_collection import CONTROL
        effects=self.store.get(item,CONTROL,'effect_history',[])+[self.store.get(item,CONTROL,'effect',{})]
        phases={job:'distill' for _,_,job in self.distill_attempts(item) if job}
        phases.update({effect['run_id']:'effect' for effect in effects if effect.get('run_id')})
        calls=[call|{'phase':phases[call['run_id']]} for call in unknown_calls(self.store,list(phases))]
        return [call for call in calls if phase is None or call['phase']==phase]

    def attempts(self, item):
        result = []
        for attempt,run,job in self.distill_attempts(item):
            reason=run['reason'] if run else attempt.get('reason')
            row = self.store.db.execute("SELECT r.created_at,                 (SELECT MIN(started_at) FROM node_runs WHERE job=r.id) AS started_at,                 (SELECT MAX(created_at) FROM change_events WHERE kind='run' AND run_id=r.id AND                  json_extract(data,'$.status') IN ('completed','failed','cancelled')) AS finished_at                 FROM runs r WHERE r.id=?", (job,)).fetchone() if job else None
            result.append({'run_id':job, 'status':run['status'] if run else attempt.get('status'),
                'reason':reason, **reason_fields(reason),
                'started_at':(row['started_at'] or row['created_at']) if row else attempt.get('created_at'),
                'finished_at':(row['finished_at'] or attempt.get('archived_at')) if row and run and run['status'] in {'completed','cancelled','failed'} else attempt.get('archived_at'),
                'usage':model_usage(self.store, job) if job else []})
        return result

    def historical_font_repairs(self, job):
        """Compare frozen observations to their matching paid replies when old repairs had no audit row."""
        from .storage import digest
        entries = []
        for row in self.store.db.execute("""SELECT r.key,r.data,s.result FROM records r JOIN stages s
            ON s.job=r.job AND s.key=json_extract(r.data,'$.stage')
            WHERE r.job=? AND r.kind='provider_responses' AND s.task='observe'
            AND s.result IS NOT NULL AND (r.data LIKE '%italic%' OR r.data LIKE '%oblique%')""", (job,)):
            response = json.loads(row['data'])
            text = re.sub(r'^\s*```(?:json)?\s*|\s*```\s*$', '', response['text'].strip())
            try:original = json.loads(text)
            except ValueError:continue
            if not isinstance(original,dict) or not isinstance(original.get('presentation'),list):continue
            final = {frame['asset_id']:frame['labels'] for frame in json.loads(row['result']).get('presentation', [])}
            for frame in original['presentation']:
                if not isinstance(frame,dict) or not isinstance(frame.get('labels'),list):continue
                ident = frame.get('asset_id')
                if not isinstance(ident,str):continue
                for i,(before,after) in enumerate(zip(frame['labels'], final.get(ident, []))):
                    if (isinstance(before,dict) and before.get('font_weight') in ('italic','oblique')
                            and after['font_weight']=='unknown' and before.get('box')==after.get('box')
                            and before.get('kind')==after.get('kind') and before.get('text')==after.get('text')):
                        entries.append({'kind':'historical_font_weight', 'title':'历史处理 · 斜体字重标为未知',
                            'data':{'call_id':row['key'], 'response_sha256':digest(response), 'asset_id':ident,
                                    'label_index':i, 'before':before['font_weight'], 'after':after['font_weight']}})
        return entries

    def reviewed_skill(self, item):
        from .collection_handoff import current_skill_review, distill_run, handoff_state
        from .skills import load_skill
        from .storage import digest
        from .workbench_collection import row_for
        row = row_for(self.store, item)
        if not row or row['status'] == 'removed':raise ServiceError(404, '找不到该采集任务。')
        handoff = handoff_state(self.store, item)
        run = handoff and distill_run(self.store, handoff)
        if not run:raise ServiceError(404, '当前没有 Skill 审核单。')
        job = run['id']
        if self.real_only and json.loads(run['config'])['execution'] == 'mock':
            raise ServiceError(404, '找不到该采集任务。')
        review = current_skill_review(self.store, job)
        if not review:raise ServiceError(404, '当前没有 Skill 审核单。')
        snapshot = review['snapshot']; artifact = snapshot['artifact']
        if digest(snapshot) != review['hash']:raise ServiceError(409, 'Skill 审核快照已改变。')
        try:
            archive = Path(artifact['archive']).resolve()
            if not archive.is_relative_to(self.store.root / 'jobs' / job):raise AgentError('Skill 路径不属于该任务')
            loaded = load_skill(artifact)
        except (AgentError, OSError, ValueError, zipfile.BadZipFile) as error:
            raise ServiceError(409, 'Skill 文件与审核记录不符。') from error
        if review['status']=='pending':
            from .learning_review import release_candidate
            release_candidate(self.store,job,review,adopt=True)
        previews = {r['asset_id']:artifact_url(job,r['sha256']) for r in loaded.get('presentation_previews', [])}
        visual=(loaded.get('learning_evidence') or {}).get('visual_inputs',{})
        covers={}
        for product in loaded['reference_index']:
            frames=visual.get(product['id'],{}).get('images',[])
            sha=(frames[0].get('full_preview_sha256') or frames[0]['preview_sha256']) if frames else product['sha256']
            covers[product['id']]=artifact_url(job,sha)
        names={r['id']:(visual.get(r['id'],{}).get('source_text') or {}).get('title') or r['id'] for r in loaded['reference_index']}
        templates = [t | {'id':t['asset_id'], 'preview_url':previews.get(t['asset_id']) or artifact_url(job,t['preview_sha256']),
                          'image_url':artifact_url(job,t.get('full_preview_sha256') or t['preview_sha256'])}
                     for t in loaded.get('presentation', {}).get('templates', [])]
        usage = model_usage(self.store, job)
        kinds = {
            'compilation_scope_normalizations':'单品证据规则改为单品专用',
            'learning_evidence_aliases':'图片编号归并为商品 ID',
            'model_overrun_reviews':'采用经人工复核的超预留回执',
            'compiled_style_normalizations':'历史处理 · 自动补算缺失维度和层级',
            'paid_response_normalizations':'历史付费响应整理',
            'model_local_repairs':'模型输出整理',
            'model_output_headroom':'单次输出预留调整',
            'model_switch_confirmations':'确认变更蒸馏模型',
            'model_manual_reconciliations':'人工核对服务商用量',
        }
        processing = [{'kind':kind, 'title':title, 'data':data}
                      for kind,title in kinds.items() for data in self.store.records(job, kind)] + self.historical_font_repairs(job)
        models = loaded.get('models') or [r['model'] for r in usage if r['calls']]
        risks = []
        if len(models) > 1:risks.append({'code':'mixed_model', 'severity':'warning', 'details':models})
        unknown=self.unknown_calls(item,'distill')
        if unknown:risks.append({'code':'unknown_call','severity':'warning','details':unknown})
        scope = [entry['data']['changes'] for entry in processing if entry['kind']=='compilation_scope_normalizations']
        if scope:risks.append({'code':'scope_narrowed', 'severity':'warning', 'details':scope})
        decision_at = self.store.db.execute("""SELECT created_at FROM change_events WHERE run_id=? AND entity_id=?
            AND event='learning_decision_committed' ORDER BY id DESC LIMIT 1""", (job, review['id'])).fetchone()
        return {'review_url':'/skill-review?run='+job,'review':{k:review[k] for k in ('id','hash','status')} | {'decided_at':decision_at[0] if decision_at else None},
            'directory_url':artifact_url(job,(snapshot.get('store_skill') or artifact)['sha256']),
            'artifact':{k:loaded[k] for k in ('sha256','revision','is_mock')} | {'models':models},
            'rules':loaded['style']['rules'], 'recipes':loaded['recipes'], 'templates':templates,
            'coverage_matrix':snapshot.get('coverage_matrix') or loaded.get('quality'), 'usage':usage,
            'collections':snapshot.get('collections', []), 'evidence_products':covers, 'product_names':names, 'processing_log':processing, 'risks':risks}

    def call_overrun(self, ident):
        """单次调用的实际输出/输入超过了它自己的预留（总额度并未用完）：追加总额度解决不了，需另行处理。"""
        from .model_budget import ModelLedger
        if ModelLedger(self.store).total_tokens(ident)['overrun']:
            return None
        for row in self.store.db.execute("SELECT id,stage,model,reservation,receipt FROM model_calls WHERE job=? AND status='overrun' AND receipt IS NOT NULL ORDER BY rowid DESC", (ident,)):
            held = json.loads(row['reservation'])['reserved']; receipt = json.loads(row['receipt'])
            if receipt.get('completion_tokens', 0) > held['output_tokens'] or receipt.get('prompt_tokens', 0) > held['input_tokens']:
                return {"run_id":ident, "call_id":row['id'], "stage":row['stage'], "model":row['model'],
                        "reserved_output":held['output_tokens'], "actual_output":receipt.get('completion_tokens', 0),
                        "reserved_input":held['input_tokens'], "actual_input":receipt.get('prompt_tokens', 0),
                        "used":ModelLedger(self.store).total_tokens(ident)['used'],
                        "configured_output":(self.store.job(ident)["config"].get("model_budget") or {}).get("per_request_output_tokens") or held["output_tokens"]}
        return None

    def token_gate(self, ident):
        from .model_budget import MAX_TOTAL_TOKENS, ModelLedger
        usage = ModelLedger(self.store).total_tokens(ident)
        return {"run_id":ident, "used":usage["used"], "reserved":usage["reserved"], "ceiling":usage["ceiling"],
                "max_total":MAX_TOTAL_TOKENS, "max_add":max(0, MAX_TOTAL_TOKENS - (usage["ceiling"] or 0))}

    def pending_set_review(self, ident, *, include_comparison=True):
        waiting = self.store.get(ident, "waiting", "current", {})
        row = waiting.get("review_id") and self.store.get(ident, "image_set_reviews", waiting["review_id"])
        if not row or self.store.get(ident, "image_set_verdicts", row["id"]):
            return None
        report = row["snapshot"]["report"]
        result = {"run_id":ident, "review_id":row["id"], "hash":row.get("hash"), "slots":[r["slot_id"] for r in report["ordered_outputs"]]}
        batch = row["snapshot"].get("batch")
        if not include_comparison:return {'batch':batch}
        if batch:
            from .image_sets import batch_forecast
            from .workbench_effects import batch_slots
            planned = report["plan"]["slots"]
            result.update(batch=batch, next_batch=batch_forecast(self.store, ident, row),
                          planned=len(planned), blocked=sum(bool(slot["blocked_reason"]) for slot in planned),
                          generated=len(report["ordered_outputs"]),
                          comparison=batch_slots(self.store, ident, row))
        elif report.get('complete') is False:
            flagged = {issue['slot_id'] for issue in report.get('overview', {}).get('issues', [])}
            flagged.update(check['slot_id'] for check in report.get('evaluation', {}).get('checks', []) if check['status'] != 'match')
            result['quality_flagged'] = len(flagged.intersection(result['slots']))
        return result

    def shortfall(self, ident):
        """已冻结采集集少于目标时，给出实际/目标数量和候选被排除的原因汇总。"""
        job_root = (self.store.root / "jobs" / ident).resolve()
        frozen = self.store.get(ident, "reference_sets", "complete") or {}
        if not frozen.get("manifest"):
            return None
        document = read_checkpoint(Path(frozen["manifest"]), job_root)
        if not document.get("insufficient_products") or not isinstance(document.get("target_products"), int):
            return None
        discovery = read_checkpoint(Path(document["discovery_manifest"]), job_root) if document.get("discovery_manifest") else {}
        groups = {}
        for row in discovery.get("rejected", []):
            reason = row.get("reason") or ""
            if reason == "identity_incomplete":
                kind, missing = "missing", tuple(row.get("missing") or ())
            elif reason == "duplicate_article_or_asset" or "repeat" in reason or "duplicate" in reason:
                kind, missing = "duplicate", ()
            elif "differs from seed" in reason or "not from the seed store" in reason:
                kind, missing = "out_of_scope", ()
            else:
                kind, missing = "unavailable", ()
            groups[(kind, missing)] = groups.get((kind, missing), 0) + 1
        return {"collected":len(document.get("products", [])), "target":document["target_products"],
                "candidates":len(discovery.get("catalog", {}).get("candidates", [])),
                "checked":len(discovery.get("rejected", [])) + len(discovery.get("verified", [])),
                "rejections":[{"kind":kind, "missing":list(missing), "count":count} for (kind, missing), count in groups.items()]}

    def overview(self, *, collection_focus=False):
        jobs = self.jobs()
        if collection_focus:
            from .workbench_effects import registered_effects
            effect_ids = set(registered_effects(self.store))
            visible_effects = [job['id'] for job in jobs if job['id'] in effect_ids]
            jobs = [job for job in jobs if job['id'] not in effect_ids and not job['request'].get('skill_artifact')
                    and not job['request'].get('pipeline_owner')
                    and not (job['status']=='completed' and (job['config'].get('platform_options') or {}).get('visual_pipeline'))]
        job_ids = {job['id'] for job in jobs}
        from .workbench_collection import ROWS, item_state, queued
        positions={row['id']:index for index,row in enumerate(queued(self.store))}
        submissions=self.store.db.execute(ROWS+""" AND i.run_id IS NULL AND i.status!='removed'
            ORDER BY c.created_at,i.position,i.id""").fetchall()
        pending=[{'kind':'item','batch_id':row['batch_id'],'status':row['status'],'reason':row['reason'],
            'collection_only':True,'product_id':public_product_id(row)}
            | item_state(self.store,row,positions) for row in submissions]
        for item in pending:item['chain_state'] = chain_state(item)
        submitted={row['id'] for row in submissions}
        collection_checks = []
        for row in self.service.pending():
            if row['kind']=='run' or row.get('item_id') in submitted:continue
            keys = ('kind','item_id','batch_id','run_id','status','reason')
            public = {key:row.get(key) for key in keys}
            if row.get('item_id'):
                item = self.store.db.execute('''SELECT i.data,b.request,b.created_at,c.status AS check_status,c.lease_until
                    FROM batch_items i JOIN batches b ON b.id=i.batch_id LEFT JOIN link_checks c ON c.item_id=i.id
                    WHERE i.id=?''', (row['item_id'],)).fetchone()
                config = json.loads(item['request'])['config']
                if self.real_only and config.get('execution')=='mock':continue
                if config.get('collection_only'):
                    from .workbench_verification import account_key, status
                    options = config['platform_options']
                    resource = account_key(options)
                    risk = self.service.scheduler.account_risk(resource, options)
                    pause = self.store.db.execute('SELECT reason FROM resource_pauses WHERE resource=?',(resource,)).fetchone()
                    pause_reason = risk.get('reason') if risk.get('status')=='paused' else pause[0] if pause else None
                    if pause_reason and (row['status']=='validating' or row['reason'] in PLATFORM_ACCOUNT_PAUSES):
                        public['reason'] = pause_reason
                        if risk.get('status')=='paused' and risk.get('restricted_until'):
                            public['restricted_until']=risk['restricted_until']
                    public.update(collection_only=True, product_id=json.loads(item['data'] or '{}').get('product_id'),
                        verification=status(self.store, options, row['item_id']),
                        checking=item['check_status']=='running' and (item['lease_until'] or 0)>time.time())
                    manual = (row['reason'] in {'login','captcha'} and public['reason']==row['reason']
                        and not self.store.db.execute('SELECT 1 FROM collection_holds WHERE resource=?',(resource,)).fetchone())
                    collection_checks.append((item['created_at'],resource,manual,public))
                    continue
            elif (self.real_only or collection_focus) and row.get('run_id') not in job_ids:continue
            pending.append(public)
        prompted = set()
        for _,resource,manual,public in sorted(collection_checks,key=lambda row:(row[0],row[3]['item_id'])):
            public['manual_verification'] = bool(manual and resource not in prompted)
            if public['manual_verification']:prompted.add(resource)
            pending.append(public)
        summaries = [self.job_summary(job, collection_focus=collection_focus) for job in jobs]
        # 蒸馏任务并入其采集任务那一行展示整条链路，避免同一商品集出现两条任务。
        summaries = [row for row in summaries if not row.get('source_run')]
        if collection_focus:
            # Once handed over, progress and accepted Skills live on the pipeline cards.
            # Keep the original item accessible when its user actions are needed.
            summaries = [row for row in summaries if not (row.get('distill') or {}).get('stage_owner')
                         or row.get('can_redistill') or row['distill']['status']=='waiting_input']
        result = {'cursor':self.service.cursor(), 'jobs':summaries, 'pending':pending}
        return result | {'skill_run_ids':visible_effects} if collection_focus else result

    def job(self, ident):
        job = next((job for job in self.jobs() if job["id"] == ident), None)
        if job is None:
            raise ServiceError(404, "找不到这条任务")
        return job

    def collection(self, job, include_images=False):
        ident, config, request = job["id"], job["config"], job["request"]
        job_root = self.store.root / "jobs" / ident
        from .collection_recovery import attempt_options
        directory = Path(attempt_options(self.store, ident, job_root/'assets')['asset_directory']).resolve()
        registered = self.store.records(ident, "products")
        registered_ids = {item["id"] for item in registered}
        learning_inputs = {row["product_id"]:row for row in self.store.records(ident, "visual_inputs")}
        full_set = bool(config.get("collect_full_reference_set"))
        target = config.get("reference_count", 0) + 1 if "reference_count" in config and not request.get("skill_artifact") else None
        products = {row["id"]:row for row in registered}
        candidate_receipts = []
        frozen = self.store.get(ident, "reference_sets", "complete") or {}
        bounded = directory.is_relative_to(job_root)
        if full_set and not frozen and bounded:
            from .platforms import registry
            options = config.get("platform_options", {}) | {"seed_url":request.get("seed", ""), "asset_directory":str(directory)}
            platform = options.get("platform", registry.LEGACY)
            state = read_checkpoint(directory / "reference-set-progress.json", directory)
            seed = read_checkpoint(directory / ".reference-set-seed.json", directory).get("product")
            candidate_receipts = state.get("products", [])
            if platform != registry.LEGACY:
                progress = read_checkpoint(registry.discovery_path(platform, options), directory)
                candidate_receipts = [r['product'] for r in progress.get('products', []) if r.get('product')]
            elif seed:
                candidate_receipts = [seed, *candidate_receipts]
                try:
                    discovered = read_checkpoint(registry.discovery_path(platform, options), directory)
                except (AgentError, ValueError, TypeError):
                    discovered = {}
                rejected = {row.get("id") for row in discovered.get("rejected", [])}
                candidate_receipts += [row["product"] for row in discovered.get("verified", []) if row.get("product") and row.get("id") not in rejected]
        for row in candidate_receipts:
            products.setdefault(row["id"], row)

        def public_image(row):
            path = Path(row["path"]).resolve()
            sha = row["sha256"]
            if not re.fullmatch(r"[0-9a-f]{64}", sha) or not path.is_relative_to(directory) or path.suffix != ".png" or not path.is_file():
                return None
            return {"url":f"/v1/workbench/captures/{quote(ident, safe='')}/{sha}", "sha256":sha, "role":row.get("role")}

        ordered = [products[product_id] for product_id in frozen.get("product_ids", []) if product_id in products]
        if not ordered:
            ordered = sorted(products.values(), key=lambda item: item["id"] != "seed")
        rows = []
        for product in ordered:
            # Live checkpoint candidates must have a finalized capture receipt.
            asset = Path(product["asset"])
            receipt = read_checkpoint(asset.with_suffix(".source.json"), directory) if bounded else {}
            bound = receipt.get("asset_sha256") == product["sha256"] and receipt.get("source_url") == product["source_url"]
            if product["id"] not in registered_ids and (not bound or receipt.get("collection_status") != "complete"):
                continue
            gallery = receipt.get("gallery", []) if bound else []
            images = [asset for item in gallery if (asset := public_image(item))]
            gallery_kind = "capture"
            learning = learning_inputs.get(product["id"], {})
            if not images:
                gallery_kind = "learning"
                root = job_root / "learning-inputs" / product["id"]
                for image in learning.get("images", []):
                    for filename, hash_key in (("full_preview", "full_preview_sha256"), ("preview", "preview_sha256")):
                        if filename in image and (path := (root / image[filename]).resolve()).is_relative_to(job_root) and path.is_file():
                            sha = image[hash_key]
                            images.append({"url":artifact_url(ident, sha), "sha256":sha, "role":image.get("role")})
                            break
            if not images and product["id"] in registered_ids:
                primary = asset.resolve()
                allowed = (job_root, self.store.root / "intake" / "assets")
                if primary.is_file() and any(primary.is_relative_to(root) for root in allowed):
                    gallery_kind = "primary"
                    images = [{"url":artifact_url(ident, product["sha256"]), "sha256":product["sha256"], "role":"main"}]
            cover = None
            if images:
                cover = next((item["url"] for item in images if item["role"] == "main"), images[0]["url"])
            coverage = (learning.get("coverage") or {}).get("collected_images")
            public_id=product['id']
            if config.get('platform_options',{}).get('workbench_live') and bound and receipt.get('product_id'):
                public_id=receipt.get('platform',LEGACY)+':'+receipt['product_id']
            source_url = product.get("source_url") or ""
            rows.append({"id":public_id,"title":receipt.get("title") if bound else None,"category":product["category"],
                         "source_url":source_url if re.match(r"https?://", source_url) else None,
                         "image_count":len(gallery) if bound else coverage, "cover":cover,
                         "order_basis":receipt.get("order_basis") if bound else None,
                         "source_kind":receipt.get("source_kind","automatic") if bound else None,
                         "gallery_kind":gallery_kind} | ({"images":images} if include_images else {}))

        current = None
        active_capture = self.store.db.execute("""
            SELECT started_at FROM node_runs WHERE job=? AND node_key='collect_set' AND status='running'
            ORDER BY attempt DESC LIMIT 1
        """, (ident,)).fetchone()
        if active_capture and job["status"] == "running" and directory.is_relative_to(self.store.root / "jobs" / ident):
            candidates = []
            for path in directory.glob("*.source.json"):
                try:
                    updated = path.stat().st_mtime
                    if updated < active_capture[0] or not re.fullmatch(r"[0-9]+\.source\.json", path.name):
                        continue
                except FileNotFoundError:
                    continue
                source = read_checkpoint(path, directory)
                if source.get("collection_status") == "partial":
                    candidates.append((updated, source))
            if candidates:
                _, source = max(candidates, key=lambda item: item[0])
                current = {"title":source.get("title") or source.get("category"), "image_count":len(source.get("gallery", []))}
        counts = [row["image_count"] for row in rows]
        return {"target":target,"products":rows,"insufficient":bool(config.get("platform_options",{}).get("workbench_live") and frozen and len(rows)<target),"image_count":sum(counts) if counts and None not in counts else None,"current":current}

    def capture_image(self, ident, sha):
        if (not re.fullmatch(r"[0-9a-f]{64}", sha) or
                not self.store.db.execute("SELECT 1 FROM jobs WHERE id=?", (ident,)).fetchone()):
            raise ServiceError(404, "找不到这张图片")
        from .collection_recovery import attempt_options
        base = self.store.root / 'jobs' / ident
        root = Path(attempt_options(self.store, ident, base/'assets')['asset_directory'])
        if root.resolve() != root or not root.is_relative_to(base):
            raise ServiceError(404, "找不到这张图片")
        for path in root.glob("*.source.json"):
            if not re.fullmatch(r"[0-9]+\.source\.json", path.name):
                continue
            receipt = read_checkpoint(path, root)
            for row in receipt.get("gallery", []):
                if row.get("sha256") != sha:
                    continue
                asset = Path(row["path"]).resolve()
                if asset.is_relative_to(root) and asset.is_file() and asset.suffix == ".png" and file_hash(asset) == sha:
                    return asset
        raise ServiceError(404, "采集图片已移除或与采集记录不符")

    def detail(self, ident, include_images=False, *, collection_focus=False):
        job = self.job(ident)
        public = self.job_summary(job, effect_details=True, collection_focus=collection_focus)
        if public.get('library_generation'):
            if public['status']=='waiting_input' and public['reason'] in {'model_budget_exceeded','model_call_overrun'}:
                if overrun:=self.call_overrun(ident):public['call_overrun']=overrun
                elif public['reason']=='model_budget_exceeded':public['token_gate']=self.token_gate(ident)
        if item:=public.get('item_id'):
            from .collection_handoff import auto_config, EFFECT
            from .workbench_collection import CONTROL
            from .workbench_effects import effect_snapshot
            public['can_start_distill'] = bool(job['status']=='completed' and not public.get('distill')
                and not (job['config'].get('platform_options') or {}).get('visual_pipeline')
                and self.store.get(ident,'reference_sets','complete'))
            from .workbench_collection import row_for,operation_history
            public['operations']=operation_history(self.store,row_for(self.store,item))
            public['attempts']=self.attempts(item)
            if not collection_focus:
                public['effect_history']=[view for effect in self.store.get(item,CONTROL,'effect_history',[])
                    if (view:=effect_snapshot(self.store,item,effect,include_versions=True))]
            if public.get('effect'):
                public['effect']=effect_snapshot(self.store,item,self.store.get(item,CONTROL,EFFECT),include_versions=True)
            if public.get('can_generate') and (config:=auto_config(self.store.root)):
                public['effect_limits']={'image_calls':config.limits.image_calls,'tokens':config.total_token_limit}
        source = public.get("source_run")
        # 蒸馏任务沿用采集任务冻结的商品集，素材面板展示那份采集结果。
        collection = self.collection(self.job(source) if source else job, include_images)
        # 尚未启动的运行（如等待启动确认）也展示完整六节点。
        phases = self.chain(job, public, collection)
        artifacts = self.service.artifacts(ident)
        skills = self.skills([job], include_reused=True)
        distill = (public.get("distill") or {}).get("run_id")
        stage = (public.get('distill') or {}).get('stage_owner')
        if stage:
            active = public['distill']
            state = active['status']
            label = '蒸馏' if stage=='distill' else '验收'
            if public.get('can_redistill'):label+='未通过'
            elif active['pipeline_state']=='skill_accepted':label+='已通过'
            else:label+= {'queued':'排队中','running':'中','waiting_input':'已暂停'}.get(state,'已结束')
            phases['learn' if stage=='distill' else 'review'] = {'state':state,'reason':active['reason'],'label':label}
            if stage=='acceptance':phases['learn'] = {'state':'succeeded','label':'已蒸馏','reason':None}
        elif distill:
            # 采集任务这一行代表整条链路：后续节点与产物取自其蒸馏任务。
            linked = self.job(distill)
            linked_phases = self.chain(linked, self.job_summary(linked), collection)
            phases |= {key:linked_phases[key] for key in ("learn", "generate", "review")}
            artifacts = self.service.artifacts(distill)
            skills = self.skills([linked], include_reused=True)
            effect = public.get("effect")
            if effect:
                # 参考效果图由独立的复用运行产出；最终人工确认就是它的套图审核。
                try:
                    made = self.job(effect["run_id"])
                except ServiceError:
                    made = None
                if made:
                    made_phases = self.chain(made, self.job_summary(made), collection)
                    phases |= {key:made_phases[key] for key in ("generate", "review")}
                    artifacts = artifacts + self.service.artifacts(made["id"])
                else:
                    phases["generate"] = {"state":"queued", "reason":None, "label":"排队出图"}
                if effect["status"] == "completed":
                    phases["review"] = ({"state":"succeeded", "reason":None, "label":"已完成"} if effect["verdict"] == "approve"
                        else {"state":"failed", "reason":"image_set_rejected", "label":"已拒绝，可重新生成"})
            elif public.get("can_generate"):
                phases["generate"] = {"state":"waiting_input", "reason":"effect_pending", "label":"待生成效果图"}
                phases["review"] = {"state":"generated", "reason":None, "label":"Skill 已通过审核"}
        if collection_focus:
            phases.pop('generate', None)
            review_status = (public.get('skill_review') or {}).get('status')
            if review_status=='approved':
                phases['review'] = {'state':'succeeded', 'label':'已通过'}
            elif review_status=='pending':
                phases['review'] = {'state':'waiting_input', 'reason':'learning_review', 'label':'待审核'}
        images = [row for row in artifacts if row["kind"] in {"target", "image"}]
        delivery = next((row for row in reversed(artifacts) if row["kind"] == "image_set_delivery"), None)
        collection_recovery = {}
        if public['collection_only'] and public['status'] in {'waiting_input','failed'}:
            run = self.service.scheduler.run(ident)
            item = self.store.db.execute("SELECT id FROM batch_items WHERE run_id=? AND status='grouped'", (ident,)).fetchone()
            actions = self.service.scheduler.collection_recovery_actions(run)
            if item and actions:
                from .workbench_verification import account_key, status
                options = run['config']['platform_options']
                risk = self.service.scheduler.account_risk(account_key(options), options)
                reason = risk.get('reason') if risk.get('status')=='paused' else run['reason']
                collection_recovery = {'collection_recovery':{'item':item[0], 'actions':actions,
                    'manual_verification':reason in {'login','captcha'},
                    'restricted_until':risk.get('restricted_until') if risk.get('status')=='paused' else None,
                    'verification':status(self.store, options, item[0])}}
        return public | {"collection":collection,"phases":phases,"images":images,"skills":skills,
                         "reused":bool(job["request"].get("skill_artifact")), "delivery":delivery} | collection_recovery

    def graph_phases(self, job, public, collection):
        """每个业务节点取最近一次图节点的状态，并统计已完成的参考蒸馏轮次。"""
        ident = job["id"]
        recent, rounds = {}, set()
        for node in nodes(self.store, ident, job["config"]):
            if node["status"] == "succeeded" and re.fullmatch(r"round-\d+/reference", node["node_key"]):
                rounds.add(node["node_key"])
            phase = phase_for(node)
            if phase and node["status"] not in {"pending", "skipped"}:
                time = node["started_at"] or 0
                if phase not in recent or time >= recent[phase][0]:
                    recent[phase] = (time, {"state":node["status"],"reason":node["reason"],
                                           "name":node["node_key"].rsplit("/", 1)[-1],"started_at":node["started_at"]})
        phases = {phase:item[1] for phase,item in recent.items()}
        if collection["target"] and len(collection["products"]) >= collection["target"]:
            phases["capture"] = {"state":"succeeded","reason":None,"name":"collect"}
        elif phases.get("capture", {}).get("state") == "succeeded":
            phases["capture"]["state"] = "partial"
        if public["active_phase"] == "capture" and len(collection["products"]) < (collection["target"] or 1):
            phases["capture"] = {"state":"running","reason":None,"name":"collect"}
        if job["reason"] in CAPTURE_REASONS and (phases.get("capture", {}).get("state") != "succeeded"):
            phases["capture"] = {"state":"waiting_input","reason":job["reason"],"name":"collect"}
        elif job["reason"] == "image_pending":
            phases["generate"] = {"state":"waiting_input","reason":"image_pending","name":"generate"}
        return phases, len(rounds)

    def chain(self, job, public, collection):
        """六个业务节点：任务准备 → 链接校验 → 素材采集 → 风格蒸馏 → 参考效果图 → Skill 产出与人工确认。

        每个节点带一个简短的中文状态 ``label``；“已完成”只在最终人工确认后出现。
        """
        from .collection_handoff import FROZEN_ADAPTER
        config, status, reason = job["config"], job["status"], job["reason"]
        graph, rounds = self.graph_phases(job, public, collection)
        done = status == "completed"
        reused = bool(job["request"].get("skill_artifact") or public.get('library_generation'))

        def step(phase, labels):
            state = phase["state"]
            group = "running" if state in {"running", "retrying"} else "waiting" if state in WAITING else state
            return {"reason":None} | phase | {"label":labels.get(group)}

        def fixed(state, label, why=None):
            return {"state":state, "reason":why, "label":label}

        chain = {}
        # ① 任务准备：请求已通过预检才会建出运行；图节点 prepare 运行时显示“准备中”。
        prepare = graph.get("prepare")
        chain["prepare"] = step(prepare, {"running":"准备中", "waiting":"信息不完整", "failed":"信息不完整",
                                          "succeeded":"已完成"}) if prepare else fixed("succeeded", "已完成")
        # ② 链接校验：运行只会在 Worker 校验通过后创建。
        chain["validate"] = fixed("succeeded", "已通过")
        # ③ 素材采集
        products, target = len(collection["products"]), collection["target"]
        count = f"{products}/{target}" if target else str(products)
        capture = graph.get("capture")
        if public.get('library_generation'):
            chain["capture"] = fixed("skipped", "沿用已有 Skill")
        elif config.get("platform_adapter") == FROZEN_ADAPTER:
            total = config.get("reference_count", 0) + 1
            chain["capture"] = fixed("succeeded", f"沿用已采集 {total}/{total}")
        elif reused:
            chain["capture"] = fixed("skipped", "沿用已有 Skill")
        elif capture:
            chain["capture"] = step(capture, {"running":"采集中 " + count, "waiting":"采集受阻", "failed":"采集受阻",
                                              "succeeded":"已采集 " + count, "partial":"已采集 " + count})
        elif target and products >= target:
            chain["capture"] = fixed("succeeded", "已采集 " + count)
        else:
            chain["capture"] = fixed("running" if graph.get("learn", {}).get("state") == "running" else "pending",
                                     "采集中 " + count if products else "未开始")
        # ④ 风格蒸馏
        total = config.get("reference_count")
        turns = f"{rounds}/{total} 轮" if total else f"{rounds} 轮"
        learn = graph.get("learn")
        if config.get("collection_only"):
            link = public.get("distill")
            if link and link.get("item_status") == "invalid":
                chain["learn"] = fixed("failed", "蒸馏链接无效", link.get("reason"))
            elif link:
                chain["learn"] = fixed("queued", "Worker 校验中")
            elif done:
                chain["learn"] = fixed("waiting_input", "已采集，待蒸馏", "distill_pending")
            else:
                chain["learn"] = fixed("pending", "未开始")
        elif reused:
            chain["learn"] = fixed("skipped", "沿用已有 Skill")
        elif reason == "production_start" and status == "waiting_input":
            chain["learn"] = fixed("waiting_input", "待确认启动", "production_start")
        elif reason == "model_budget_exceeded" and status == "waiting_input" and not (learn or {}).get("state") == "succeeded":
            chain["learn"] = fixed("waiting_input", "已达 token 上限，待授权", reason)
        elif learn:
            chain["learn"] = step(learn, {"running":"蒸馏中 " + turns, "waiting":"待处理", "failed":"待处理",
                                          "succeeded":"已完成 " + turns})
        else:
            chain["learn"] = fixed("pending", "未开始")
        # ⑤ 参考效果图
        outputs = len(self.store.records(job["id"], "image_set_outputs")) or sum(
            row["kind"] == "image" for row in self.service.artifacts(job["id"]))
        from .image_sets import current_plan
        plan = current_plan(self.store, job["id"])
        planned = sum(not slot.get("blocked_reason") for slot in plan["slots"]) if plan else None
        made = f"{outputs}/{planned}" if planned else f"{outputs} 张"
        generate = graph.get("generate")
        if config.get("collection_only"):
            chain["generate"] = fixed("pending", "未开始")
        elif config.get("learning_only"):
            chain["generate"] = fixed("waiting_input" if done else "pending", "待补商品图", "target_input" if done else None)
        elif generate:
            why = generate.get("reason")
            chain["generate"] = step(generate, {
                "running":"出图中 " + made, "failed":"出图失败", "succeeded":"已出 " + made,
                "waiting":"待补商品图" if why in TARGET_REASONS else "已达 token 上限，待授权" if why == "model_budget_exceeded"
                    else f"已出 {made}，待确认追加费用" if why in BUDGET_REASONS
                    else "出图中 " + made if why == "image_pending" else "待处理"})
        else:
            chain["generate"] = fixed("pending", "未开始")
        # ⑥ Skill 产出与人工确认：候选 Skill 打包后仍需最终确认，确认后才是“已完成”。
        review = graph.get("review")
        if done and not config.get("learning_only") and not config.get("collection_only"):
            chain["review"] = fixed("succeeded", "已完成")
        elif done and config.get("learning_only"):
            chain["review"] = fixed("partial", "Skill 已确认，待出图")
        elif review:
            chain["review"] = step(review, {"running":"生成中", "waiting":"待人工确认", "failed":"待处理"})
            if review["state"] == "succeeded":
                chain["review"] |= {"state":"generated", "label":"Skill 已通过审核"}
        else:
            chain["review"] = fixed("pending", "未开始")
        return chain

    def skills(self, jobs=None, include_reused=False):
        cards = []
        seen = set()
        for job in self.jobs() if jobs is None else jobs:
            ident = job["id"]
            runtime = self.store.records(ident, "skill_artifacts")
            if not runtime:
                continue
            reused = self.store.get(ident, "load_receipts", "reused", {})
            approvals = {r["sha256"] for r in self.store.records(ident, "accepted_learning")}
            reviews = {r["snapshot"]["artifact"]["sha256"]:r["status"] for r in self.store.records(ident, "learning_reviews")}
            preferred = {}
            renderer = self.store.job(ident)['request'].get('store_skill_renderer_version',1)
            for kind in SKILL_RECORDS[1:]:
                query = self.store.db.execute("SELECT key,data FROM records WHERE job=? AND kind=? ORDER BY key", (ident,kind))
                for row in query:
                    export=json.loads(row['data'])
                    if kind=='codex_skill_exports' or export.get('renderer_version',1)==renderer:
                        preferred[export.get('source_artifact_sha256',row['key'])]=export
            cover = next((row["cover"] for row in self.collection(job)["products"] if row["cover"]), None)
            for record in sorted(runtime, key=lambda r:r.get("revision", 0), reverse=True):
                sha = record["sha256"]
                inherited = reused.get("sha256") == sha
                if (inherited and not include_reused) or sha in seen:
                    continue
                if self.store.records(ident,'skill_reviews') and not preferred.get(sha,{}).get('accepted'):continue
                seen.add(sha)
                item = preferred.get(sha, record)
                filename = Path(item["archive"]).with_suffix(".zip").name
                status = "approved" if item.get("accepted") or sha in approvals or self.store.get(ident, "accepted_skills", sha) else reviews.get(sha,"generated")
                cards.append({
                    "id":item["sha256"],"source_id":ident,"name":item.get("name") or Path(filename).stem,
                    "brand":job["brand"],"category":job["category"],"version":item.get("version",record.get("revision")),
                    "status":"reused" if inherited else status,"is_mock":record.get("is_mock",job["config"].get("execution") == "mock"),
                    "filename":filename,"download":artifact_url(ident,item["sha256"])+"?layout=directory","cover":cover,"runtime_id":sha,
                })
        if jobs is None:
            for row in self.history.index().get('skills', []):
                cards.append(row | {'filename':Path(row['filename']).with_suffix('.zip').name,
                                    'download':'/v1/workbench/history/'+row['id']+'.zip'})
        return cards

    def skill_runs(self):
        from .workbench_effects import registered_effects
        records = registered_effects(self.store)
        runs = [self.skill_run(job, records[job['id']]) for job in self.jobs() if job['id'] in records]
        return sorted(runs, key=lambda run:(run['effect']['created_at'], run['id']), reverse=True)

    def skill_run_detail(self, ident):
        from .workbench_effects import registered_effects
        record = registered_effects(self.store).get(ident)
        if not record:raise ServiceError(404, '找不到这条 Skill 出图任务。')
        return self.skill_run(self.job(ident), record, detail=True)

    def skill_run(self, job, record, *, detail=False):
        from .workbench_effects import effect_snapshot, REVIEW_REASONS
        ident = job['id']
        item, current, registered = record
        effect = effect_snapshot(self.store, item, registered, include_versions=detail)
        review = None
        if effect['status']=='waiting_input' and effect['reason'] in REVIEW_REASONS and not effect['repairing']:
            review = self.pending_set_review(ident, include_comparison=detail)
        result = {'id':ident, 'brand':job['brand'], 'category':registered['product_info']['category'],
                  'source_id':registered['source_run_id'], 'skill_sha256':registered['skill_sha256'],
                  'status':effect['status'], 'effect':effect, 'final_review':review,
                  'skill_run':True, 'effect_owner':item if current else None, 'main_only':bool(job['config'].get('skill_main_only'))}
        result['chain_state'] = effect_state(result)
        if not detail:
            result['effect'] = {key:effect[key] for key in ('stage','created_at','output_count','progress')}
            result['cover'] = effect['outputs'][0]['url'] if effect['outputs'] else None
            return result
        if current and not result['main_only'] and effect['status']=='waiting_input' and effect['reason'] in {'model_budget_exceeded','model_call_overrun'}:
            if overrun:=self.call_overrun(ident):result['call_overrun']=overrun
            elif effect['reason']=='model_budget_exceeded':result['token_gate']=self.token_gate(ident)
        result['read_only'] = not current
        if effect['reason']=='album_copy_review':result['album_copy']=self.store.get(ident,'album_copy_review','current')
        result['steps'] = self.skill_run_steps(job, result)
        result['delivery'] = next((row for row in reversed(self.service.artifacts(ident)) if row['kind']=='image_set_delivery'), None)
        return result

    def skill_run_steps(self, job, result):
        ident, effect = job['id'], result['effect']
        plans = self.store.records(ident, 'image_set_plans')
        batches = {row.get('batch') for row in plans}
        reviews = self.store.records(ident, 'image_set_reviews')
        gallery = [row for row in reviews if row['snapshot'].get('batch')]
        final = [row for row in reviews if not row['snapshot'].get('batch')]
        continued = any((self.store.get(ident, 'image_set_verdicts', row['id'], {}).get('decision') or {}).get('action')=='continue'
                        for row in gallery)
        prepared = bool(self.store.get(ident, 'load_receipts', 'reused') or plans or effect['outputs'])
        split = bool(batches- {None}) or (not batches and bool(job['config'].get('image_set_batches')))
        steps = [('prepare','准备商品和 Skill',prepared)]
        if split:
            steps += [('gallery','生成主图',bool(gallery)), ('gallery-review','审核主图',continued or effect['verdict']=='approve')]
            if gallery and effect['verdict']=='approve' and not continued:
                return [{'key':key,'label':label,'state':'done'} for key,label,_ in steps]
            steps += [('detail','生成详情图',bool(final)), ('review','审核整组',effect['verdict']=='approve')]
        else:
            subject = '主图' if result['main_only'] else '效果图'
            steps += [('render','生成'+subject,bool(final) or effect['status']=='completed'), ('review','审核'+subject,effect['verdict']=='approve')]
        current = next((key for key,_,done in steps if not done), None)
        if result['chain_state']=='effect_changes':
            current = 'detail' if continued else 'gallery' if split else 'render'
        return [{'key':key,'label':label,'state':('failed' if result['chain_state'] in {'effect_rejected','effect_failed'} else
                'waiting' if effect['status']=='waiting_input' and effect['reason']!='image_pending' else 'active') if key==current else
                'done' if done else 'pending'} for key,label,done in steps]

    def albums(self):
        albums = list(self.history.index().get('albums', []))
        jobs=self.jobs()
        by_id={job['id']:job for job in jobs}
        generated={}
        for job in jobs:
            if job['config'].get('execution') != 'custom':continue
            ident=job['id']
            title=job['brand'] or ident
            owner=self.handoff(ident,job['config'])
            images=[row for row in self.service.artifacts(ident) if row['kind']=='image']
            source=owner.get('source_run') if owner.get('effect_of') else ident
            if images and source in by_id:
                if source not in generated:
                    parent=by_id[source]
                    seed=self.collection(parent)['products'] if source!=ident else []
                    name=(seed[0].get('title') if seed else None) or parent['brand'] or source
                    generated[source]={'id':'generated-'+source,'title':name,'kind':'generated','source':source,'groups':[]}
                group={'title':'生成效果图' if source==ident else '出图任务 '+ident,
                       'images':[row|{'caption':f'效果图 {i}'} for i,row in enumerate(images,1)]}
                generated[source]['groups'].append(group)
            if owner.get('source_run'):continue
            capture=self.collection(job,include_images=True)
            groups=[{'title':p['title'] or p['id'],'source_url':p['source_url'],'images':[image|{'caption':p['title'] or p['id']}
                for image in p['images']]} for p in capture['products'] if p['images']]
            if groups:albums.append({'id':'capture-'+ident,'title':title,'kind':'capture','source':ident,'groups':groups})
        albums.extend(generated.values())
        return albums

    def skill_text(self, ident, sha, selected="SKILL.md"):
        archived = next((card for card in self.history.index().get('skills', [])
            if card['source_id']==ident and card['id']==sha), None)
        card = archived or next((card for card in self.skills([self.job(ident)], include_reused=True) if card["id"] == sha), None)
        if not card:
            raise ServiceError(404, "找不到这个 Skill")
        try:
            archive = self.history.file(sha+'.zip') if archived else self.service.artifact(ident, sha)
            from .skill_directory import preview
            return {"skill":card, **preview(archive, selected)}
        except (AgentError, zipfile.BadZipFile, UnicodeError, OSError) as error:
            raise ServiceError(422, "Skill 文件暂不可预览") from error
