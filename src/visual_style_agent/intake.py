from __future__ import annotations

import json
import time
import unicodedata
import uuid
from io import BytesIO
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit, unquote

from PIL import Image

from .domain import AggregateBudget, AgentError, BatchItem, BatchSubmission
from .storage import Store, atomic_write, canonical, digest, file_hash


def normalized(value: str) -> str:
    return " ".join(unicodedata.normalize("NFKC",value).casefold().split())


def canonical_url(value: str) -> str:
    parts=urlsplit(value)
    if parts.scheme not in {"http","https","mock"} or not parts.hostname or parts.username or parts.password:
        raise AgentError("Expected a public product URL or an explicit mock fixture URL")
    from .platforms.registry import identify
    link=identify(value)
    if link:return link["canonical_url"]
    query=sorted((k,v) for k,v in parse_qsl(parts.query,keep_blank_values=True)
                 if not k.casefold().startswith("utm_") and k.casefold() not in {"gclid","fbclid"})
    return urlunsplit((parts.scheme.lower(),parts.netloc.lower(),parts.path or "/",urlencode(query),""))


def freeze_image(root: Path, value: str) -> str:
    with Image.open(Path(value).expanduser()) as source:
        data=BytesIO();source.convert("RGB").save(data,format="PNG")
    import hashlib
    content=data.getvalue()
    destination=root/"intake"/"assets"/(hashlib.sha256(content).hexdigest()+".png")
    if not destination.exists():
        atomic_write(destination,content)
    return str(destination.resolve())


