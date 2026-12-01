from __future__ import annotations

from .platforms import registry
import importlib
import inspect
import os
from uuid import uuid4
from pathlib import Path
from typing import Protocol

from langchain_core.tools import StructuredTool
from PIL import Image, ImageDraw

from .domain import AgentConfig, AgentError, NeedsInput, Product, ProductUnavailable
from .storage import Store, atomic_write, canonical, digest, file_hash
from .validation import validate_images


class PlatformAdapter(Protocol):
    def collect(self, product_id: str) -> dict: ...
    def discover(self, seed: dict) -> list[dict]: ...


class ImageAdapter(Protocol):
    def generate(self, payload: dict, directory: Path) -> dict: ...


class ImageOperationContext:
    def __init__(self, tools, stage: str, operation: dict):
        self.tools,self.stage,self.operation=tools,stage,operation
        self.operation_id=operation["operation_id"]

    def check_cancel(self):
        self.tools.store.check_cancel(self.tools.job)

    def record_external_id(self, external_id: str):
        if not external_id.strip():
            raise AgentError("External operation ID must not be blank")
        self.operation["external_id"]=external_id
        self.tools.store.put(self.tools.job,"image_operations",self.stage,self.operation)

    def record_state(self, state: dict):
        self.operation["external_state"]=dict(state)
        self.tools.store.put(self.tools.job,"image_operations",self.stage,self.operation)
        self.tools.store.event(self.tools.job,self.stage,"image_progress",{k:state.get(k) for k in ("state","progress","model","wait_reason")})


def load_adapter(spec: str, options: dict, mock_factory):
    if spec == "mock":
        return mock_factory()
    if ":" not in spec:
        raise AgentError("Adapter must be 'mock' or an explicit module:Factory")
    module, factory = spec.split(":", 1)
    return getattr(importlib.import_module(module), factory)(options)


class MockPlatform:
    def __init__(self, directory: Path, options: dict | None = None):
        self.directory = directory
        self.options = options or {}

    def discover(self, seed: dict) -> list[dict]:
        brand=self.options.get("brand","MOCK");category=self.options.get("category","footwear");series=self.options.get("series","mock-series")
        candidates = [{"id": f"ref{i:02}", "brand": brand, "category": category, "series": series} for i in range(1, 9)]
        return [{"id": "seed", "brand": brand, "category": category, "series": series},
                {"id": "wrong-brand", "brand": "OTHER", "category": "footwear", "series": "mock-series"}] + candidates

    def collect(self, product_id: str) -> dict:
        if product_id in self.options.get("unavailable", []):
            raise ProductUnavailable("MOCK unavailable product: " + product_id)
        path = self.directory / f"{product_id}.png"
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            image = Image.new("RGB", (400, 400), "#ebe8df")
            draw = ImageDraw.Draw(image)
            draw.rounded_rectangle((90, 140, 320, 260), 35, fill="#bb553f")
            draw.text((20, 20), f"MOCK FIXTURE / {product_id}", fill="#222222")
            draw.text((20, 360), "NOT A REAL PRODUCT OR BRAND", fill="#222222")
            from io import BytesIO
            output = BytesIO()
            image.save(output, format="PNG")
            atomic_write(path, output.getvalue())
        return Product(id=product_id, brand=self.options.get("brand","MOCK"), category=self.options.get("category","footwear"), series=self.options.get("series","mock-series"),
                       source_url=f"mock://catalog/{product_id}", asset=str(path), sha256=file_hash(path), is_mock=True).model_dump()


