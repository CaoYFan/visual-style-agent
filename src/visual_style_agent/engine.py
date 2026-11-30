from __future__ import annotations

from .platforms import registry
import sqlite3
import json
import uuid
from pathlib import Path

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt
from PIL import Image

from .adapters import MockPlatform, Tools
from .domain import AgentConfig, AgentError, Cancelled, InjectedCrash, LeaseLost, NeedsInput, Product, ProductUnavailable
from .pi_runtime import PiRuntime
from .review import build_review, deliver, validate_decision
from .relay_images import operation_view
from .skills import load_skill, package_skill, validate_style
from .storage import Store, atomic_write, canonical, digest, file_hash, run_lock, single_task_lock, write_json
from .validation import validate_comparison, validate_evaluation, validate_observation


class Agent:
    def __init__(self, root: Path, project: Path | None = None):
        self.root=root.resolve()
        self.project=(project or Path(__file__).resolve().parents[2]).resolve()
        self.store=Store(self.root)

    def close(self):
        self.store.close()

    def collection_design(self,job: str,manifest: Path,output: Path,*,batch_size=4,analysis_id=None):
        """Analyze frozen albums under the original job's lock, ledger and cancellation."""
        from .collection_design import export_collections
        from .collection_refinement import build_collection
        from .frozen_platform import FrozenPlatform
        if self._managed(job):raise AgentError('Use the learning workflow for managed collection analysis')
        with self._lock(job):
            info=self.store.job(job)
            if info['status'] in {'running','cancelled'}:raise AgentError('Collection analysis requires an idle, uncancelled job')
            config=AgentConfig.model_validate(info['config'])
            platform=FrozenPlatform({'reference_manifest':str(manifest)})
            known={r['source_url'] for r in self.store.records(job,'products')}
            if not known or any(p['source_url'] not in known for p in platform.products):
                raise AgentError('Collection analysis must use products already bound to this job')
            tools=Tools(self.store,job,config);pi=PiRuntime(self.store,job,config,self.project,tools)
            designs=[]
            try:
                for product in platform.products:
                    product=platform.collect(product['id'])
                    designs.append(build_collection(self.store,job,product,pi.run,batch_size=batch_size,analysis_id=analysis_id))
                    export_collections(designs,output)
                return export_collections(designs,output)
            finally:pi.close()

    def review_collections(self,job: str,review: dict,output: Path):
        from .collection_design import apply_collection_review,export_collections
        if self._managed(job):raise AgentError('Collection review requires the managed workflow review route')
        with self._lock(job):
            if self.store.job(job)['status']=='running':raise AgentError('Wait for the active executor before reviewing')
            return export_collections(apply_collection_review(self.store,job,review),output)

    def adapt_image_set(self,job: str,instruction: str):
        from .image_sets import request_front_adaptation
        if self._managed(job):raise AgentError('Image-set adaptation currently requires the standalone Python entry')
        with self._lock(job):
            if self.store.job(job)['status'] in {'running','cancelled','completed'}:raise AgentError('Adapt an idle, unfinished image set')
            return request_front_adaptation(self.store,job,instruction)

    def export_image_set(self,job: str):
        from .image_sets import export_set
        with self._lock(job):
            if self.store.job(job)['status']=='running':raise AgentError('Wait for image-set checks before exporting')
            return export_set(self.store,job)

    def prepare_image_set_adaptation(self,job: str):
        from .image_sets import prepare_adaptation_forecast
        with self._lock(job):
            info=self.store.job(job)
            if info['status']=='running':raise AgentError('Prepare adaptation costs at an idle checkpoint')
            return prepare_adaptation_forecast(self.store,job,AgentConfig.model_validate(info['config']))

    def review_retry_rate(self,job: str,stage: str,reason: str,operator: str,*,correction_stage: str | None=None):
        from .learning_optimization import review_retry_rate
        with self._lock(job):return review_retry_rate(self.store,job,stage,reason=reason,operator=operator,correction_stage=correction_stage)

    def authorize_missing_quality_checks(self,job: str,reason: str,operator: str):
        from .learning_optimization import authorize_missing_checks
        with self._lock(job):return authorize_missing_checks(self.store,job,reason=reason,operator=operator)

    def _managed(self, job: str):
        return bool(self.store.db.execute("SELECT 1 FROM runs WHERE id=?",(job,)).fetchone())

    def _lock(self, job: str):
        return run_lock(self.root,job) if self._managed(job) else single_task_lock(self.root,reentrant=False)

    def _enqueue(self, job: str, kind: str, payload: dict):
        from .scheduler import Scheduler
        scheduler=Scheduler(self.root)
        try:return scheduler.enqueue(job,kind,payload)
        finally:scheduler.close()

    def _command_applied(self, job: str, kind: str):
        row=self.store.db.execute("SELECT command FROM runs WHERE id=?",(job,)).fetchone()
        if row and row[0]:
            command=json.loads(row[0])
            if command["kind"]==kind:
                command["applied"]=True
                self.store.db.execute("UPDATE runs SET command=? WHERE id=?",(canonical(command),job))

    def create(self, config: AgentConfig, seed: str="mock://catalog/seed", mode: str="product_art",
               target: str | None=None, brief: str="", demo_target: bool=False, job_id: str | None=None,
               skill_archive: str | None=None, skill_hash: str | None=None,
               managed: bool=False, request_extra: dict | None=None):
        if config.collection_only:raise AgentError('Use the collection queue to create a collection-only task')
        if config.execution=='custom' and config.learning_only and config.learning_images and config.text_model and config.learning_compilation_version is None:
            config=config.model_copy(update={'learning_compilation_version':1})
        if mode not in {"product_art","detail_page","concept_design"}:
            raise AgentError("Unsupported task mode")
        if mode=="detail_page" and config.execution!="mock":
            raise AgentError("Real detail_page execution requires module templates and confirmed parameters; not implemented")
        if target:
            with Image.open(Path(target)) as image:
                image.verify()
        if demo_target and config.execution!="mock":
            raise AgentError("demo_target is mock-only")
        if config.production_workflow_version==2 and (config.learning_only==bool(target) or not (config.learning_only or config.image_set_version)):
            raise AgentError('v2 requires frozen learning-only or target image-set inputs')
        if config.execution=="custom":
            modules=[p.provider_module for p in (config.text_model,config.vision_model) if p] or [config.provider_module]
            if any(not Path(module).is_file() for module in modules):raise AgentError("Configured provider module is not a file")
        runner=(self.project/config.pi_runner).resolve()
        if not runner.is_file():
            raise AgentError("Missing pi runner")
        artifact=None
        if skill_archive:
            if not skill_hash:
                raise AgentError("Reusing a skill requires its fixed SHA-256")
            artifact={"archive":str(Path(skill_archive).resolve()),"sha256":skill_hash}
            owners=self.store.db.execute("SELECT job FROM records WHERE kind='skill_artifacts' AND key=?",(skill_hash,)).fetchall()
            if owners and any(self.store.records(row['job'],'skill_reviews') for row in owners):
                if not any(self.store.get(row['job'],'accepted_learning',skill_hash) for row in owners):
                    raise AgentError('该 Skill 尚未通过人工审核')
            loaded=load_skill(artifact)
            if loaded["is_mock"]!=(config.execution=="mock"):
                raise AgentError("Reused skill provenance does not match execution mode")
            if not loaded["learning_evidence"]:
                raise AgentError("Legacy skill has no complete learning evidence; rebuild it before reuse")
            artifact.update(revision=loaded["revision"],is_mock=loaded["is_mock"])
        job_id=job_id or uuid.uuid4().hex[:12]
        if not job_id.replace("-", "").isalnum():
            raise AgentError("Invalid job id")
        if not managed and self._managed(job_id):raise AgentError("Job ID is reserved for a queued run")
        if managed and not self._managed(job_id):raise AgentError("Managed execution requires a persistent queue run")
        with (run_lock(self.root,job_id) if managed else single_task_lock(self.root,reentrant=False)):
            request={"seed":seed,"mode":mode,"target":None,"brief":brief,"workflow_version":4}
            if request_extra:request.update(request_extra)
            if config.production_workflow_version==2:
                from .codex_skill import STORE_SKILL_RENDERER_VERSION
                request['store_skill_renderer_version']=STORE_SKILL_RENDERER_VERSION
            if config.production_workflow_version==2 and config.collect_full_reference_set and registry.for_adapter(config.platform_adapter):
                request['shared_collection_session']=True
            from .model_budget import ModelLedger
            ModelLedger(self.store).validate_parent(request.get('budget_parent'),config)
            if artifact:
                destination=self.root/"jobs"/job_id/"skills"/artifact["sha256"]/"visual-style.zip"
                atomic_write(destination,Path(artifact["archive"]).read_bytes())
                from .skill_directory import local_directory
                copied=artifact | {"archive":str(destination)}
                request["skill_artifact"]=copied | local_directory(copied)
            self.store.create(job_id,config.model_dump(),request)
            if config.controlled_production:
                from .model_budget import ModelLedger
                ModelLedger(self.store).attach_round(job_id,request.get('budget_parent'))
            if demo_target:
                if config.execution!="mock":
                    raise AgentError("demo_target is mock-only")
                target=MockPlatform(self.root/"jobs"/job_id/"demo-target").collect("target")["asset"]
            if target:
                self._save_target(job_id,target)
        return job_id

    def _save_target(self, job: str, source: str):
        source=Path(source).resolve()
        with Image.open(source) as image:
            image.verify()
        dest=self.root/"jobs"/job/"inputs"/"target.png"
        from io import BytesIO
        with Image.open(source) as image:
            buf=BytesIO();image.convert("RGB").save(buf,format="PNG")
        frozen=self.store.get(job,'production_selection','current')
        if frozen:
            import hashlib
            if frozen['target_hash']!=hashlib.sha256(buf.getvalue()).hexdigest():raise AgentError('Create a new production run for a different frozen target')
        atomic_write(dest,buf.getvalue())
        info=self.store.job(job)
        request=info["request"] | {"target":str(dest),"target_hash":file_hash(dest)}
        with self.store.db:
            self.store.db.execute("UPDATE jobs SET request=? WHERE id=?",(canonical(request),job))
        return str(dest)

    def _graph(self, job: str, checkpoint, crash_after_round: int | None, hard_crash: bool=False):
        frozen_job=self.store.job(job)
        frozen_config=frozen_job['config']
        album_generation=frozen_job['request'].get('album_generation')
        config=AgentConfig.model_validate({'collection_design_version':None,'learning_refinement_version':None}|frozen_config)
        tools=Tools(self.store,job,config)
        pi=PiRuntime(self.store,job,config,self.project,tools)
        self.pi=pi

        def model(key, task, payload):
            reuse=self.store.get(job,'learning_observation_reuse','current') if task=='observe' else None
            if reuse:
                from .learning_refinement import effective_observations
                product=payload['product']
                loaded=load_skill(reuse['artifact'])
                original=next((r for r in loaded['reference_index'] if r['id']==product['id']),{})
                if original.get('sha256')!=product['sha256']:raise AgentError('复用观察与当前原图不一致')
                obs=next(r for r in effective_observations(loaded['learning_evidence']) if r['product_id']==product['id'])
                if digest(obs)!=reuse['observations'][product['id']]:raise AgentError('观察回执哈希不匹配')
                if config.learning_images:
                    from .learning_inputs import prepare_inputs
                    selected,_=prepare_inputs(self.store,job,product)
                    if selected!=loaded['learning_evidence']['visual_inputs'][product['id']]:raise AgentError('复用观察的选图已变化')
                return obs
            return pi.run(key,task,payload)

        def in_reference_scope(product,origin):
            # The learned style is brand-level; mixing categories is intended so no single category dominates.
            return product['brand']==origin['brand']

        def collect_set(s):
            if not registry.for_adapter(config.platform_adapter) or not hasattr(tools.platform,'collect_reference_set'):
                raise AgentError('Complete reference-set collection requires the registered Tmall adapter')
            self.store.check_cancel(job)
            result=tools.platform.collect_reference_set()
            products=[Product.model_validate(p).model_dump() for p in result['products']]
            if len(products)!=config.reference_count+1 or products[0]['id']!='seed' or len({p['source_url'] for p in products})!=len(products):
                raise AgentError('Collected reference set differs from the frozen seed plus reference count')
            if (len({p['id'] for p in products})!=len(products) or len({p['sha256'] for p in products})!=len(products)
                or any(not in_reference_scope(p,products[0]) for p in products)):
                raise AgentError('Reference set repeats a product/image or leaves the frozen brand/category scope')
            for product in products:
                if product['is_mock']!=(config.execution=='mock') or file_hash(Path(product['asset']))!=product['sha256']:raise AgentError('Collected set provenance changed')
                self.store.put(job,'products',product['id'],product)
            manifest=tools.collection_directory/'reference-set.json'
            self.store.put(job,'reference_sets','complete',{'manifest':str(manifest),'sha256':file_hash(manifest),'product_ids':[p['id'] for p in products]})
            from .learning_forecast import ensure_forecast
            ensure_forecast(self.store,job,config)
            return s

        def seed(s):
            product=tools.collect("seed")
            if config.collection_design_version:
                from .collection_refinement import analyze_collection
                analyze_collection(self.store,job,product,model,version=config.collection_design_version)
            observation=validate_observation(model("seed-observe","observe",{"product":product}),product,self.store.get(job,'visual_inputs',product['id']))
            style=model("seed-initialize","initialize",{"observation":observation})
            style=validate_style(style,[product])
            self.store.put(job,"seed_learning","seed",{"product_id":product["id"],"observation":observation,"style":style})
            return s | {"products":[product],"style":style,"round":0}

        def reuse(s):
            artifact=self.store.job(job)["request"]["skill_artifact"]
            loaded=load_skill(artifact,tools.directory/"loaded"/artifact["sha256"])
            self.store.put(job,'inherited_learning_evidence','current',loaded['learning_evidence'])
            if loaded.get('collections'):
                self.store.put(job,'inherited_collections','current',{'bundle':loaded['collections'],
                    'root':str(tools.directory/'loaded'/artifact['sha256'])})
            products=[]
            for item,image in zip(loaded["reference_index"],loaded["reference_images"],strict=True):
                product={k:v for k,v in item.items() if k!="resource"} | {"asset":image["path"]}
                products.append(product)
                self.store.put(job,"products",product["id"],product)
            self.store.put(job,"skill_artifacts",artifact["sha256"],artifact)
            self.store.put(job,"load_receipts","reused",{"sha256":artifact["sha256"],"source":"archive","is_mock":loaded["is_mock"]})
            for row in loaded.get('presentation_previews',[]):
                self.store.put(job,'presentation_previews',row['sha256'],row|{'path':str(tools.directory/'loaded'/artifact['sha256']/row['resource'])})
            if loaded['learning_evidence'] and loaded['learning_evidence'].get('visual_inputs'):
                for ident,receipt in loaded['learning_evidence']['visual_inputs'].items():
                    rows=[]
                    for row in receipt['images']:
                        item=dict(row)
                        from .learning_inputs import resource_fields
                        for field in resource_fields(row):
                            name=Path(row[field]).name
                            atomic_write(tools.directory/'learning-inputs'/ident/name,(tools.directory/'loaded'/artifact['sha256']/row[field]).read_bytes())
                            item[field]=name
                        rows.append(item)
                    self.store.put(job,'visual_inputs',ident,receipt | {'images':rows})
            return s | {"products":products,"style":loaded["style"],"artifact":artifact,
                        "skill_revision":loaded["revision"],"source_evidence":loaded["learning_evidence"]}

        def reference(s):
            from .frozen_platform import uses_frozen_handoff
            index=s["round"]+1
            replacement=self.store.get(job,'model_text_replacement','current')
            if replacement:
                committed=self.store.db.execute('SELECT data FROM rounds WHERE job=? AND idx=?',(job,index)).fetchone()
                if committed:
                    record=json.loads(committed[0]);product=tools.collect(record['product_id'])
                    if record['input_style_hash']!=digest(s['style']) or not in_reference_scope(product,s['products'][0]):
                        raise AgentError('Committed reference round differs from its frozen input')
                    products=s['products']+[product]
                    return s|{'products':products,'style':validate_style(record['output_style'],products),'round':index}
            plan=self.store.get(job,"round_plans",str(index))
            if not plan:
                self.store.check_cancel(job)
                frozen=uses_frozen_handoff(config) or bool(replacement)
                discovered=tools.platform.discover(s["products"][0])
                all_candidates=discovered if frozen else (self.store.records(job,"supplied_candidates")+discovered)[:config.candidate_limit]
                used={p["id"] for p in s["products"]}
                excluded={r["id"] for r in self.store.records(job,"unavailable")}
                candidates=[];seen=set();rejections=[]
                origin=s["products"][0]
                for candidate in all_candidates:
                    ident=candidate["id"]
                    if ident in used or ident in excluded or ident in seen:
                        rejections.append({"id":ident,"reason":"duplicate_or_unavailable"});continue
                    seen.add(ident)
                    if not in_reference_scope(candidate,origin):
                        rejections.append({"id":ident,"reason":"brand_or_category_mismatch"});continue
                    candidates.append(candidate)
                if not frozen:candidates.sort(key=lambda p:p.get("series")!=origin.get("series"))
                revision=self.store.get(job,"reference_refresh",str(index),{}).get("revision",0)
                plan={"candidates":candidates,"rejections":rejections,"revision":revision}
                if frozen:plan['selection']='frozen_order'
                self.store.put(job,"round_plans",str(index),plan)
            candidates=list(plan["candidates"])
            attempt=0
            while candidates:
                suffix=f"-revision-{plan['revision']}" if plan.get("revision") else ""
                if plan.get('selection')=='frozen_order':
                    choice={'product_id':candidates[0]['id'],'reason':'Follow the frozen collection order',
                            'is_mock':config.execution=='mock'}
                else:choice=model(f"round-{index}-choose-{attempt}{suffix}","choose",{"candidates":candidates})
                candidate=next((p for p in candidates if p["id"]==choice["product_id"]),None)
                if not candidate:
                    raise AgentError("Model selected a product outside allowed candidates")
                try:
                    product=tools.collect(candidate["id"])
                    if not in_reference_scope(product,s['products'][0]):
                        raise ProductUnavailable("Collected product identity is outside scope")
                    if product["sha256"] in {p["sha256"] for p in s["products"]}:
                        raise ProductUnavailable("Reference asset duplicates a learned product asset")
                    break
                except ProductUnavailable as error:
                    self.store.put(job,"unavailable",candidate["id"],{"id":candidate["id"],"reason":str(error)})
                    candidates=[p for p in candidates if p["id"]!=candidate["id"]]
                    attempt+=1
            else:
                raise NeedsInput("needs_evidence","No distinct in-scope references left within candidate budget")
            if config.collection_design_version:
                from .collection_refinement import analyze_collection
                analyze_collection(self.store,job,product,model,version=config.collection_design_version)
            observation=validate_observation(model(f"round-{index}-observe","observe",{"product":product}),product,self.store.get(job,'visual_inputs',product['id']))
            comparison=validate_comparison(model(f"round-{index}-compare","compare",{"style":s["style"],"observation":observation}),product,s["style"])
            products=s["products"]+[product]
            revise_key=f"round-{index}-revise"
            prior=self.store.db.execute("SELECT status FROM stages WHERE job=? AND key=?",(job,revise_key)).fetchone()
            delta_version=config.platform_options.get('reference_rule_delta')
            if (replacement or delta_version==1) and not (prior and prior['status']=='succeeded'):
                from .learning_compilation import compact_frame
                from .learning_refinement import apply_reference_delta
                current={k:v for k,v in observation.items() if k!='presentation'}
                current['presentation']=[compact_frame(f) for f in observation.get('presentation',[])]
                deletion_policy=('保留前面各商品的规则，remove_rules 返回空数组。修改须保留旧证据并引用当前商品。'
                    if delta_version==1 else '仅在本轮证据明确推翻规则时删除，删除理由和修改的证据须指向实际商品。')
                delta=model(revise_key+'-delta','refine_style',{'style':s['style'],
                    'observations':[{'product_id':p['id']} for p in s['products']]+[current],
                    'comparison':comparison,'compilation_contract':{'version':1,'purpose':'round_style_delta',
                    'instruction':'只返回 StyleDelta。依据本轮商品可见证据，最多给出三条真正新增或需要实质改写的规则。'
                    '其余既有规则保持不变，纯证据追加由 Python 完成。没有新规则可返回空数组。'
                    +deletion_policy+
                    '同店素材可跨品类，只提炼画面组织、光影、人物或排版。已采颜色、SKU 和规格不能推出其他款同色同材质。'}})
                style,changes=apply_reference_delta(s['style'],delta,products,comparison)
                self.store.put(job,'reference_delta_applications',revise_key,
                    {'delta_sha256':digest(delta),'style_sha256':digest(style),'changes':changes})
            else:
                style=model(revise_key,"revise",{"style":s["style"],"comparison":comparison,"observation":observation})
            style=validate_style(style,products)
            for rule in style["rules"]:
                if rule["id"] in comparison["supported"] and product["id"] not in rule["evidence"]:
                    raise AgentError("Revised rule omitted its supporting observation")
            record={"index":index,"product_id":product["id"],"observation":observation,
                    "comparison":comparison,"input_style_hash":digest(s["style"]),"output_style":style,
                    "choice":choice,"is_mock":config.execution=="mock"}
            self.store.commit_round(job,index,product["id"],record)
            # Crash AFTER business commit, BEFORE LangGraph checkpoint: replay must be safe.
            marker=f"crash-{index}"
            if crash_after_round==index and not self.store.get(job,"faults",marker):
                self.store.put(job,"faults",marker,{"injected":True})
                if hard_crash:
                    import os
                    os._exit(86)
                raise InjectedCrash(f"Injected crash after committed round {index}")
            return s | {"products":products,"style":style,"round":index}

        store_rules = self.store.job(job)['request'].get('store_skill_renderer_version') == 2
        store_contract = {'store_rule_contract': {
            'version': 2, 'instruction': '每条规则给出 topic，适用图位填 slot_role，子风格或品类限制填 condition。相同条件使用同一名称。'
            '数字区间用同一单位写进 params 和正文（如 primary_font_ratio 与 0.04–0.08）。每个维度提炼 3–5 条有证据的规则。'
            '来源编号、货号、标题和具体配色组合不得写入规则；按目标 SKU 事实保留商品。光影只描述可见成片效果。'
        }} if store_rules else {}

        def prepare_store(style, products, revision):
            from .store_skill_quality import prepare_style
            return prepare_style(self.store,job,style,products,model,revision,
                                 config.store_skill_autofix_rounds,config.learning_optimization)

        def synthesize(s):
            style=model("style-synthesize","synthesize",{"style":s["style"], **store_contract})
            style=validate_style(style,s["products"])
            if store_rules:
                style,_=prepare_store(style,s['products'],s['skill_revision'])
            return s | {"style":style}

        def package(s):
            rev=s["skill_revision"]
            draft=model(f"skill-author-{rev}","author",{"style":s["style"],"feedback":s.get("skill_feedback","")})
            artifact=package_skill(self.store,job,s["style"],draft,rev,s.get("source_evidence"))
            loaded=load_skill(artifact,tools.directory/"loaded"/artifact["sha256"])
            self.store.put(job,"load_receipts",f"skill-{rev}",{"sha256":loaded["sha256"],"file_count":loaded["file_count"],
                           "source":"archive","is_mock":loaded["is_mock"]})
            recovery=self.store.get(job,'model_execution_recovery','current')
            if config.learning_compilation_version==1 or recovery and recovery.get('compact_learning'):
                from .codex_skill import export_codex_skill
                exported=export_codex_skill(artifact,tools.directory/'codex-skills'/artifact['sha256'])
                self.store.put(job,'codex_skill_exports',artifact['sha256'],exported)
            return s | {"artifact":artifact,"style":loaded['style']}

        def task_input(s):
            request=self.store.job(job)["request"]
            target=request.get("target")
            brief=request.get("brief","")
            missing = (request["mode"]!="concept_design" and not target) or (request["mode"]=="concept_design" and not brief.strip())
            if missing:
                reason="design_brief" if request["mode"]=="concept_design" else "target_input"
                supplied=interrupt({"reason":reason,"message":"Provide task input; no generation has been submitted"})
                target=supplied.get("target",target)
                brief=supplied.get("brief",brief)
                if request["mode"]!="concept_design" and not target:
                    raise AgentError("Target image required")
                if request["mode"]=="concept_design" and not brief.strip():
                    raise AgentError("Design brief required")
            if target:
                target_hash=file_hash(Path(target))
                if target_hash!=request.get("target_hash"):
                    raise AgentError("Frozen target image changed")
                if target_hash in {p["sha256"] for p in s["products"]}:
                    raise NeedsInput("target_is_learning_sample","Target image repeats a learning asset; provide an unseen target")
                if config.learning_images or config.require_learning_review:
                    from .skills import repeats_learning_image
                    if repeats_learning_image(s['artifact'],Path(target)):
                        raise NeedsInput('target_is_learning_sample','Target pixels repeat a learned main/gallery/detail/crop image; provide your own unseen product')
            return s | {"target":target,"brief":brief or "Preserve the target product; change background and layout", "mode":request["mode"]}

        def production_input(s):
            if not self.store.get(job,'production_selection','current'):
                interrupt({'reason':'production_selection','skill_hash':s['artifact']['sha256'],'message':'Choose one full-frame template, strategy and approved label replacements'})
            from .controlled import verified_selection
            verified_selection(self.store,job)
            return s

        def learning_review(s):
            from .learning_review import create_review,commit_decision
            row=create_review(self.store,job,s['artifact'])
            receipt={"reason":"learning_review","artifact":s["artifact"],'review_id':row['id'],'hash':row['hash'],"message":"Learning package ready for review; image generation remains disabled"}
            self.store.put(job,"learning_deliveries","current",receipt)
            decision=interrupt(receipt)
            # Generic resume/input is not a learning decision. Only the dedicated human route may commit one.
            if not isinstance(decision,dict) or decision.get('_learning_review')!=row['id']:
                raise NeedsInput('learning_review','Use the learning decision endpoint with the current review hash')
            decision={k:v for k,v in decision.items() if k!='_learning_review'}
            governed=decision['action']=='changes' and self.store.get(job,'learning_release_requests',str(s['skill_revision']+1))
            if governed:
                if self.store.get(job,'learning_release_commands',row['id'])!=decision:
                    raise AgentError('请在 Skill 审核页提交决定')
            else:commit_decision(self.store,job,row,decision)
            return s | {'learning_decision':decision,'learning_review_id':row['id'],'redo_limit_reached':False}

        def learning_changes(s):
            revision=s['skill_revision']+1;feedback=s['learning_decision']['feedback']
            request=self.store.get(job,'learning_release_requests',str(revision))
            release_plan=self.store.get(job,'learning_release_plan',str(revision))
            if request and not release_plan:
                from .skill_revision import resolve_plan
                from .pipeline_collection import freeze_file
                from .review_forecast import finish_learning_work,save_learning_work
                from .pipeline_workers import set_record
                from .pipeline_collection import read_receipt
                from .learning_review import commit_decision
                ident=request.get('review_id',job+'-'+s['learning_review_id'])
                request=request | {'review_id':ident}
                frozen_request=read_receipt(request['receipt']) if request.get('receipt') else request
                allowed=frozen_request['allowed']
                opinion=bool(frozen_request['opinion'].strip())
                save_learning_work(self.store,job,config,request,allowed if opinion else
                                   [i['target'] for i in frozen_request['self_items']],2 if opinion else 0,'before_plan')
                outcome=resolve_plan(model,frozen_request | {'review_id':ident},allowed)
                targets=[p['target'] for p in outcome['plan']]
                save_learning_work(self.store,job,config,request,targets,outcome['planner_calls'],'planned')
                directory=tools.directory/'pipeline'/f"round-{request['round']}"
                if outcome['state']=='plan_unresolved':
                    freeze_file(directory/ident/'unresolved.json',outcome)
                    with self.store.transaction():
                        set_record(self.store,job,'learning_plan_unresolved','pending',{'review_id':ident,'state':outcome['state'],'reason':outcome['reason']})
                        finish_learning_work(self.store,job)
                    return s | {'plan_unresolved':True,'active_refinement_request':None}
                release_plan={k:request[k] for k in ('parent_sha256','feedback_sha256','review_id')}
                release_plan.update(outcome,targets=targets)
                freeze_file(directory/'plan.json',release_plan)
                native=self.store.get(job,'learning_reviews',s['learning_review_id'])
                if native['status']=='pending':commit_decision(self.store,job,native,s['learning_decision'])
                self.store.put(job,'learning_release_plan',str(revision),release_plan)
            if release_plan:feedback='\n'.join(p['target']+' '+p['instruction'] for p in release_plan['plan'])
            evidence=s.get('source_evidence') or {'seed':self.store.get(job,'seed_learning','seed'),'rounds':self.store.rounds(job)}
            from .learning_refinement import effective_observations,revision_evidence,apply_delta
            evidence=revision_evidence(self.store,job,evidence,revision)
            additions=s['learning_decision'].get('new_references',[])
            frozen=self.store.get(job,'learning_refinement_inputs',str(revision))
            identity={'parent':s['artifact']['sha256'],'feedback':feedback,'additions':additions,
                'refresh_observations':s['learning_decision'].get('refresh_observations',False)}
            if frozen:
                if frozen['identity']!=identity:raise AgentError('Refinement input was changed after execution began')
                evidence=frozen['evidence'];initial_products=frozen['products']
            else:
                initial_products=s['products']
                self.store.put(job,'learning_refinement_inputs',str(revision),{'identity':identity,'evidence':evidence,'products':initial_products})
            if additions and not config.learning_refinement_version:raise AgentError('New references require incremental refinement version 1')
            product_map={p['id']:p for p in initial_products}
            order=[evidence['seed']['product_id']]+[r['product_id'] for r in evidence['rounds']]
            products=[product_map[i] for i in order];base_round_count=len(evidence['rounds'])
            if set(additions)&{p['id'] for p in products}:raise AgentError('Refinement repeats an already learned reference')
            if len(products)+len(additions)>config.max_learning_products:raise NeedsInput('needs_evidence','Additional references exceed the frozen learning-product limit')
            from .learning_forecast import extend_revision_work
            if not release_plan:extend_revision_work(self.store,job,config,revision,
                refresh_count=len(products)+len(additions) if s['learning_decision'].get('refresh_observations') else 0,added_products=additions)
            for ident in additions:
                product=tools.collect(ident)
                if (product['brand'],product['category'])!=(products[0]['brand'],products[0]['category']) or product['sha256'] in {p['sha256'] for p in products}:
                    raise AgentError('Refinement reference is outside scope or duplicates an existing product')
                if config.collection_design_version:
                    from .collection_refinement import analyze_collection
                    analyze_collection(self.store,job,product,model,version=config.collection_design_version)
                observation=validate_observation(model(f'learning-add-{revision}-{ident}','observe',{'product':product}),product,self.store.get(job,'visual_inputs',ident))
                previous=evidence['rounds'][-1]['output_style'] if evidence['rounds'] else evidence['seed']['style']
                comparison=validate_comparison(model(f'learning-add-compare-{revision}-{ident}','compare',{'style':previous,'observation':observation}),product,previous)
                baseline=validate_style(model(f'learning-add-revise-{revision}-{ident}','revise',{'style':previous,'comparison':comparison,'observation':observation}),products+[product])
                record={'index':len(evidence['rounds'])+1,'product_id':ident,'observation':observation,'comparison':comparison,
                    'input_style_hash':digest(previous),'output_style':baseline,'choice':{'product_id':ident,'reason':'Explicit refinement reference'},'is_mock':product['is_mock']}
                self.store.commit_round(job,record['index'],ident,record)
                evidence=evidence|{'rounds':evidence['rounds']+[record]};products.append(product)
            observations=effective_observations(evidence)
            refresh_ids={k.removeprefix('观察/') for k in release_plan['targets'] if k.startswith('观察/')} if release_plan else None
            refreshed=bool(refresh_ids) if release_plan else s['learning_decision'].get('refresh_observations',False)
            if refreshed:
                prior_observations={o['product_id']:o for o in observations}
                observations=[]
                for product in products:
                    if refresh_ids is not None and product['id'] not in refresh_ids:
                        observations.append(prior_observations[product['id']])
                        continue
                    observation=model(f'learning-reobserve-{revision}-{product["id"]}','observe',{
                        'product':product,'focus':'design_presentation','feedback':feedback})
                    observations.append(validate_observation(observation,product,self.store.get(job,'visual_inputs',product['id'])))
            if config.learning_refinement_version or release_plan:
                parent=load_skill(s['artifact'])
                if parent['style']!=s['style']:raise AgentError('Refinement parent no longer matches the active checkpoint')
                delta_payload={'style':s['style'],'feedback':feedback,'observations':observations,
                    'collections':[{'product_id':d['product']['id'],'counts':d['counts'],'variants':d.get('variants',[]),
                        'variant_relationships':d.get('variant_relationships')} for d in self.store.records(job,'collection_designs')]}
                patch_receipt=None
                if config.learning_optimization or release_plan:
                    from .learning_quality import feedback_items,apply_patch_once
                    items=feedback_items(feedback,revision)
                    patch=model(f'learning-patch-{revision}','patch_style',delta_payload|{'feedback_items':items})
                    revised,patch_receipt=apply_patch_once(self.store,job,s['style'],patch,products,items)
                    previous={r['id']:r for r in s['style']['rules']};current={r['id']:r for r in revised['rules']}
                    delta={'is_mock':revised['is_mock'],'upsert_rules':[r for i,r in current.items() if previous.get(i)!=r],
                        'remove_rules':[{'id':i,'reason':'Feedback-bound patch','evidence':r['evidence']} for i,r in previous.items() if i not in current],
                        'rationale':'Feedback-bound field patches'}
                else:delta=model(f'learning-delta-{revision}','refine_style',delta_payload)
                style,changes=apply_delta(s['style'],delta,products)
                lineage={'parent_artifact_sha256':s['artifact']['sha256'],'parent_style':s['style'],'parent_style_sha256':digest(s['style']),
                    'base_round_count':base_round_count,'added_products':additions,'scope_products':[p['id'] for p in products],
                    'delta':delta,'output_style':style,'changes':changes,'observations_sha256':digest(observations)}
                if patch_receipt:lineage.update(patch=patch,feedback_items=items,patch_receipt={k:v for k,v in patch_receipt.items() if k!='output'})
            else:
                style=validate_style(model(f'learning-revise-{revision}','synthesize',{'style':s['style'],'feedback':feedback,'observations':observations}),products)
                lineage=None
            if store_rules:
                style, automatic=prepare_store(style,products,revision)
                if lineage and automatic:
                    lineage.update(auto_revisions=automatic,output_style=style)
            if release_plan:
                original={r['id']:r for r in parent['style']['rules']}
                current={r['id']:r for r in style['rules']}
                if any(original.get(k)!=current.get(k) for k in (current.keys()|original.keys())-set(release_plan['targets'])):
                    raise AgentError('keep_integrity：计划外的规则发生变化')
            row={'revision':revision,'feedback':feedback,'refreshed':refreshed,'observations':observations}
            if lineage:row['lineage']=lineage
            self.store.put(job,'learning_revisions',str(revision),row)
            return s | {'plan_unresolved':False,'style':style,'products':products,'skill_revision':revision,'skill_feedback':feedback,'source_evidence':evidence}

        def analyze_target(s):
            if config.controlled_production and s.get('decision',{}).get('action')=='changes':
                from .controlled import verified_selection
                if verified_selection(self.store,job)['hash']==s['run']['controlled_selection']['hash']:
                    interrupt({'reason':'production_selection','skill_hash':s['artifact']['sha256'],'message':'For local label repair, select label_repair and the successful original base stage'})
                    if verified_selection(self.store,job)['hash']==s['run']['controlled_selection']['hash']:raise NeedsInput('production_selection','Submit a revised frozen production selection')
            target_asset={"path":s["target"],"sha256":file_hash(Path(s["target"]))} if s.get("target") else None
            geometry_request=({'geometry_request':'In facts, describe the visible target garment bounding box as a clearly labeled visual estimate in normalized image coordinates (x,y,width,height), excluding hands, shoes and background. This is image framing, not physical sizing. Keep uncertainty explicit. Later set planning adapts upper-body reference layouts to the target lower-body garment.'} if config.image_set_version else {})
            analysis=model(f"generation-{s['review_revision']}-target","analyze_target",
                           {"target_asset":target_asset,"mode":s["mode"],"brief":s["brief"],**geometry_request,
                            **({'read_visible_selling_points':True} if album_generation and album_generation['overlays']['use_detected'] else {})})
            return s | {"target_asset":target_asset,"target_analysis":analysis}

        def set_plan(s):
            from .image_sets import create_main_plan, create_plan
            loaded=load_skill(s['artifact'],tools.directory/'loaded'/s['artifact']['sha256'])
            from PIL import Image
            with Image.open(s['target_asset']['path']) as target_image:target_size=list(target_image.size)
            if album_generation:
                from .skill_albums import album_plan
                from .skill_layers import confirm_detected_copy,detected_copy
                request=album_generation
                analysis=s['target_analysis']
                manual=request['overlays']['selling_points']
                detected=[point for point in detected_copy(analysis.get('visible_selling_points',[]),s['target_asset']['sha256'])
                          if point['text'] not in manual] if request['overlays']['use_detected'] else []
                if detected and request['overlays'].get('review_detected'):
                    preview={'points':detected,'source_sha256':s['target_asset']['sha256'],'album_sha256':request['album_sha256']}
                    preview=preview|{'hash':digest(preview)}
                    self.store.put(job,'album_copy_review','current',preview)
                    decision=interrupt({'reason':'album_copy_review','hash':preview['hash'],'message':'请核对识别到的商品卖点。'})
                    kept,edited=confirm_detected_copy(preview,decision)
                    analysis=analysis|{'visible_selling_points':kept}
                    request=request|{'overlays':request['overlays']|{'selling_points':manual+edited}}
                plan=album_plan(self.store,job,loaded,model,s['target_asset'],analysis,s['brief'],
                                target_size,(config.width,config.height),request,tools.directory/'loaded'/s['artifact']['sha256'])
                return s|{'image_set_plan':plan,'image_set_index':0,'image_set_batch':None}
            if config.skill_main_only:
                plan=create_main_plan(self.store,job,loaded,model,s['target_asset'],s['target_analysis'],s['brief'],target_size,(config.width,config.height))
                return s|{'image_set_plan':plan,'image_set_index':0,'image_set_batch':None}
            batch=None
            if config.image_set_batches:
                from .image_sets import plan_batches
                # Albums without a separate main-image run keep the single whole-set review.
                if plan_batches(loaded):batch=s.get('image_set_batch') or config.image_set_batches[0]
            plan=create_plan(self.store,job,loaded,model,s['target_analysis'],s['brief'],target_geometry={'image_size':target_size},canvas={'width':config.width,'height':config.height},batch=batch)
            start=len(s['image_set_plan']['slots']) if batch and s.get('image_set_plan') else 0
            return s|{'image_set_plan':plan,'image_set_index':start,'image_set_batch':batch}

        def set_select(s):
            slot=s['image_set_plan']['slots'][s['image_set_index']]
            prior=self.store.get(job,'image_set_outputs',slot['id'])
            if prior:
                from .image_sets import verify_run
                if prior['slot']!=slot:raise AgentError('An existing image-set output cannot be rebound to another slot')
                verify_run(self.store,job,self.store.get(job,'generation_runs',prior['run_id']))
            redo=s.get('set_redo',{}).get(slot['id'])
            replacing=redo and prior and prior.get('revision',1)<s['review_revision']
            repair={'previous_run':prior['run_id'],'outputs':prior['outputs'],'issues':[redo,s.get('set_feedback','')],'findings':[]} if replacing else None
            return s|{'current_slot':slot,'skip_completed_slot':bool(prior and not replacing),'attempt':0,'repair_context':repair,'brief':self.store.job(job)['request']['brief']+'\n本图位：'+slot['brief']+'\n明确适配：'+slot['adaptation']}

        def set_advance(s):
            from .image_sets import record_slot
            if not s['current_slot']['blocked_reason'] and not s.get('skip_completed_slot'):
                record_slot(self.store,job,s['current_slot'],s['run'],s['review_revision'] if config.production_workflow_version==2 else None)
            return s|{'image_set_index':s['image_set_index']+1}

        def set_finish(s):
            from .image_sets import finish,adapt_blocked_plan,normalize_front_pocket_plan
            if any(slot['blocked_reason'] for slot in s['image_set_plan']['slots']) and self.store.get(job,'image_set_adaptation_requests','current'):
                loaded=load_skill(s['artifact'])
                plan=adapt_blocked_plan(self.store,job,loaded,s['image_set_plan'],model,s['target_analysis'],s['target_asset'],config)
                plan=normalize_front_pocket_plan(self.store,job,loaded,plan,s['target_analysis'])
                pending=[i for i,slot in enumerate(plan['slots']) if not slot['blocked_reason'] and not self.store.get(job,'image_set_outputs',slot['id'])]
                if pending:return s|{'image_set_plan':plan,'image_set_index':pending[0],'set_continuation':True}
                s=s|{'image_set_plan':plan}
            report=finish(self.store,job,s['image_set_plan'],s['target_asset'],model)
            if config.production_workflow_version==2:return s|{'set_continuation':False,'set_report':report}
            if not report['complete']:raise NeedsInput('image_set_incomplete','Whole-set report contains blocked, missing, or unverified image slots; inspect image_set_reports')
            interrupt({'reason':'image_set_review','report':str(tools.directory/'image-set'/'report.json'),'skill_hash':s['artifact']['sha256'],
                'message':'All planned images passed automated fidelity/style/order checks; human acceptance is still pending'})
            return s|{'set_continuation':False}

        def set_review(s):
            from .image_sets import create_set_review,commit_set_review,export_set
            from .codex_skill import export_store_skill
            skill=export_store_skill(self.store,job,s['artifact'])
            row=create_set_review(self.store,job,s['set_report'],s['review_revision'],s['artifact']['sha256'],skill)
            decision=interrupt({'reason':'image_set_review','review_id':row['id'],'hash':row['hash'],
                'message':'P7 checks are advisory; submit the human verdict for this image set'})
            if not isinstance(decision,dict) or decision.get('_image_set_review')!=row['id']:
                raise NeedsInput('image_set_review','Use the image-set decision endpoint with the current review hash')
            decision={k:v for k,v in decision.items() if k!='_image_set_review'}
            commit_set_review(self.store,job,row,decision)
            if decision['action']=='approve':
                export_set(self.store,job)
            if decision['action']!='changes':return s|{'decision':decision,'set_redo':{}}
            if s['review_revision']>config.max_redo_rounds:return s|{'decision':decision,'set_redo':{},'redo_limit_reached':True}
            return s|{'decision':decision,'set_redo':decision['slots'],'set_feedback':decision.get('feedback',''),
                'review_revision':s['review_revision']+1,'image_set_index':0}

        def batch_review(s):
            # Stop after a non-final album batch; the next batch is planned only after the user continues.
            from .image_sets import BATCHES,BATCH_LABELS,BATCH_REVIEW,create_set_review,commit_set_review,export_set,plan_batches
            from .codex_skill import export_store_skill
            from .image_sets import register_sources
            skill=export_store_skill(self.store,job,s['artifact'])
            loaded=load_skill(s['artifact'],tools.directory/'loaded'/s['artifact']['sha256'])
            batches=plan_batches(loaded)
            register_sources(self.store,job,loaded,tools.directory/'loaded'/s['artifact']['sha256'])
            name=s['image_set_batch'];following=BATCHES[BATCHES.index(name)+1]
            # Frozen in the immutable review; live usage and the forecast are read at decision time.
            info={'name':name,'label':BATCH_LABELS[name],'next':following,'next_label':BATCH_LABELS[following],
                  'occurrences':len(batches[name]),'next_occurrences':len(batches[following])}
            row=create_set_review(self.store,job,s['set_report'],s['review_revision'],s['artifact']['sha256'],skill,batch=info)
            decision=interrupt({'reason':BATCH_REVIEW,'review_id':row['id'],'hash':row['hash'],'batch':name,
                'message':BATCH_LABELS[name]+'已生成，等待确认是否继续'})
            if not isinstance(decision,dict) or decision.get('_image_set_review')!=row['id']:
                raise NeedsInput(BATCH_REVIEW,'Use the image-set decision endpoint with the current batch review hash')
            decision={k:v for k,v in decision.items() if k!='_image_set_review'}
            commit_set_review(self.store,job,row,decision)
            if decision['action']=='continue':return s|{'decision':decision,'set_redo':{},'image_set_batch':following}
            if decision['action']=='approve':
                export_set(self.store,job)
            if decision['action']!='changes':return s|{'decision':decision,'set_redo':{}}
            if s['review_revision']>config.max_redo_rounds:return s|{'decision':decision,'set_redo':{},'redo_limit_reached':True}
            return s|{'decision':decision,'set_redo':decision['slots'],'set_feedback':decision.get('feedback',''),
                'review_revision':s['review_revision']+1,'image_set_index':0}

        def generate(s):
            # Fresh load and fresh pi stage context: never pass learning state into generation.
            loaded=load_skill(s["artifact"],tools.directory/"loaded"/s["artifact"]["sha256"])
            if album_generation:
                from .skill_albums import album_skill
                loaded=album_skill(loaded)
            prefix=f"generation-{s['review_revision']}-attempt-{s['attempt']}"
            if s.get('current_slot'):prefix+='-slot-'+s['current_slot']['id']
            selection=None
            if config.controlled_production:
                from .controlled import verified_selection
                selection=verified_selection(self.store,job)
                if selection['skill_hash']!=loaded['sha256']:raise NeedsInput('production_selection','Learning package changed; choose a new template')
                if selection['revision']>1:prefix+='-p'+str(selection['revision'])
                chosen=next(t for t in loaded['presentation']['templates'] if t['asset_id']==selection['reference']['id'])
                loaded=loaded|{'reference_images':[selection['reference']], 'presentation':{'version':2,'templates':[chosen]}}
                loaded.pop('presentation_previews',None)
            set_reference=None
            if s.get('current_slot'):
                from .image_sets import bind_slot
                loaded,set_reference=bind_slot(loaded,s['current_slot'],tools.directory/'loaded'/s['artifact']['sha256'])
            recipe_id=s['current_slot']['recipe_id'] if s.get('current_slot') else self.store.job(job)['request'].get('recipe_id')
            recipe=next((row for row in loaded['recipes'] if row.get('id')==recipe_id),None) if recipe_id else None
            if recipe_id and not recipe:raise AgentError('Selected recipe is not in the accepted skill')
            plan_input={"loaded":loaded,"brief":s["brief"],"feedback":s.get("feedback",""),
                "target_asset":s.get("target_asset"),"target_analysis":s["target_analysis"],"repair_context":s.get("repair_context"),
                "mode":s["mode"],"width":config.width,"height":config.height,"count":config.output_count}
            if recipe:plan_input['recipe']=recipe
            if selection:plan_input['controlled_selection']=selection
            if config.image_set_version and not config.label_content:
                from .image_sets import generation_plan
                with self.store.node(job,prefix+'-plan','compile',plan_input) as node:
                    plan=generation_plan(loaded,s['current_slot'],s['target_analysis'],config.width,config.height,s.get('repair_context'));node.result=plan
            else:plan=model(prefix+"-plan","plan",plan_input)
            from .presentation import bind_prompt
            if selection:
                from .controlled import production_prompt
                from .composition import validate_design
                plan=plan|{'presentation':selection['presentation'],'prompt':production_prompt(selection,s['target_analysis'],s['brief'])}
                validate_design(selection,config.width,config.height)
            if not selection:plan=bind_prompt(plan)
            if (plan["width"],plan["height"],plan["count"])!=(config.width,config.height,config.output_count):
                raise AgentError("Model expanded output specification")
            if not set(plan["rule_ids"])<={r["id"] for r in loaded["style"]["rules"]}:
                raise AgentError("Plan cites rules not in the loaded skill")
            if recipe and not set(plan['rule_ids'])<=set(recipe['rule_ids']):raise AgentError('Plan applies rules outside the selected recipe')
            payload={"plan":plan,"loaded_hash":loaded["sha256"],"target":s.get("target"),
                     "target_asset":s.get("target_asset"),
                     "reference_images":loaded["reference_images"],"mode":s["mode"],"brief":s["brief"]}
            if selection:payload['controlled_selection']=selection
            operation=None;composition=None;base=None
            if selection and selection['strategy'] in {'composite','label_repair'}:
                if selection['strategy']=='label_repair':
                    operation=self.store.get(job,'image_operations',selection['base_stage']);base=operation['result']
            else:
                # The set plan already freezes the complete tool payload. Python
                # can execute it directly; a model need not repeat the tool call
                # and then echo its receipt for every image.
                base=tools.generate(prefix+'-image',payload)['details'] if config.image_set_version else model(prefix+"-image","generate",payload)
                base=tools.confirm_generated(prefix+"-image",payload,base)
                operation=self.store.get(job,'image_operations',prefix+'-image')
            images=base
            album_overlay={}
            overlay_layers=(s.get('current_slot') or {}).get('overlay_layers') or []
            if album_generation and overlay_layers:
                from .skill_layers import compose_album
                images,overlay_receipt=compose_album(self.store,job,prefix,base,overlay_layers)
                album_overlay={'album_composition_id':overlay_receipt['id'],'base_outputs':base['outputs'],
                               'overlay_receipt':overlay_receipt}
                plan={**plan,'presentation':{**plan['presentation'],'labels':[layer['label'] for layer in overlay_layers if layer['kind']=='text']}}
            if selection:
                from .composition import compose
                with self.store.node(job,prefix+'/composition','tool',{'selection_hash':selection['hash'],'base':base}) as node:
                    prior=self.store.get(job,'compositions',prefix)
                    if not prior:self.store.consume(job,'tool_calls',config.limits.tool_calls)
                    images,composition=compose(self.store,job,prefix,selection,s['target_asset'],config.width,config.height,config.execution=='mock',base)
                    node.result={'outputs':images['outputs'],'remote_image_calls':0}
            from .quality import contract
            quality_contract=contract(s.get('target_asset'),images['outputs'],s['target_analysis']['preserve'],plan.get('presentation'))
            self.store.put(job,'generation_runs',prefix,{'id':prefix,'skill_hash':loaded['sha256'],
                'outputs':images['outputs'],'plan':plan,'is_mock':images['is_mock'],'execution_validated':False,
                'image_operation':operation['operation_id'] if operation else None,**album_overlay,
                **({'composition_id':composition['id'],'base_outputs':base['outputs'] if base else [],'controlled_selection':selection} if selection else {}),
                'evaluation':{'passed':False,'issues':['质检尚未完成，请查看节点或补充证据。'],
                              'findings':[],'checks':[],'is_mock':images['is_mock']},
                'quality_pending':True})
            evaluation_input={"outputs":images["outputs"],
                "target_asset":s.get("target_asset"),"target_analysis":s["target_analysis"],"rule_ids":plan["rule_ids"],
                "loaded":loaded,"plan":plan,"quality_contract":quality_contract,
                **({'controlled_selection_hash':selection['hash']} if selection else {}),
                **({'album_overlay_copy':[layer['label']['text'] for layer in overlay_layers if layer['kind']=='text']} if album_overlay else {}),
                "mode":s["mode"],"brief":s["brief"],"feedback":s.get("feedback","")}
            stage=prefix+'-evaluate'
            evaluation=None
            if album_generation:
                from .skill_albums import failed_fidelity_evidence
                evaluation=failed_fidelity_evidence(self.store,job,stage,images['is_mock'])
            if evaluation is None:
                try:
                    evaluation=validate_evaluation(model(stage,'evaluate',evaluation_input),plan,quality_contract,
                                                   allow_planned_crops=bool(config.image_set_version),brief=s['brief'])
                except NeedsInput as error:
                    if not album_generation or error.reason!='quality_evidence':raise
                    evaluation=failed_fidelity_evidence(self.store,job,stage,images['is_mock'])
                    if evaluation is None:raise
            result={"id":prefix,"skill_hash":loaded["sha256"],"outputs":images["outputs"],"plan":plan,
                    "evaluation":evaluation,"is_mock":images["is_mock"],"execution_validated":not images["is_mock"] and evaluation["passed"],
                    "image_operation":operation['operation_id'] if operation else None,**album_overlay,
                    "target_analysis":s["target_analysis"],"learning_source":"archive" if s.get("source_evidence") else "job",
                    "task_inputs":{"mode":s["mode"],"brief":s["brief"],"target_hash":file_hash(Path(s["target"])) if s.get("target") else None}}
            if config.image_set_version:
                from .quality import planned_crop_scope
                scope=planned_crop_scope(plan,quality_contract,s['brief'])
                if scope:result['quality_applicability']=scope
                call=self.store.db.execute('SELECT id FROM model_calls WHERE job=? AND stage=? ORDER BY rowid LIMIT 1',(job,prefix+'-evaluate')).fetchone()
                context=self.store.get(job,'model_request_inputs',call['id']) if call else None
                if context and context['payload'].get('target_product_policy'):result['quality_policy']=context['payload']['target_product_policy']
            if selection:
                from .controlled import scorecard
                card=scorecard(selection)
                result.update(composition_id=composition['id'],base_outputs=base['outputs'] if base else [],controlled_selection=selection,style_card=card,
                              composition_report={k:composition[k] for k in ('input_hash','layers','transform','remote_image_calls')})
                result['style_evaluation']=model(prefix+'-style','evaluate_style',{'reference_asset':selection['reference'],'outputs':images['outputs'],'style_card':card,'presentation':selection['presentation']})
                from .template_previews import overlay_bytes
                previews=[]
                frames=[('plan',selection['presentation']|{'coordinate_space':'planned_output_normalized'})]
                if evaluation.get('presentation'):
                    frames.append(('observed',evaluation['presentation'][0]|{'coordinate_space':'output_normalized'}))
                for kind,frame in frames:
                    path=tools.directory/'compositions'/prefix/(kind+'-overlay.jpg')
                    atomic_write(path,overlay_bytes(frame,Path(images['outputs'][0]['path']).read_bytes()))
                    row={'path':str(path),'sha256':file_hash(path),'kind':kind,'frame':frame,'output_sha256':images['outputs'][0]['sha256']}
                    self.store.put(job,'production_previews',row['sha256'],row);previews.append(row)
                result['production_previews']=previews
            if recipe:result['recipe_id']=recipe_id
            if set_reference:
                from .image_sets import check_slot_style,freeze_slot_style_payload
                weights={'composition':25,'background':15,'lighting':10,'detail':10,'labels':20,'model':20}
                style_payload={'reference_asset':set_reference,'outputs':images['outputs'],
                    'style_card':{'weights':weights,'allowed_layout_adaptations':plan['presentation']['adaptations'],
                        'label_policy':'Compare the frozen target overlay content and geometry when present. Source-specific content is intentionally replaced.' if album_overlay else
                        'No approved text: check that source text, logos and claims were omitted; this is an intentional adaptation.' if not config.label_content else 'Compare only approved label content and the frozen label geometry.',
                        'model_policy':'Compare actual people count, placement, facing, pose and crop with the final planned presentation. Do not require the source face or gender to become target identity; an empty planned models list requires no people.',
                        'target_product_facts':s['target_analysis']['facts'],
                        'transfer_scope':'Compare transferable framing, detail hierarchy and light treatment. Differences in the reference garment identity, fabric, color or unrelated accessories are not target defects. Approved crop/layout changes and omission of unauthorized text are intentional adaptations.'},'presentation':plan['presentation']}
                style_payload=freeze_slot_style_payload(self.store,job,prefix+'-style',style_payload)
                result['style_evaluation'],style_error=check_slot_style(self.store,job,prefix+'-style',style_payload,model)
                if style_error:result['style_quality_error']=style_error
            result['quality_contract']=quality_contract
            self.store.put(job,"generation_runs",prefix,result)
            write_json(tools.directory/"execution"/(prefix+".json"),result)
            repair={"previous_run":prefix,"outputs":images["outputs"],"issues":evaluation["issues"],"findings":evaluation["findings"]}
            if config.image_set_version:repair['constraints']='Repair the target garment only. Preserve the frozen planned outfit and layout, and keep the model appropriately clothed. Do not follow a repair suggestion that contradicts the visible target facts or the frozen presentation.'
            return s | {"run":result,"passed":evaluation["passed"],"attempt":s["attempt"]+1,
                        "repair_context":None if evaluation["passed"] else repair}

        def retry_input(s):
            supplied=interrupt({"reason":"needs_revision","message":"Automatic repair budget exhausted",
                "issues":s["run"]["evaluation"]["issues"],"findings":s["run"]["evaluation"]["findings"],
                "outputs":s["run"]["outputs"],"run_id":s["run"]["id"]})
            if not supplied.get("feedback","").strip():
                raise AgentError("Revision feedback required")
            return s | {"feedback":supplied["feedback"],"review_revision":s["review_revision"]+1,"attempt":0}

        def review(s):
            row=build_review(self.store,job,s["artifact"],s["run"],s["review_revision"],s.get("source_evidence"))
            return s | {"review_id":row["id"],"review_hash":row["hash"]}

        def notify(s):
            notice=deliver(self.store,job,s["review_id"],config.notification=="mock-fail")
            return s | {"notification_status":notice["status"]}

        def wait(s):
            decision=interrupt({"reason":"confirmation","review_id":s["review_id"],"hash":s["review_hash"],"is_mock":config.execution=="mock"})
            prior=self.store.get(job,"decisions",s["review_id"])
            row=self.store.get(job,"reviews",s["review_id"])
            if prior and prior!=decision:
                raise AgentError("Conflicting repeated decision")
            if not prior:
                validate_decision(row,decision)
                row["status"]={"approve":"approved","changes":"changes_requested","reject":"rejected"}[decision["action"]]
                with self.store.db:
                    self.store.db.execute("INSERT INTO records VALUES(?,?,?,?)",(job,"decisions",s["review_id"],canonical(decision)))
                    self.store.db.execute("UPDATE records SET data=? WHERE job=? AND kind='reviews' AND key=?",(canonical(row),job,s["review_id"]))
                    if decision['action']=='approve' and row['bundle']['run'].get('style_card'):
                        from .controlled import human_assessment
                        self.store.put(job,'style_acceptance',s['review_id'],human_assessment(row['bundle']['run']['style_card'],decision['assessment'])|{'review_hash':row['hash']})
            if decision["action"]=="approve" and decision.get("scope","generation")=="skill":
                self.store.put(job,"accepted_skills",s["artifact"]["sha256"],{"scope":"skill","mock_only":config.execution=="mock"})
            return s | {"decision":decision}

        def changes(s):
            d=s["decision"]
            old=self.store.get(job,"reviews",s["review_id"])
            old["status"]="superseded"
            self.store.put(job,"reviews",s["review_id"],old)
            result=s | {"review_revision":s["review_revision"]+1,"feedback":d["feedback"],"attempt":0}
            result["repair_context"]={"previous_run":s["run"]["id"],"outputs":s["run"]["outputs"],
                                      "issues":[d["feedback"]],"findings":[]}
            if d.get("change_scope")=="skill":
                result.update(skill_revision=s["skill_revision"]+1,skill_feedback=d["feedback"])
            return result

        builder=StateGraph(dict)
        def tracked(name,fn):
            def invoke(state):
                from .progress import graph_key
                with self.store.node(job,graph_key(name,state),"graph",state,
                                     reference_round=state.get("round",0)+(1 if name=="reference" else 0),node=name,
                                     skill_hash=(state.get("artifact") or {}).get("sha256"),review_id=state.get("review_id")) as node:
                    result=fn(state);node.result=result
                    return result
            return invoke
        for name,fn in {"collect_set":collect_set,"set_plan":set_plan,"set_select":set_select,"set_advance":set_advance,"set_finish":set_finish,'set_review':set_review,'batch_review':batch_review,
                        "seed":seed,"reuse":reuse,"reference":reference,"synthesize":synthesize,"package":package,
                        "task_input":task_input,"production_input":production_input,"analyze_target":analyze_target,"generate":generate,"retry_input":retry_input,"review":review,
                        "notify":notify,"wait":wait,"changes":changes,"learning_review":learning_review,'learning_changes':learning_changes}.items():
            builder.add_node(name,tracked(name,fn))
        builder.add_edge(START,"reuse" if self.store.job(job)["request"].get("skill_artifact") else "collect_set" if config.collect_full_reference_set else "seed")
        builder.add_edge('collect_set','seed')
        builder.add_edge("reuse","learning_review" if config.learning_only or config.require_learning_review else "task_input")
        builder.add_edge("seed","reference")
        builder.add_conditional_edges("reference",lambda s:"reference" if s["round"]<config.reference_count else "synthesize")
        builder.add_edge("synthesize","package");builder.add_edge("package","learning_review" if config.learning_only or config.require_learning_review or config.production_workflow_version==2 or config.learning_compilation_version==1 else "task_input")
        builder.add_conditional_edges('learning_review',lambda s:END if s.get('redo_limit_reached') else 'learning_changes' if s['learning_decision']['action']=='changes' else END if s['learning_decision']['action']=='reject' or config.learning_only else 'task_input')
        builder.add_conditional_edges('learning_changes',lambda s:'learning_review' if s.get('plan_unresolved') else 'package')
        builder.add_edge('task_input','production_input' if config.controlled_production else 'analyze_target')
        builder.add_edge('production_input','analyze_target');builder.add_edge("analyze_target","set_plan" if config.image_set_version else "generate")
        builder.add_edge('set_plan','set_select')
        builder.add_conditional_edges('set_select',lambda s:'set_advance' if s['current_slot']['blocked_reason'] or s.get('skip_completed_slot') else 'generate')
        builder.add_conditional_edges('set_advance',lambda s:'set_select' if s['image_set_index']<len(s['image_set_plan']['slots']) else 'set_finish')
        def finish_next(s):
            from .image_sets import BATCHES
            if s.get('set_continuation'):return 'set_select'
            if config.production_workflow_version!=2:return END
            return 'batch_review' if s.get('image_set_batch') and s['image_set_batch']!=BATCHES[-1] else 'set_review'
        builder.add_conditional_edges('set_finish',finish_next)
        builder.add_conditional_edges('set_review',lambda s:'set_select' if s.get('set_redo') else END)
        builder.add_conditional_edges('batch_review',lambda s:'set_plan' if s['decision']['action']=='continue' else 'set_select' if s.get('set_redo') else END)
        def generation_next(s):
            if config.image_set_version:
                repair=not s['passed']
                if config.production_workflow_version==2:
                    repair=any(check['status']=='mismatch' for check in s['run']['evaluation'].get('checks',[]))
                return 'generate' if repair and s['attempt']<=config.max_auto_repairs else 'set_advance'
            if config.controlled_production:return 'review'
            checks=s['run']['evaluation'].get('checks',[])
            uncertainty=any(row['status']=='uncertain' for row in checks) and not any(row['status']=='mismatch' for row in checks)
            return 'review' if s['passed'] or uncertainty else 'generate' if s['attempt']<=config.max_auto_repairs else 'retry_input'
        builder.add_conditional_edges("generate",generation_next)
        builder.add_edge("retry_input","task_input");builder.add_edge("review","notify");builder.add_edge("notify","wait")
        builder.add_conditional_edges("wait",lambda s:"changes" if s["decision"]["action"]=="changes" else END)
        builder.add_conditional_edges("changes",lambda s:"package" if s["decision"].get("change_scope")=="skill" else "analyze_target")
        return builder.compile(checkpointer=checkpoint)

    def run(self, job: str, resume=None, crash_after_round: int | None=None, hard_crash: bool=False,
            resume_reason: str | None=None, decision_review: str | None=None,refinement_request=None):
        if self._managed(job) and not self.store.guard:
            return self._enqueue(job,"resume",{})
        with self._lock(job):
            info=self.store.job(job)
            if info["status"]=='cancelled' or info['status']=='completed' and refinement_request is None:
                return self.summary(job)
            if info["request"].get("workflow_version",3)<4 and info["status"]!="waiting_confirmation":
                self.store.status(job,"waiting_input","workflow_upgrade_required")
                self.store.put(job,"waiting","current",{"reason":"workflow_upgrade_required",
                    "message":"V3 in-flight checkpoints cannot use V4 stage inputs; keep V3 for recovery or start a new V4 task"})
                return self.summary(job)
            if crash_after_round and info["config"]["execution"]!="mock":
                raise AgentError("Crash injection is mock-only")
            conn=sqlite3.connect(self.root/"checkpoints.sqlite",check_same_thread=False)
            try:
                self.store.check_cancel(job)
                # The task lock proves no previous local executor is active.
                # A crash after authorization is an unknown remote outcome.
                with self.store.transaction():
                    self.store.db.execute("UPDATE model_calls SET status='unknown' WHERE job=? AND status='reserved'",(job,))
                from .model_maintenance import expire_unknowns
                expire_unknowns(self.store,job)
                from .learning_forecast import ensure_forecast
                if not info['config'].get('collect_full_reference_set') or self.store.get(job,'reference_sets','complete'):
                    ensure_forecast(self.store,job,AgentConfig.model_validate(info['config']))
                graph=self._graph(job,SqliteSaver(conn),crash_after_round,hard_crash)
                config={"configurable":{"thread_id":job},"recursion_limit":700 if info['config'].get('image_set_version') else 150}
                snapshot=graph.get_state(config)
                if refinement_request:
                    key=digest(refinement_request)
                    if snapshot.values.get('active_refinement_request')!=key:
                        if snapshot.values.get('artifact',{}).get('sha256')!=refinement_request['base_hash']:
                            raise AgentError('Refinement base differs from the active checkpoint')
                        graph.update_state(config,snapshot.values|{'learning_decision':refinement_request['decision'],
                            'active_refinement_request':key},as_node='learning_review')
                        snapshot=graph.get_state(config)
                if info['config'].get('learning_only') and snapshot.interrupts and snapshot.interrupts[0].value.get('reason')=='learning_review' and not snapshot.interrupts[0].value.get('review_id'):
                    # Upgrade the previous read-only learning exit without repeating learning or authoring.
                    load_skill(snapshot.values['artifact'])
                    graph.update_state(config,{k:v for k,v in snapshot.values.items() if not k.startswith('__')},as_node='package')
                    snapshot=graph.get_state(config)
                initial={"job":job,"round":0,"products":[],"skill_revision":1,"review_revision":1,"attempt":0}
                def wait_at(value):
                    reason=value['reason']
                    self.store.status(job,'waiting_confirmation' if reason=='confirmation' else 'waiting_input',reason)
                    self.store.put(job,'waiting','current',value)
                    if reason=='learning_review' and not self._managed(job):
                        from .learning_review import reopen_unresolved
                        reopen_unresolved(self.store,job)
                if resume is not None:
                    current=snapshot.interrupts[0].value if snapshot.interrupts else {}
                    review_marker={'learning_review':'_learning_review','image_set_review':'_image_set_review','image_batch_review':'_image_set_review'}.get(current.get('reason'))
                    if review_marker and current.get('review_id') and (not isinstance(resume,dict) or resume.get(review_marker)!=current['review_id']):
                        self.store.status(job,'waiting_input',current['reason'])
                        self.store.put(job,'waiting','current',snapshot.interrupts[0].value)
                        return self.summary(job)
                    if snapshot.interrupts and (
                        (resume_reason and snapshot.interrupts[0].value["reason"]!=resume_reason and not (resume.get('production_hash') and snapshot.interrupts[0].value['reason']=='production_selection')) or
                        (decision_review and snapshot.interrupts[0].value.get("review_id")!=decision_review)):
                        value=snapshot.interrupts[0].value
                        self.store.status(job,"waiting_confirmation" if value["reason"]=="confirmation" else "waiting_input",value["reason"])
                        self.store.put(job,"waiting","current",value)
                        return self.summary(job)
                    if not snapshot.interrupts:
                        if resume_reason or decision_review:
                            arg=None if snapshot.values else initial
                        elif info["status"]=="waiting_input" and ("target" in resume or "brief" in resume):
                            arg=None
                        else:
                            raise AgentError("Task is not waiting at an input/confirmation checkpoint")
                    else:arg=Command(resume=resume)
                elif snapshot.interrupts:
                    wait_at(snapshot.interrupts[0].value)
                    return self.summary(job)
                elif snapshot.values:
                    arg=None
                else:
                    arg=initial
                self.store.status(job,"running")
                graph.invoke(arg,config=config,durability="sync")
                self.store.check_cancel(job)
                latest=graph.get_state(config)
                if latest.interrupts:
                    wait_at(latest.interrupts[0].value)
                elif latest.values.get('redo_limit_reached'):
                    self.store.status(job,'waiting_input','redo_limit_reached')
                    self.store.put(job,'waiting','current',{'reason':'redo_limit_reached','message':'已达到启动前确认的返修上限；继续需要新任务。'})
                elif latest.values.get("learning_decision" if info['config'].get('learning_only') else 'decision',{}).get("action")=="approve":
                    self.store.status(job,"completed")
                elif latest.values.get("learning_decision" if info['config'].get('learning_only') or latest.values.get('learning_decision',{}).get('action')=='reject' else 'decision',{}).get("action")=="reject":
                    self.store.status(job,"cancelled","user_rejected")
                return self.summary(job)
            except LeaseLost:
                raise
            except Cancelled:
                self.store.status(job,"cancelled","user_cancelled")
                return self.summary(job)
            except InjectedCrash:
                self.store.status(job,"waiting_input","injected_crash")
                raise
            except NeedsInput as error:
                self.store.status(job,"waiting_input",error.reason)
                waiting={"reason":error.reason,"message":str(error)}
                if error.retry_at is not None:waiting["retry_at"]=error.retry_at
                self.store.put(job,"waiting","current",waiting)
                return self.summary(job)
            except (AgentError, ValueError, OSError) as error:
                self.store.status(job,"failed",str(error))
                raise
            finally:
                if hasattr(self,"pi"):
                    self.pi.close()
                conn.close()
                from .model_audit import report
                self.store.put(job,'production_reports','current',report(self.store,job))

    def decide(self, job: str, review_id: str, decision: dict):
        row=self.store.get(job,"reviews",review_id)
        if not row:
            raise AgentError("Unknown review")
        existing=self.store.get(job,"decisions",review_id)
        if existing==decision:
            if self._managed(job) and self.store.guard:
                return self.run(job,resume=decision,decision_review=review_id)
            return self.summary(job)
        if self.store.job(job)["status"]!="waiting_confirmation":
            raise AgentError("Task is not awaiting a result decision")
        current=self.store.get(job,"waiting","current")
        if current.get("review_id")!=review_id:
            raise AgentError("Review was superseded")
        validate_decision(row,decision)
        if decision["action"]=="changes" and self.store.job(job)["request"].get("workflow_version",3)<4:
            raise AgentError("V3 review can be accepted or rejected; create a V4 task for revisions")
        if self._managed(job) and not self.store.guard:
            return self._enqueue(job,"decision",{"review_id":review_id,"decision":decision})
        return self.run(job,resume=decision,decision_review=review_id)

    def decide_learning(self,job,review_id,decision):
        from .learning_review import validate_learning_decision
        row=self.store.get(job,'learning_reviews',review_id)
        if not row:raise AgentError('Unknown learning review')
        if (self.store.get(job,'skill_reviews',job+'-'+review_id) and
                self.store.get(job,'learning_release_commands',review_id)!=decision):
            raise AgentError('请在 Skill 审核页提交决定')
        prior=self.store.get(job,'learning_decisions',review_id)
        if prior:
            if prior!=decision:raise AgentError('Conflicting repeated learning decision')
            if self._managed(job) and self.store.guard:return self.run(job,resume=decision | {'_learning_review':review_id},resume_reason='learning_review',decision_review=review_id)
            return self.summary(job)
        info=self.store.job(job);waiting=self.store.get(job,'waiting','current',{})
        if info['status']!='waiting_input' or info['reason']!='learning_review' or waiting.get('review_id')!=review_id:
            raise AgentError('Task is not awaiting this learning review')
        validate_learning_decision(row,decision)
        if self._managed(job) and not self.store.guard:return self._enqueue(job,'learning_decision',{'review_id':review_id,'decision':decision})
        return self.run(job,resume=decision | {'_learning_review':review_id},resume_reason='learning_review',decision_review=review_id)

    def decide_image_set(self,job,review_id,decision):
        from .image_sets import validate_review_decision,review_reason
        row=self.store.get(job,'image_set_reviews',review_id)
        prior=self.store.get(job,'image_set_verdicts',review_id)
        if prior and prior['decision']!=decision:raise AgentError('Conflicting repeated image-set verdict')
        if prior and not self.store.guard:return self.summary(job)
        if not prior:validate_review_decision(self.store,job,review_id,decision)
        if self._managed(job) and not self.store.guard:return self._enqueue(job,'image_set_decision',{'review_id':review_id,'decision':decision})
        return self.run(job,resume=decision|{'_image_set_review':review_id},resume_reason=review_reason(row) if row else 'image_set_review',decision_review=review_id)

    def model_budget_action(self,job,*,scope=None,limits=None,call_id=None,receipt=None,allow_unknown_call=None,note=None):
        if self._managed(job) and not self.store.guard:
            fields={'scope':scope,'limits':limits,'call_id':call_id,'receipt':receipt,'allow_unknown_call':allow_unknown_call,'note':note}
            return self._enqueue(job,'model_budget',{k:v for k,v in fields.items() if v is not None})
        self._apply_model_budget(job,scope=scope,limits=limits,call_id=call_id,receipt=receipt,allow_unknown_call=allow_unknown_call,note=note)
        return self.run(job)

    def _apply_model_budget(self,job,*,scope=None,limits=None,call_id=None,receipt=None,allow_unknown_call=None,note=None):
        from .model_budget import ModelLedger
        with self._lock(job):
            ledger=ModelLedger(self.store)
            if allow_unknown_call is not None and all(value is None for value in (scope,limits,call_id,receipt)):
                ledger.allow_unknown(job,allow_unknown_call,note)
            elif allow_unknown_call is None and call_id is not None and scope is None and limits is None and note is None:
                ledger.settle(job,call_id,receipt,manual=True)
            elif allow_unknown_call is None and scope is not None and call_id is None and receipt is None and note is None:ledger.increase(job,scope,limits)
            else:raise AgentError('Supply exactly one budget increase or model receipt reconciliation')
            self._command_applied(job,'model_budget')

    def cancel(self, job: str):
        if self._managed(job) and not self.store.guard:
            from .scheduler import Scheduler
            scheduler=Scheduler(self.root)
            try:return scheduler.cancel(job)
            finally:scheduler.close()
        self.store.request_cancel(job)
        return self.summary(job)

    def refresh_references(self, job: str, candidates: list[dict] | None=None, retry_unavailable: bool=False):
        if self._managed(job) and not self.store.guard:
            return self._enqueue(job,"references",{"candidates":candidates,"retry_unavailable":retry_unavailable})
        with self._lock(job):
            info=self.store.job(job)
            if info["status"]!="waiting_input" or info["reason"]!="needs_evidence":
                raise AgentError("Reference refresh is only allowed while awaiting evidence")
            validated=[]
            if candidates is not None and not isinstance(candidates,list):
                raise AgentError("Reference candidates must be an array")
            for candidate in candidates or []:
                if not isinstance(candidate,dict) or set(candidate)-{"id","brand","category","series","source_url"}:
                    raise AgentError("Unknown reference candidate fields")
                product=Product.model_validate(candidate | {"asset":"","sha256":"","is_mock":info["config"]["execution"]=="mock",
                                                            "source_url":candidate.get("source_url","")})
                validated.append({k:v for k,v in product.model_dump().items() if k not in {"asset","sha256","is_mock"}})
            if len(validated)>info["config"]["candidate_limit"]:
                raise AgentError("Too many supplied candidates")
            index=len(self.store.rounds(job))+1
            old=self.store.get(job,"round_plans",str(index))
            revision=(old or self.store.get(job,"reference_refresh",str(index),{})).get("revision",0)+1
            with self.store.db:
                if old:
                    self.store.db.execute("INSERT INTO records VALUES(?,?,?,?)",(job,"round_plan_history",f"{index}:{revision-1}",canonical(old)))
                self.store.db.execute("DELETE FROM records WHERE job=? AND kind='round_plans' AND key=?",(job,str(index)))
                if retry_unavailable:
                    self.store.db.execute("DELETE FROM records WHERE job=? AND kind='unavailable'",(job,))
                self.store.db.execute("INSERT INTO records VALUES(?,?,?,?) ON CONFLICT(job,kind,key) DO UPDATE SET data=excluded.data",
                    (job,"reference_refresh",str(index),canonical({"revision":revision})))
                for candidate in validated:
                    self.store.db.execute("INSERT INTO records VALUES(?,?,?,?) ON CONFLICT(job,kind,key) DO UPDATE SET data=excluded.data",
                        (job,"supplied_candidates",candidate["id"],canonical(candidate)))
                self._command_applied(job,"references")
            self.store.event(job,f"round-{index}","references_refreshed",{"revision":revision,"supplied":len(validated)})
        return self.run(job)

    def reconcile_image(self, job: str, stage: str, manual: dict | None=None, note: str="", retry_failed: bool=False, retry_unknown: str | None=None, recover_submission: str | None=None):
        if self._managed(job) and not self.store.guard:
            return self._enqueue(job,"reconcile",{"stage":stage,"manual":manual,"note":note,"retry_failed":retry_failed,'retry_unknown':retry_unknown,'recover_submission':recover_submission})
        with self._lock(job):
            info=self.store.job(job)
            if not (info["status"]=="waiting_input" and info["reason"] in {"uncertain_external","image_pending","image_timeout","image_auth","image_failed","provider_disabled"}) and info["status"]!="cancelled":
                raise AgentError("Task is not awaiting external reconciliation")
            if info["status"]=="cancelled" and (retry_failed or retry_unknown):
                raise AgentError("Cancelled tasks cannot authorize another image request")
            if info['status']=='cancelled' and recover_submission is not None:raise AgentError('Cancelled tasks cannot recover an unidentified submission')
            tools=Tools(self.store,job,AgentConfig.model_validate(info["config"]))
            operation=tools.reconcile(stage,manual,note,retry_failed,retry_unknown,recover_submission)
            if info["status"]!="cancelled" and operation.get("external_state"):
                reason=operation["external_state"].get("wait_reason")
                if reason:
                    self.store.status(job,"waiting_input",reason)
                    self.store.put(job,"waiting","current",{"reason":reason,"stage":stage})
        if info["status"]!="cancelled" and (operation["status"]=="succeeded" or operation.get("retry_authorized")):
            return self.run(job)
        return self.summary(job)

    def refine_learning(self,job,base_hash,feedback,refresh_observations=False,new_references=None):
        from .learning_refinement import validate_start
        payload={'base_hash':base_hash,'feedback':feedback,'refresh_observations':refresh_observations,'new_references':new_references or []}
        key=digest(payload);prior=self.store.get(job,'learning_refinement_requests',key)
        if prior:
            if self._managed(job) and not self.store.guard:return self.summary(job)
            info=self.store.job(job)
            latest=max(self.store.records(job,'learning_reviews'),key=lambda r:r['snapshot']['artifact']['revision'])
            if latest['snapshot']['artifact']['sha256']!=base_hash:return self.summary(job)
            pending=[r for r in self.store.records(job,'learning_reviews') if r['snapshot']['artifact']['sha256']==base_hash and r['status']=='pending']
            if pending and info['reason']=='learning_review':return self.decide_learning(job,pending[0]['id'],prior['decision'])
            if prior.get('started_from_accepted') and (info['status']=='completed' or info['reason']=='learning_review'):
                return self.run(job,refinement_request=prior)
            return self.run(job)
        row,decision=validate_start(self.store,job,**payload)
        if self._managed(job) and not self.store.guard:return self._enqueue(job,'refine_learning',payload)
        with self._lock(job):
            info=self.store.job(job);updated=info['config']|{'learning_refinement_version':1}
            request={'base_hash':base_hash,'decision':decision,'started_from_accepted':row['status']=='approved'}
            with self.store.transaction():
                self.store.db.execute('UPDATE jobs SET config=? WHERE id=?',(canonical(updated),job))
                if self._managed(job):
                    frozen=self.store.db.execute('SELECT config FROM runs WHERE id=?',(job,)).fetchone()
                    self.store.db.execute('UPDATE runs SET config=? WHERE id=?',(canonical(json.loads(frozen['config'])|{'learning_refinement_version':1}),job))
                self.store.db.execute('INSERT INTO records VALUES(?,?,?,?)',(job,'learning_refinement_requests',key,canonical(request)))
            self.store.event(job,key,'learning_refinement_requested',{'base_hash':base_hash,'feedback':feedback,'new_references':new_references or []})
        if row['status']=='pending':return self.decide_learning(job,row['id'],decision)
        return self.run(job,refinement_request=request)

    def provide_input(self, job: str, target: str | None=None, brief: str | None=None, feedback: str | None=None,
                      resume_reason: str | None=None, production: dict | None=None):
        if self._managed(job) and not self.store.guard:
            return self._enqueue(job,"input",{"target":target,"brief":brief,"feedback":feedback,**({'production':production} if production is not None else {})})
        if self.store.job(job)["status"]!="waiting_input" and not (self.store.guard and resume_reason):
            raise AgentError("Task is not awaiting input")
        payload={}
        with self._lock(job):
            if target:
                payload["target"]=self._save_target(job,target)
            if production is not None:
                if not self.store.job(job)['config'].get('controlled_production'):raise AgentError('Production selection requires controlled mode')
                artifacts=self.store.records(job,'skill_artifacts')
                if not artifacts:raise AgentError('Compile and review a learning package first')
                artifact=max(artifacts,key=lambda a:a['revision']);root=self.root/'jobs'/job/'loaded'/artifact['sha256']
                loaded=load_skill(artifact,root)
                from .controlled import freeze_selection
                try:payload['production_hash']=freeze_selection(self.store,job,production,loaded,root)['hash']
                except NeedsInput:raise
                except AgentError as error:raise NeedsInput('production_selection',str(error)) from error
            if brief:
                payload["brief"]=brief
                request=self.store.job(job)["request"] | {"brief":brief}
                with self.store.db:self.store.db.execute("UPDATE jobs SET request=? WHERE id=?",(canonical(request),job))
            if feedback:
                payload["feedback"]=feedback
        return self.run(job,resume=payload,resume_reason=resume_reason)

    def increase_budget(self, job: str, model_requests: int | None=None, **limits):
        if self._managed(job) and not self.store.guard:
            return self._enqueue(job,"budget",{"model_requests":model_requests,**limits})
        self._apply_limits(job,model_requests,**limits)
        return self.run(job)

    def _apply_limits(self, job: str, model_requests: int | None=None, **limits):
        config=AgentConfig.model_validate(self.store.job(job)["config"])
        limits={k:v for k,v in limits.items() if v is not None}
        if model_requests is not None:limits["model_requests"]=model_requests
        if not limits or any(k not in type(config.limits).model_fields or v<=getattr(config.limits,k) for k,v in limits.items()):
            raise AgentError("Budget fields must explicitly increase; recorded usage is never reset")
        updated=config.model_dump();updated["limits"].update(limits)
        AgentConfig.model_validate(updated)
        with self._lock(job):
            with self.store.db:
                self.store.db.execute("UPDATE jobs SET config=? WHERE id=?",(canonical(updated),job))
                self._command_applied(job,"budget")

    def summary(self, job: str):
        from .model_budget import ModelLedger
        info=self.store.job(job)
        reviews=self.store.records(job,"reviews")
        latest=max(reviews,key=lambda r:int(r["id"].split("-")[-1])) if reviews else None
        return {"job":job,"status":info["status"],"reason":info["reason"],"is_mock":info["config"]["execution"]=="mock",
                "rounds":len(self.store.rounds(job)),"products":len(self.store.records(job,"products")),
                "usage":self.store.counters(job),"provider_usage":self.store.records(job,"provider_usage"),"review":latest,
                "notification":self.store.get(job,"outbox",latest["id"]) if latest else None,
                "waiting":self.store.get(job,"waiting","current") if info["status"] in {"waiting_input","waiting_confirmation"} else None,
                'learning_reviews':sorted(self.store.records(job,'learning_reviews'),key=lambda r:r['snapshot']['artifact']['revision']),
                'image_set':self.store.get(job,'image_set_reports','current'),
                'image_set_verdicts':self.store.records(job,'image_set_verdicts'),
                'image_set_deliveries':self.store.records(job,'image_set_deliveries'),
                'accepted_learning':self.store.records(job,'accepted_learning'),
                'codex_skill_exports':self.store.records(job,'codex_skill_exports'),
                'collection_designs':[{'product_id':d['product']['id'],'sha256':d['sha256'],'status':d['status'],
                    'counts':d['counts'],'variants':d.get('variants',[]),'refinement_state':d.get('refinement',{}).get('state')}
                    for d in self.store.records(job,'collection_designs')],
                'collection_refinement_progress':self.store.records(job,'collection_refinement_progress'),
                'model_budget':ModelLedger(self.store).snapshot(job),
                "external_operations":[operation_view(op)
                    for op in self.store.records(job,"image_operations") if op["status"] in {"running","failed"}]}