class Intake:
    def __init__(self, store: Store):
        self.store=store

    def prepare(self, source: dict | str, execution: str):
        if isinstance(source,str):
            source={"kind":"url" if urlsplit(source).scheme in {"http","https","mock"} else "text","value":source}
            if source["kind"]=="text":source["role"]="brief"
        item=BatchItem.model_validate(source).model_dump()
        if not item["value"].strip():
            raise AgentError("Input must not be blank")
        if item["kind"]=="url":
            item["value"]=canonical_url(item["value"])
        elif item["kind"]=="image":
            item["value"]=freeze_image(self.store.root,item["value"])
            actual=file_hash(Path(item["value"]))
            if item["asset_sha256"] and item["asset_sha256"]!=actual:
                raise AgentError("Frozen intake image changed")
            item["asset_sha256"]=actual
        evidence=[]
        if item["kind"]=="url":
            from .platforms.registry import identify
            link=identify(item["value"])
            if link:
                if item.get("product_id") and item["product_id"]!=link["product_id"]:
                    raise AgentError("Declared product ID disagrees with the Tmall URL")
                item["product_id"]=link["product_id"]
                evidence.append({"source":link["platform"]+"_url_parameter_unverified","value":link["product_id"]})
        parts=urlsplit(item["value"])
        path=[unquote(p) for p in parts.path.split("/") if p]
        if item["kind"]=="url" and parts.scheme=="mock" and parts.hostname=="catalog" and len(path)==3:
            if execution!="mock":raise AgentError("Mock identity is unavailable in custom execution")
            if not item["brand"]:
                item["brand"]={"namespace":"mock","id":normalized(path[0]),"name":path[0]}
            item["category"]=item["category"] or path[1]
            item["product_id"]=item["product_id"] or path[2]
            evidence.append({"source":"mock_fixture","value":item["value"]})
        if item["brand"]:
            evidence.append({"source":"fixture_metadata" if any(e["source"]=="mock_fixture" for e in evidence) else "user_declared","value":item["brand"]})
        return item,evidence

    def budget(self, scope: str, ident: str, limits: dict):
        for kind,ceiling in limits.items():
            self.store.db.execute("INSERT OR IGNORE INTO budget_accounts(scope,id,kind,ceiling) VALUES(?,?,?,?)",(scope,ident,kind,ceiling))

    def brand(self, hint: dict):
        db=self.store.db
        namespace=normalized(hint["namespace"])
        name=normalized(hint.get("name") or "")
        external=(hint.get("id") or "").strip()
        keys=([("id",external)] if external else [])+([("name",name)] if name else [])
        if not namespace or not keys:raise AgentError("Brand ID or name is required")
        found={row[0] for kind,value in keys if (row:=db.execute(
            "SELECT brand_id FROM brand_keys WHERE namespace=? AND kind=? AND value=?",(namespace,kind,value)).fetchone())}
        if len(found)>1:raise AgentError("Brand ID conflicts with the registered alias")
        ident=next(iter(found)) if found else "brand-"+digest([namespace,keys[0]])[:20]
        db.execute("INSERT OR IGNORE INTO brands VALUES(?,?)",(ident,(hint.get("name") or external).strip()))
        for kind,value in keys:
            db.execute("INSERT OR IGNORE INTO brand_keys VALUES(?,?,?,?)",(namespace,kind,value,ident))
        task="task-"+digest(ident)[:20]
        db.execute("INSERT OR IGNORE INTO brand_tasks VALUES(?,?,?)",(task,ident,time.time()))
        return ident,task

    def group(self, item_id: str, batch_id: str, item: dict, evidence: list, submission: dict, *, reserved_run_id=None):
        db=self.store.db
        category=normalized(item.get("category") or "")
        if not item.get("brand") or not category or (item["kind"]=="image" and item["role"]=="reference" and not item.get("product_id")):
            db.execute("UPDATE batch_items SET data=?,status='needs_identity',reason=? WHERE id=?",
                       (canonical(item),"brand_category_or_product_identity_required",item_id))
            return
        try:
            brand_id,task_id=self.brand(item["brand"])
        except AgentError as error:
            db.execute("UPDATE batch_items SET data=?,status='needs_identity',reason=? WHERE id=?",(canonical(item),str(error),item_id))
            return
        limits=submission["task_budget"] or AggregateBudget().model_dump()
        current={r["kind"]:r["ceiling"] for r in db.execute("SELECT kind,ceiling FROM budget_accounts WHERE scope='task' AND id=?",(task_id,))}
        if current and submission["task_budget"] is not None and current!=limits:
            db.execute("UPDATE batch_items SET data=?,status='invalid',reason=? WHERE id=?",(
                canonical(item),"Task budget is already frozen; use queue-budget explicitly",item_id))
            return
        self.budget("task",task_id,limits)
        series=normalized(item["series"]);substyle=normalized(item["substyle"])
        scope="scope-"+digest([task_id,category,series,substyle])[:20]
        db.execute("INSERT OR IGNORE INTO learning_scopes VALUES(?,?,?,?,?)",(scope,task_id,category,series,substyle))
        item.update(category=category,series=series,substyle=substyle)
        # Explicit product IDs unite variants. URL fallback is recorded, never presented as verified SKU identity.
        basis=[normalized(item["brand"]["namespace"]),item["product_id"]] if item.get("product_id") else item["value"]
        v2=submission['config'].get('production_workflow_version')==2
        identity_config=submission['config'] if v2 else {key:value for key,value in submission['config'].items()
            if key not in {'production_workflow_version','max_redo_rounds','store_skill_name'}}
        key=digest([item["kind"] if not item.get("product_id") else "product",basis,item["role"],
                    submission["mode"],submission["brief"],identity_config])
        evidence.append({"source":"product_id" if item.get("product_id") else "canonical_input","value":basis})
        duplicate=db.execute("""SELECT i.id,i.run_id FROM batch_items i JOIN runs r ON r.id=i.run_id
          WHERE i.scope_id=? AND i.product_key=? AND i.status='grouped'
          AND r.status NOT IN ('cancelled','failed') ORDER BY r.created_at,i.position LIMIT 1""",(scope,key)).fetchone()
        if duplicate and not v2 and not reserved_run_id and not submission['config'].get('collection_only'):
            db.execute("""UPDATE batch_items SET data=?,status='duplicate',reason=NULL,brand_id=?,scope_id=?,
              product_key=?,run_id=?,evidence=?,duplicate_of=? WHERE id=?""",
              (canonical(item),brand_id,scope,key,duplicate["run_id"],canonical(evidence),duplicate["id"],item_id))
            return
        # Merge only within an unstarted batch/scope/config. Cross-batch runs keep exact budget attribution.
        run=db.execute("""SELECT id FROM runs WHERE batch_id=? AND scope_id=? AND config=? AND mode=?
          AND status=? AND snapshot IS NULL ORDER BY created_at LIMIT 1""",
          (batch_id,scope,canonical(submission["config"]),submission["mode"],'waiting_input' if v2 else 'queued')).fetchone()
        if v2 and item['role']=='reference':run=None
        if reserved_run_id:run=None
        run_id=run[0] if run else reserved_run_id or "run-"+uuid.uuid4().hex[:20]
        if not run:
            db.execute("""INSERT INTO runs(id,task_id,scope_id,batch_id,config,mode,brief,status,reason,created_at)
              VALUES(?,?,?,?,?,?,?,?,?,?)""",(run_id,task_id,scope,batch_id,canonical(submission["config"]),submission["mode"],submission["brief"],
              'waiting_input' if v2 else 'queued','production_start' if v2 else None,time.time()))
        db.execute("""UPDATE batch_items SET data=?,status='grouped',reason=NULL,brand_id=?,scope_id=?,
          product_key=?,run_id=?,evidence=?,duplicate_of=NULL WHERE id=?""",
          (canonical(item),brand_id,scope,key,run_id,canonical(evidence),item_id))

    def submit(self, request: BatchSubmission | dict, key: str | None=None, *, run_id=None):
        submission=BatchSubmission.model_validate(request).model_dump()
        if run_id and len(submission['items'])!=1:raise AgentError('A reserved task ID requires exactly one input')
        batch_id=key or "batch-"+uuid.uuid4().hex[:20]
        if not batch_id.replace("-","").replace("_","").isalnum():raise AgentError("Invalid batch key")
        fingerprint=digest(submission)
        prior=self.store.db.execute("SELECT request_hash FROM batches WHERE id=?",(batch_id,)).fetchone()
        if prior:
            if prior[0]!=fingerprint:raise AgentError("Batch key reused with different input")
            return batch_id
        prepared=[]
        for source in submission["items"]:
            try:
                data,evidence=self.prepare(source,submission["config"]["execution"])
                prepared.append((source,data,evidence,None))
            except (AgentError,ValueError,OSError) as error:
                prepared.append((source,None,[],str(error)))
        with self.store.transaction():
            # Recheck under the write lock for two simultaneous submissions with the same key.
            prior=self.store.db.execute("SELECT request_hash FROM batches WHERE id=?",(batch_id,)).fetchone()
            if prior:
                if prior[0]!=fingerprint:raise AgentError("Batch key reused with different input")
                return batch_id
            self.store.db.execute("INSERT INTO batches VALUES(?,?,?,?)",(batch_id,fingerprint,canonical(submission),time.time()))
            self.budget("batch",batch_id,submission["budget"])
            for position,(source,data,evidence,error) in enumerate(prepared):
                item_id=f"{batch_id}-item-{position+1}"
                self.store.db.execute("INSERT INTO batch_items(id,batch_id,position,source,status,reason) VALUES(?,?,?,?,?,?)",
                    (item_id,batch_id,position,canonical(source),"invalid" if error else "received",error))
                if data:self.group(item_id,batch_id,data,evidence,submission,reserved_run_id=run_id)
        return batch_id

    def identify(self, item_id: str, changes: dict):
        row=self.store.db.execute("SELECT * FROM batch_items WHERE id=?",(item_id,)).fetchone()
        if not row or row["status"] not in {"needs_identity","invalid"}:
            raise AgentError("Only unresolved input can be identified")
        submission=json.loads(self.store.db.execute("SELECT request FROM batches WHERE id=?",(row["batch_id"],)).fetchone()[0])
        base=json.loads(row["data"] or row["source"])
        if isinstance(base,str):base={"value":base}
        if not isinstance(base,dict):raise AgentError("Invalid raw input needs a replacement item")
        item,evidence=self.prepare(base | changes,submission["config"]["execution"])
        with self.store.transaction():
            current=self.store.db.execute("SELECT * FROM batch_items WHERE id=?",(item_id,)).fetchone()
            if current["status"]!=row["status"] or current["data"]!=row["data"]:
                raise AgentError("Input identity changed concurrently; reload before correcting it")
            self.group(item_id,row["batch_id"],item,evidence,submission)
        return dict(self.store.db.execute("SELECT id,status,reason,run_id FROM batch_items WHERE id=?",(item_id,)).fetchone())

    def alias(self, task_id: str, value: str, namespace: str="user"):
        with self.store.transaction():
            task=self.store.db.execute("SELECT brand_id FROM brand_tasks WHERE id=?",(task_id,)).fetchone()
            if not task or not normalized(value):raise AgentError("Known task and nonblank alias are required")
            key=(normalized(namespace),"name",normalized(value))
            old=self.store.db.execute("SELECT brand_id FROM brand_keys WHERE namespace=? AND kind=? AND value=?",key).fetchone()
            if old and old[0]!=task[0]:raise AgentError("Alias already belongs to another brand")
            self.store.db.execute("INSERT OR IGNORE INTO brand_keys VALUES(?,?,?,?)",(*key,task[0]))
