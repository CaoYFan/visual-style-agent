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
from .tmall import product_link
from .workbench_history import WorkbenchHistory


SKILL_RECORDS = ("skill_artifacts", "codex_skill_exports", "store_skill_exports", "accepted_store_skill_exports")
CAPTURE_REASONS = PLATFORM_ACCESS_PAUSES | {"login", "captcha", "platform_budget", "platform_timeout", "platform_connection", "resource_busy", "needs_evidence"}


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
        return "validate"
    if name in {"seed", "reference", "synthesize", "learning_changes"}:
        return "learn"
    if name in {"package", "reuse", "learning_review"}:
        return "skill"
    if name in {"task_input", "production_input", "analyze_target", "generate", "retry_input", "set_plan", "set_select", "set_advance"}:
        return "generate"
    if name in {"review", "notify", "wait", "changes", "set_finish", "set_review"}:
        return "review"
    return None


def public_product_id(row):
    item=json.loads(row['data'] or '{}')
    link=product_link(item.get('value',''))
    return 'tmall:'+link['product_id'] if link else item.get('product_id')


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

    def job_summary(self, job):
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
            if job['status']=='completed' and (shortfall:=self.shortfall(ident)):collection_state['shortfall']=shortfall
        return {key:job[key] for key in ("id", "brand", "category", "status", "reason", "next_run_at")} | {
            "updated_at":last or job["created_at"], "active_phase":phase,
            "is_mock":job["config"].get("execution") == "mock",
            "collection_only":bool(job['config'].get('collection_only')),
        } | collection_state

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

    def overview(self):
        jobs = self.jobs()
        job_ids = {job['id'] for job in jobs}
        from .workbench_collection import ROWS, item_state, queued
        positions={row['id']:index for index,row in enumerate(queued(self.store))}
        submissions=self.store.db.execute(ROWS+""" AND i.run_id IS NULL AND i.status!='removed'
            ORDER BY c.created_at,i.position,i.id""").fetchall()
        pending=[{'kind':'item','batch_id':row['batch_id'],'status':row['status'],'reason':row['reason'],
            'collection_only':True,'product_id':public_product_id(row)}
            | item_state(self.store,row,positions) for row in submissions]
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
            elif self.real_only and row.get('run_id') not in job_ids:continue
            pending.append(public)
        prompted = set()
        for _,resource,manual,public in sorted(collection_checks,key=lambda row:(row[0],row[3]['item_id'])):
            public['manual_verification'] = bool(manual and resource not in prompted)
            if public['manual_verification']:prompted.add(resource)
            pending.append(public)
        return {'cursor':self.service.cursor(), 'jobs':[self.job_summary(job) for job in jobs], 'pending':pending}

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
            state = read_checkpoint(directory / "reference-set-progress.json", directory)
            seed = read_checkpoint(directory / ".reference-set-seed.json", directory).get("product")
            candidate_receipts = state.get("products", [])
            if seed:
                candidate_receipts = [seed, *candidate_receipts]
                from .tmall_discovery import discovery_path
                options = config.get("platform_options", {}) | {"seed_url":request.get("seed", ""), "asset_directory":str(directory)}
                try:
                    discovered = read_checkpoint(discovery_path(options), directory)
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
                public_id='tmall:'+receipt['product_id']
            source_url = product.get("source_url") or ""
            rows.append({"id":public_id,"title":receipt.get("title") if bound else None,"category":product["category"],
                         "source_url":source_url if re.match(r"https?://", source_url) else None,
                         "image_count":len(gallery) if bound else coverage, "cover":cover,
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

    def detail(self, ident, include_images=False):
        job = self.job(ident)
        collection = self.collection(job, include_images)
        public = self.job_summary(job)
        if not job["request"]:
            return public | {"collection":collection, "phases":{}, "images":[], "skills":[],
                             "learning_only":bool(job["config"].get("learning_only"))}
        recent = {}
        for node in nodes(self.store, ident, job["config"]):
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
        artifacts = self.service.artifacts(ident)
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
        return public | {"collection":collection,"phases":phases,"images":images,"skills":self.skills([job], include_reused=True),
                         "learning_only":bool(job["config"].get("learning_only")), "reused":bool(job["request"].get("skill_artifact")), "delivery":delivery} | collection_recovery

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
            for kind in SKILL_RECORDS[1:]:
                query = self.store.db.execute("SELECT key,data FROM records WHERE job=? AND kind=? ORDER BY key", (ident,kind))
                preferred.update((row["key"],json.loads(row["data"])) for row in query)
            cover = next((row["cover"] for row in self.collection(job)["products"] if row["cover"]), None)
            for record in sorted(runtime, key=lambda r:r.get("revision", 0), reverse=True):
                sha = record["sha256"]
                inherited = reused.get("sha256") == sha
                if (inherited and not include_reused) or sha in seen:
                    continue
                seen.add(sha)
                item = preferred.get(sha, record)
                filename = Path(item["archive"]).name
                status = "approved" if item.get("accepted") or sha in approvals or self.store.get(ident, "accepted_skills", sha) else reviews.get(sha,"generated")
                cards.append({
                    "id":item["sha256"],"source_id":ident,"name":item.get("name") or filename.removesuffix(".skill"),
                    "brand":job["brand"],"category":job["category"],"version":item.get("version",record.get("revision")),
                    "status":"reused" if inherited else status,"is_mock":record.get("is_mock",job["config"].get("execution") == "mock"),
                    "filename":filename,"download":artifact_url(ident,item["sha256"]),"cover":cover,
                })
        return cards + self.history.index().get('skills', []) if jobs is None else cards

    def albums(self):
        albums = list(self.history.index().get('albums', []))
        for job in self.jobs():
            if job['config'].get('execution') != 'custom':continue
            ident = job['id']
            title = job['brand'] or ident
            images = [row | {'caption':f'{title} 效果图 {i}'} for i,row in enumerate(
                (row for row in self.service.artifacts(ident) if row['kind']=='image'), 1)]
            if images:
                albums.append({'id':'generated-'+ident, 'title':title, 'kind':'generated', 'source':ident,
                    'groups':[{'title':'生成效果图', 'images':images}]})
            capture = self.collection(job, include_images=True)
            groups = [{'title':p['title'] or p['id'], 'source_url':p['source_url'], 'images':[image | {'caption':p['title'] or p['id']}
                for image in p['images']]} for p in capture['products'] if p['images']]
            if groups:albums.append({'id':'capture-'+ident, 'title':title, 'kind':'capture', 'source':ident, 'groups':groups})
        return albums

    def skill_text(self, ident, sha):
        archived = next((card for card in self.history.index().get('skills', [])
            if card['source_id']==ident and card['id']==sha), None)
        card = archived or next((card for card in self.skills([self.job(ident)], include_reused=True) if card["id"] == sha), None)
        if not card:
            raise ServiceError(404, "找不到这个 Skill")
        try:
            archive = self.history.file(sha+'.skill') if archived else self.service.artifact(ident, sha)
            with zipfile.ZipFile(archive) as bundle:
                entries = [entry for entry in bundle.infolist() if re.fullmatch(r"(?:[a-z0-9-]+/)?SKILL\.md", entry.filename)]
                if len(entries) != 1 or entries[0].file_size > 1_000_000:
                    raise ServiceError(422, "Skill 正文超出预览范围，可下载包查看")
                text = bundle.read(entries[0]).decode("utf-8")
        except (zipfile.BadZipFile, UnicodeError, OSError) as error:
            raise ServiceError(422, "Skill 正文暂不可预览") from error
        return {"skill":card,"markdown":text}