class MockImageBackend:
    def generate(self, payload: dict, directory: Path) -> dict:
        """Render the image tool's fixture response, never claim neural generation."""
        from io import BytesIO
        plan = payload["plan"]
        outputs = []
        for i in range(plan["count"]):
            image = Image.new("RGB", (plan["width"], plan["height"]), "#d6e6df")
            draw = ImageDraw.Draw(image)
            w, h = image.size
            draw.rectangle((0, 0, w, 70), fill="#163e37")
            draw.text((16, 16), "MOCK PIPELINE OUTPUT", fill="white")
            draw.text((16, 38), "No real model or brand style validation", fill="white")
            target = payload.get("target")
            if target:
                with Image.open(target) as source:
                    source = source.convert("RGB")
                    source.thumbnail((int(w * .7), int(h * .55)))
                    image.paste(source, ((w-source.width)//2, (h-source.height)//2))
            else:
                draw.rounded_rectangle((w*.22, h*.35, w*.8, h*.65), 30, fill="#bb553f")
            draw.text((16, h-48), f"Loaded skill: {payload['loaded_hash'][:20]}", fill="#163e37")
            draw.text((16, h-27), "Synthetic rendering fixture, not production artwork", fill="#163e37")
            data=BytesIO()
            image.save(data, format="PNG")
            path = directory / f"output-{i+1}.png"
            atomic_write(path, data.getvalue())
            outputs.append({"path":str(path), "sha256":file_hash(path), "is_mock":True})
        return {"outputs":outputs, "is_mock":True}


class ScopedPlatform:
    """Map submitted identities to a run without changing a real adapter's brand claims."""
    def __init__(self, base, scope: dict, inputs: list[dict], is_mock: bool, *, brand_level=False):
        self.base,self.scope,self.is_mock=base,scope,is_mock
        self.inputs={item["id"]:item for item in inputs}
        self.brand_level=brand_level

    def discover(self, seed: dict):
        provided=[{"id":i["id"],"brand":seed["brand"],"category":seed["category"],"series":self.scope["series"]}
                  for i in self.inputs.values() if i["id"]!="seed"]
        submitted={i.get("product_id") for i in self.inputs.values() if i.get("product_id")}
        discovered=[] if seed["source_url"].startswith("file:") and not self.is_mock else [
            p for p in self.base.discover(seed) if p["id"] not in submitted]
        return provided+discovered

    def collect_reference_set(self,*,session=None,saved_products=None):
        from .intake import normalized
        if not hasattr(self.base,'collect_reference_set'):raise AgentError('Collector does not support full reference sets')
        if saved_products and self.base.options.get('platform','tmall')!='tmall':
            result=self.base.collect_reference_set(session=session,saved_products=saved_products)
        elif saved_products:
            from .platforms import registry
            operational=registry.bundled()[registry.LEGACY].module('adapter')
            result=operational.collect_with_saved(self.base,session,saved_products)
        else:result=self.base.collect_reference_set(session=session) if session is not None else self.base.collect_reference_set()
        seed=result['products'][0];submitted=self.inputs.get('seed')
        if not submitted or seed['source_url']!=submitted['value'] or normalized(seed['category'])!=self.scope['category'] or (
            normalized(seed['brand']) not in {normalized(value) for value in self.scope['brand_aliases']}):
            raise AgentError('Collected seed differs from the preflight identity')
        return result

    def collect(self, product_id: str):
        from .intake import normalized
        item=self.inputs.get(product_id)
        if item and item["kind"]=="image":
            product=Product(id=product_id,brand=self.scope["brand"],category=self.scope["category"],series=self.scope["series"],
                source_url=Path(item["value"]).as_uri(),asset=item["value"],sha256=item["asset_sha256"],is_mock=self.is_mock).model_dump()
        else:
            identity=product_id if not item or product_id=="seed" or self.is_mock else (item.get("product_id") or product_id)
            product=self.base.collect(identity)
            if product["id"]!=identity:raise AgentError("Adapter returned a different submitted product")
            product=product | {"id":product_id}
            if item and self.is_mock:product["source_url"]=item["value"]
        if (normalized(product["brand"]) not in {normalized(v) for v in self.scope["brand_aliases"]}
                or (item or not self.brand_level) and normalized(product["category"])!=self.scope["category"]):
            raise ProductUnavailable("Collected product disagrees with the queued brand/category identity")
        return product


class Tools:
    def __init__(self, store: Store, job: str, config: AgentConfig):
        self.store, self.job, self.config = store, job, config
        self.directory = store.root / "jobs" / job
        request=store.job(job)["request"]
        self.pipeline_owner=request.get('pipeline_owner') or ('collection' if config.collection_only and config.platform_options.get('visual_pipeline')==1 else None)
        scope=request.get("learning_scope")
        platform_options=config.platform_options | {"seed_url":store.job(job)["request"]["seed"],
                                                     "asset_directory":str(self.directory/"assets"),
                                                     "batch_inputs":request.get("batch_inputs",[]),
                                                     "supplied_candidates":store.records(job,"supplied_candidates")}
        if scope:platform_options.update(brand=scope["brand"],category=scope["category"],series=scope["series"])
        package = registry.for_adapter(config.platform_adapter)
        if package and package.config.capabilities.session=='browser_profile':
            from .collection_recovery import attempt_options
            platform_options.update(attempt_options(store,job,self.directory/'assets'))
            platform_options.setdefault("session_directory",str(store.root/"platform-sessions"))
            platform_options["discovery_count"]=config.reference_count
            if config.collection_only:platform_options['collection_auth_check']=True
            if request.get('shared_collection_session'):
                platform_options.update(shared_collection_session=True, collection_guard=lambda: store.check_cancel(job), collection_job=job, collection_notice_store=store)
        self.collection_directory=Path(platform_options['asset_directory'])
        self.platform = None
        if self.pipeline_owner not in {'distill','acceptance','generation'} and not (request.get('effect_source_run') and request.get('skill_artifact')):
            self.platform = registry.collector(platform_options) if package else load_adapter(config.platform_adapter, platform_options,
                                         lambda: MockPlatform(self.directory / "assets", platform_options))
        if scope and self.platform is not None:
            from .frozen_platform import FROZEN_ADAPTER
            self.platform=ScopedPlatform(self.platform,scope,request["batch_inputs"],config.execution=="mock",
                brand_level=config.platform_adapter==FROZEN_ADAPTER and config.platform_options.get('discovery_scope')=='same_store')
        image_options=dict(config.image_options)
        if config.image_adapter in {"visual_style_agent.relay_images:RelayImages","visual_style_agent.yingchu_images:YingchuImages"}:image_options["allow_remote_assets"]=config.allow_remote_assets
        self.images = None if config.learning_only or config.collection_only else load_adapter(config.image_adapter, image_options, MockImageBackend)
        self.collect_tool = StructuredTool.from_function(
            self._collect, name="collection_collect", description="Collect one authorized product into the asset store")

    def _collect(self, product_id: str) -> dict:
        self.store.check_cancel(self.job)
        cached = self.store.get(self.job, "products", product_id)
        if cached:
            if file_hash(Path(cached["asset"])) != cached["sha256"]:
                raise AgentError("Collected asset hash mismatch")
            return cached
        if self.platform is None:raise AgentError('Effect runs use frozen Skill evidence and cannot collect products')
        result = Product.model_validate(self.platform.collect(product_id)).model_dump()
        if result["id"] != product_id:
            raise AgentError("Platform returned the wrong product identity")
        if result["is_mock"] != (self.config.execution == "mock"):
            raise AgentError("Adapter/mock provenance mismatch")
        if file_hash(Path(result["asset"]))!=result["sha256"]:
            raise AgentError("Collected asset hash mismatch")
        with Image.open(result["asset"]) as image:
            image.verify()
        self.store.put(self.job, "products", product_id, result)
        return result

    def collect(self, product_id: str) -> dict:
        with self.store.node(self.job,"collect/"+product_id,"tool",{"product_id":product_id},product_id=product_id) as node:
            if self.config.learning_optimization:
                from .learning_optimization import assert_training_isolation
                assert_training_isolation(self.config,{'product_id':product_id})
            result=self.collect_tool.invoke({"product_id":product_id});node.result=result
            return result

    def confirm_generated(self, stage: str, payload: dict, result: dict):
        with self.store.node(self.job,stage+"/verify-output","check",{"payload":payload,"result":result}) as node:
            checked=self._confirm_generated(stage,payload,result);node.result=checked
            return checked

    def _confirm_generated(self, stage: str, payload: dict, result: dict):
        receipt=self.store.get(self.job,"image_operations",stage)
        if not receipt or receipt["status"]!="succeeded" or receipt.get("input_hash")!=digest(payload):
            raise AgentError("Generation has no matching successful image tool receipt")
        if result!=receipt["result"]:
            raise AgentError("Model output differs from the image tool receipt")
        self.validate_generation_inputs(payload)
        return validate_images(result,payload["plan"],Path(receipt["directory"]),self.config.execution=="mock")

    def validate_generation_inputs(self, payload: dict):
        if not any(r["sha256"]==payload["loaded_hash"] for r in self.store.records(self.job,"load_receipts")):
            raise AgentError("Image tool needs a durable loaded skill receipt")
        assets=list(payload["reference_images"])
        if payload.get("target_asset"):
            assets.append(payload["target_asset"])
        for asset in assets:
            if file_hash(Path(asset["path"]))!=asset["sha256"]:
                raise AgentError("Frozen generation input changed")

    def generate(self, stage: str, payload: dict):
        with self.store.node(self.job,stage+"/image-tool","tool",payload) as node:
            result=self._generate(stage,payload);node.result=result
            return result

    def _generate(self, stage: str, payload: dict):
        if self.pipeline_owner:
            from .pipeline_workers import authorize
            authorize(self.store,self.job,self.pipeline_owner,'render')
        if self.config.learning_only:raise AgentError("Image generation is disabled for learning-only runs")
        self.store.check_cancel(self.job)
        self.validate_generation_inputs(payload)
        prior = self.store.get(self.job, "image_operations", stage)
        if prior and prior["status"] == "succeeded":
            self.confirm_generated(stage,payload,prior["result"])
            return {"content":[{"type":"text", "text":canonical(prior["result"])}], "details":prior["result"]}
        if prior and prior.get("input_hash")!=digest(payload):
            raise AgentError("Image operation reused with different inputs")
        if prior and self.config.execution != "mock" and not prior.get("retry_authorized"):
            raise NeedsInput("uncertain_external", "Image operation started without durable result; reconcile before retry")
        if self.config.image_adapter in {'visual_style_agent.relay_images:RelayImages','visual_style_agent.yingchu_images:YingchuImages'} and os.environ.get('VSA_RELAY_LIVE_ENABLED')=='1' and not self.config.image_budget:
            raise NeedsInput('model_budget_unknown','Live image generation needs an explicit image price and shared monetary budget')
        if self.config.learning_optimization and self.config.image_budget:
            from .learning_optimization import check_image_budget
            check_image_budget(self.store,self.job,self.config,stage)
        if self.config.image_set_version:self.store.consume(self.job,'tool_calls',self.config.limits.tool_calls)
        if hasattr(self.images,"preflight"):self.images.preflight(payload)
        cost_call=None
        if self.config.image_budget:
            from .model_budget import ModelLedger
            model=getattr(self.images,'model',self.config.image_budget.model_id)
            if model!=self.config.image_budget.model_id:raise AgentError('Image price model differs from backend')
            cost_call='image-'+uuid4().hex
            ModelLedger(self.store).reserve(self.job,cost_call,stage,model,0,0,self.config.model_budget,self.config.limits,image_amount=self.config.image_budget.amount_per_operation)
        else:
            from .model_budget import ModelLedger
            ModelLedger(self.store).consume_image(self.job,self.config.limits.image_calls)
        attempt=prior.get("attempt",0)+1 if prior else 0
        if prior:
            self.store.put(self.job,"image_operation_history",f"{stage}:{prior.get('attempt',0)}",prior)
        directory=self.directory/"outputs"/(stage if not attempt else f"{stage}-retry-{attempt}")
        operation={"stage":stage,"status":"running","input_hash":digest(payload),"payload":payload,"attempt":attempt,
                   "operation_id":f"{self.job}:{stage}:{attempt}","directory":str(directory)}
        if cost_call:operation['cost_call_id']=cost_call
        self.store.put(self.job, "image_operations", stage, operation)
        context=ImageOperationContext(self,stage,operation)
        try:
            if "context" in inspect.signature(self.images.generate).parameters:
                result=self.images.generate(payload,directory,context=context)
            else:
                result=self.images.generate(payload,directory)
        except NeedsInput:
            raise
        except Exception as error:
            from .domain import Cancelled
            if isinstance(error,Cancelled):
                raise
            raise NeedsInput("uncertain_external",f"Image request has no durable result: {error}") from error
        result=validate_images(result,payload["plan"],directory,self.config.execution=="mock")
        operation.update(status="succeeded",result=result)
        self.store.put(self.job, "image_operations", stage, operation)
        self.settle_image_cost(operation)
        self.store.check_cancel(self.job)
        return {"content":[{"type":"text", "text":canonical(result)}], "details":result}

    def settle_image_cost(self,operation):
        if not operation.get('cost_call_id'):return
        from .model_budget import ModelLedger
        usage={'cost':'0','billing_unit':self.config.model_budget.currency} if self.config.execution=='mock' else operation.get('external_state',{}).get('usage',{})
        ModelLedger(self.store).settle(self.job,operation['cost_call_id'],usage | {'model':self.config.image_budget.model_id})

    def reconcile(self, stage: str, manual: dict | None=None, note: str="", retry_failed: bool=False, retry_unknown: str | None=None, recover_submission: str | None=None):
        prior=self.store.get(self.job,"image_operations",stage)
        if not prior or prior["status"] not in {"running","failed"}:
            raise AgentError("Image operation is not awaiting reconciliation")
        if recover_submission is not None:
            if recover_submission!=prior['operation_id'] or prior['status']!='running' or prior.get('external_id') or manual is not None or retry_failed or retry_unknown is not None or not isinstance(note,str) or not note.strip() or len(note)>1000:
                raise AgentError('Submission recovery needs the exact unidentified operation ID and an explicit note')
            recover=getattr(self.images,'recover_submission',None)
            if not recover:raise AgentError('This backend cannot recover a submission idempotently')
            self.store.check_cancel(self.job)
            context=ImageOperationContext(self,stage,prior)
            try:recover(prior,context=context)
            except NeedsInput as error:
                if error.reason!='image_pending':raise
            except Exception:
                self.store.event(self.job,stage,'image_submission_recovery_uncertain',{'operation_id':prior['operation_id']})
                raise
            self.store.event(self.job,stage,'image_submission_recovered' if prior.get('external_id') else 'image_submission_recovery_uncertain',{'operation_id':prior['operation_id'],'note':note})
            return prior
        if retry_unknown is not None:
            if retry_unknown!=prior['operation_id'] or retry_failed or manual is not None or prior['status']!='running' or prior.get('external_id') or not isinstance(note,str) or not note.strip() or len(note)>1000:
                raise AgentError('Unknown image retry requires explicit authorization, a note and no known task ID')
            if prior.get('cost_call_id'):
                from .model_budget import ModelLedger
                ledger=ModelLedger(self.store)
                try:ledger.settle(self.job,prior['cost_call_id'],{})
                except NeedsInput as error:
                    if error.reason!='model_budget_unknown':raise
                ledger.allow_unknown(self.job,prior['cost_call_id'],note)
            prior.update(retry_authorized=True,reconciliation_note=note,unknown_retry_authorized=True)
            self.store.put(self.job,'image_operations',stage,prior)
            self.store.event(self.job,stage,'unknown_image_retry_authorized',{'operation_id':prior['operation_id'],'note':note,'original_outcome_unknown':True})
            return prior
        if manual is not None:
            if not isinstance(manual,dict) or not note.strip() or manual.get("operation_id")!=prior["operation_id"] or "result" not in manual:
                raise AgentError("Manual reconciliation needs the current operation ID and a note")
            outcome={"status":"succeeded","result":manual["result"]}
        elif prior["status"]=="failed":
            outcome={"status":"failed"}
        else:
            query=getattr(self.images,"query",None)
            if not query:
                raise AgentError("Adapter cannot query; provide a verified manual result manifest")
            outcome=query(dict(prior),Path(prior["directory"]))
        if not isinstance(outcome,dict) or outcome.get("status") not in {"running","failed","succeeded"}:
            raise AgentError("Unknown reconciliation status")
        if outcome["status"]=="succeeded" and "result" not in outcome:
            raise AgentError("Successful reconciliation needs an output manifest")
        if outcome.get("external_state") is not None:prior["external_state"]=outcome["external_state"]
        if outcome["status"]=="succeeded":
            result=validate_images(outcome["result"],prior["payload"]["plan"],Path(prior["directory"]),self.config.execution=="mock")
            prior.update(status="succeeded",result=result,reconciliation_note=note or "adapter query")
        elif outcome["status"]=="failed":
            prior.update(status="failed",retry_authorized=retry_failed)
        elif outcome["status"]!="running":
            raise AgentError("Unknown reconciliation status")
        self.store.put(self.job,"image_operations",stage,prior)
        self.store.event(self.job,stage,"image_reconciled",{"status":prior["status"],"manual":manual is not None,
                                                           "retry_authorized":prior.get("retry_authorized",False)})
        if prior['status'] in {'succeeded','failed'}:self.settle_image_cost(prior)
        return prior
