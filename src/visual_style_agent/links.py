from __future__ import annotations

from .platforms import registry
import http.client
import ipaddress
import json
import os
import socket
import ssl
import subprocess
import sys
import threading
import time
import uuid
from contextlib import ExitStack
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin, urlsplit, quote

from .domain import AgentError, BatchItem, BatchSubmission, LinkVerdict, NeedsInput, PLATFORM_ACCESS_PAUSES, PLATFORM_ACCOUNT_PAUSES
from .intake import Intake, canonical_url, normalized
from .storage import Store, canonical, digest


class PageMetadata(HTMLParser):
    def __init__(self):
        super().__init__();self.capture=False;self.title=False;self.text="";self.titles=[];self.scripts=[]

    def handle_starttag(self, tag, attrs):
        attributes=dict(attrs)
        if tag=="script" and attributes.get("type","").casefold()=="application/ld+json":self.capture=True;self.text=""
        if tag=="title":self.title=True

    def handle_data(self, data):
        if self.capture:self.text+=data
        if self.title:self.titles.append(data)

    def handle_endtag(self, tag):
        if tag=="script" and self.capture:self.scripts.append(self.text);self.capture=False
        if tag=="title":self.title=False


def public_addresses(host: str, port: int):
    if host.casefold().endswith((".invalid",".localhost",".local")) or host.casefold()=="localhost":
        raise AgentError("Host is reserved or local")
    addresses=list(dict.fromkeys(r[4][0] for r in socket.getaddrinfo(host,port,type=socket.SOCK_STREAM)))
    if not addresses or any(not ipaddress.ip_address(address).is_global for address in addresses):
        raise AgentError("Private, loopback, link-local and reserved addresses are not allowed")
    return addresses


class PinnedHTTPS(http.client.HTTPSConnection):
    def __init__(self, host, address, port):
        super().__init__(host,port,timeout=2);self.address=address

    def connect(self):
        sock=socket.create_connection((self.address,self.port),self.timeout)
        self.sock=self._context.wrap_socket(sock,server_hostname=self.host)


def fetch_page(url: str, resolver=public_addresses):
    parts=urlsplit(url);port=parts.port or (443 if parts.scheme=="https" else 80)
    if port not in {80,443}:raise AgentError("Only HTTP/HTTPS web ports are supported")
    addresses=resolver(parts.hostname,port)
    connection=PinnedHTTPS(parts.hostname,addresses[0],port) if parts.scheme=="https" else http.client.HTTPConnection(addresses[0],port,timeout=2)
    path=quote(parts.path or "/",safe="/%:@!$&'()*+,;=-._~")+("?"+quote(parts.query,safe="=&%:/?@!$'()*+,;~-._") if parts.query else "")
    try:
        connection.request("GET",path,headers={"Host":parts.netloc,"User-Agent":"VisualStyle-LinkValidator/1","Accept":"text/html,application/ld+json"})
        response=connection.getresponse()
        return response.status,dict((k.lower(),v) for k,v in response.getheaders()),response.read(131073)
    finally:connection.close()


def product_metadata(value):
    if isinstance(value,list):
        for item in value:
            found=product_metadata(item)
            if found:return found
    elif isinstance(value,dict):
        types=value.get("@type",[])
        if "Product" in ([types] if isinstance(types,str) else types):
            brand=value.get("brand")
            name=brand.get("name") if isinstance(brand,dict) else brand
            category=value.get("category")
            if isinstance(name,str) and isinstance(category,str):
                result={"brand":{"namespace":"web","name":name},"category":category}
                ident=value.get("productID") or value.get("sku")
                if isinstance(ident,(str,int)):result["product_id"]=str(ident)
                return result
        if "@graph" in value:return product_metadata(value["@graph"])
    return {}


def probe_url(value: str, fetch=fetch_page):
    try:
        url=canonical_url(value)
        from .platforms import registry
        product=registry.identify(url)
        if product is None:
            # Preserve legacy rejection of malformed product paths on the original host.
            registry.bundled()[registry.LEGACY].module("adapter").product_link(url)
        parts=urlsplit(url)
        if parts.scheme=="mock":
            path=[p for p in parts.path.split("/") if p]
            return {"status":"valid" if parts.hostname=="catalog" and len(path)==3 else "invalid",
                    "reason":"mock_fixture","final_url":url,"http_status":None,"identity":{}}
        if parts.hostname.casefold().endswith((".invalid",".localhost",".local")) or parts.hostname.casefold()=="localhost":
            raise AgentError("Host is reserved or local")
        seen=set()
        for _ in range(4):
            if url in seen:raise AgentError("Redirect loop")
            seen.add(url)
            status,headers,body=fetch(url)
            if status in {301,302,303,307,308}:
                if not headers.get("location"):raise AgentError("Redirect has no destination")
                url=canonical_url(urljoin(url,headers["location"]))
                if urlsplit(url).scheme not in {"http","https"}:raise AgentError("Unsafe redirect scheme")
                continue
            if status in {401,403,407,429}:return {"status":"needs_input","reason":"login_or_access_restricted","http_status":status,"final_url":url,"identity":{}}
            if status in {404,410}:return {"status":"invalid","reason":"page_not_found","http_status":status,"final_url":url,"identity":{}}
            if status<200 or status>=300:return {"status":"error","reason":"http_error","http_status":status,"final_url":url,"identity":{}}
            content_type=headers.get("content-type","").casefold()
            if "html" not in content_type and "json" not in content_type:
                return {"status":"needs_input","reason":"unsupported_page_type","http_status":status,"final_url":url,"identity":{}}
            if len(body)>131072:body=body[:131072]
            page=PageMetadata();page.feed(body.decode("utf-8",errors="replace"))
            title=" ".join(page.titles).casefold()
            if any(term in title for term in ("captcha","verify you are human","人机验证","安全验证","登录","sign in")):
                return {"status":"needs_input","reason":"login_or_verification_page","http_status":status,"final_url":url,"identity":{}}
            identity={}
            for script in ([body.decode("utf-8",errors="replace")] if "json" in content_type else page.scripts):
                try:identity=product_metadata(json.loads(script))
                except (ValueError,TypeError):continue
                if identity:break
            if product and (registry.identify(url)!=product or identity.get("product_id")!=product["product_id"] or not identity.get("brand") or not identity.get("category")):
                return {"status":"needs_input","reason":product["platform"]+"_session_verification_required","http_status":status,"final_url":url,"identity":{}}
            if identity.get("brand"):
                identity["brand"]["namespace"]="web:"+urlsplit(url).hostname.casefold()
            return {"status":"valid","reason":"http_reachable","http_status":status,"final_url":url,"identity":identity}
        raise AgentError("Too many redirects")
    except (AgentError,ValueError) as error:
        return {"status":"invalid","reason":str(error),"identity":{}}
    except (OSError,http.client.HTTPException) as error:
        return {"status":"error","reason":type(error).__name__,"identity":{}}


def isolated_probe(url: str, tmall_options: dict | None=None):
    # An OS process also bounds DNS lookup, which socket timeouts alone cannot cancel.
    if tmall_options is None and urlsplit(url).scheme=="mock":return probe_url(url)
    try:
        completed=subprocess.run([sys.executable,"-B","-m","visual_style_agent.links",url]+(["--tmall"] if tmall_options is not None else []),
            capture_output=True,text=True,timeout=70 if tmall_options is not None else 6,
            input=canonical(tmall_options) if tmall_options is not None else None,
            env=os.environ | {"PYTHONPATH":str(Path(__file__).resolve().parents[1])+os.pathsep+os.environ.get("PYTHONPATH","")})
        if completed.returncode: return {"status":"error","reason":"validator_process_error","identity":{}}
        return json.loads(completed.stdout)
    except subprocess.TimeoutExpired:return {"status":"error","reason":"validation_timeout","identity":{}}


_BUILTIN_LINK_VALIDATOR=isolated_probe


def requeue_collection_links(store, account):
    items=store.db.execute('''SELECT i.id FROM batch_items i JOIN batches b ON b.id=i.batch_id
        JOIN link_checks c ON c.item_id=i.id
        WHERE json_extract(b.request,'$.config.collection_only')=1
        AND json_extract(b.request,'$.config.platform_options.account_id')=?
        AND i.batch_id NOT GLOB 'collection-*' AND i.status='needs_identity' AND c.status='needs_input'
        AND i.reason IN ('login','captcha','platform_restricted','platform_detail_missing')''', (account,)).fetchall()
    store.db.executemany("UPDATE link_checks SET status='pending',owner=NULL,lease_until=NULL,result=NULL WHERE item_id=?",items)
    store.db.executemany("UPDATE batch_items SET status='validating',reason=NULL WHERE id=?",items)
    return {row[0] for row in items}


class Ingress:
    """Public input boundary. Intake remains the deterministic grouping implementation."""
    def __init__(self, store: Store):self.store=store;self.intake=Intake(store)

    def submit(self, request: dict, key: str | None=None):
        submission=BatchSubmission.model_validate(request).model_dump()
        ident=key or "batch-"+uuid.uuid4().hex[:20]
        if not ident.replace("-","").replace("_","").isalnum():raise AgentError("Invalid batch key")
        fingerprint=digest(submission)
        prior=self.store.db.execute("SELECT request_hash FROM batches WHERE id=?",(ident,)).fetchone()
        if prior:
            if prior[0]!=fingerprint:raise AgentError("Batch key reused with different input")
            return ident
        package=registry.for_adapter(submission['config']['platform_adapter'])
        if package and package.config.id!=registry.LEGACY:
            from .platforms.admission import missing_evidence
            missing=missing_evidence(package)
            if not registry.registry_enabled() or os.environ.get(package.config.live_env)!='1' or missing:
                raise AgentError(package.config.display_name+'尚未开放。'+'、'.join(missing))
        if package and registry.registry_enabled():
            submission['config']['platform_options'].update(package.stamp)
        prepared=[]
        for source in submission["items"]:
            try:
                item,evidence=self.intake.prepare(source,submission["config"]["execution"])
                prepared.append((source,item,evidence,None))
            except (AgentError,ValueError,OSError) as error:prepared.append((source,None,[],str(error)))
        with self.store.transaction():
            prior=self.store.db.execute('SELECT request_hash FROM batches WHERE id=?',(ident,)).fetchone()
            if prior:
                if prior[0]!=fingerprint:raise AgentError('Batch key reused with different input')
                return ident
            self.store.db.execute("INSERT INTO batches VALUES(?,?,?,?)",(ident,fingerprint,canonical(submission),time.time()))
            self.intake.budget("batch",ident,submission["budget"])
            for index,(source,item,evidence,error) in enumerate(prepared):
                item_id=f"{ident}-item-{index+1}"
                self.store.db.execute("INSERT INTO batch_items(id,batch_id,position,source,data,status,reason,evidence) VALUES(?,?,?,?,?,?,?,?)",
                    (item_id,ident,index,canonical(source),canonical(item) if item else None,
                     "invalid" if error else "validating" if item["kind"]=="url" else "received",error,canonical(evidence)))
                if error:continue
                if item["kind"]=="url":
                    self.store.db.execute("INSERT INTO link_checks(item_id,status,created_at) VALUES(?,'pending',?)",(item_id,time.time()))
                elif item["role"]=="reference":self.intake.group(item_id,ident,item,evidence,submission)
            self.release_local(ident,submission)
        if submission['config'].get('production_workflow_version')==2:
            from .notify_desktop import notify_links
            notify_links(self.store,ident,submission['config']['execution'])
        return ident

    def release_local(self, batch_id, submission=None):
        submission=submission or json.loads(self.store.db.execute("SELECT request FROM batches WHERE id=?",(batch_id,)).fetchone()[0])
        production_v2=submission['config'].get('production_workflow_version')==2
        for row in list(self.store.db.execute("SELECT * FROM batch_items WHERE batch_id=? AND status='received'",(batch_id,))):
            item=json.loads(row["data"]);hint=item.get("brand") or {}
            if production_v2 and item['role']=='target':
                seeds=list(self.store.db.execute('''SELECT i.data FROM batch_items i JOIN link_checks c ON c.item_id=i.id
                    JOIN runs r ON r.id=i.run_id WHERE i.batch_id=? AND i.status='grouped' AND c.status='valid'
                    AND r.reason='production_start' AND json_extract(i.data,'$.role')='reference' ''',(batch_id,)))
                if len(seeds)==1:
                    seed=json.loads(seeds[0]['data'])
                    item.update({key:seed[key] for key in ('brand','category','series','substyle')})
                    self.intake.group(row['id'],batch_id,item,json.loads(row['evidence'] or '[]'),submission)
                continue
            ids={r[0] for r in self.store.db.execute("SELECT brand_id FROM brand_keys WHERE namespace=? AND ((kind='id' AND value=?) OR (kind='name' AND value=?))",
                (normalized(hint.get("namespace","user")),hint.get("id") or "",normalized(hint.get("name") or "")))}
            if len(ids)!=1:continue
            known=self.store.db.execute("""SELECT 1 FROM batch_items i JOIN learning_scopes s ON s.id=i.scope_id
                WHERE i.batch_id=? AND i.brand_id=? AND i.status='grouped' AND json_extract(i.data,'$.role')='reference'
                AND s.category=? AND s.series=? AND s.substyle=? LIMIT 1""",
                (batch_id,next(iter(ids)),normalized(item.get("category") or ""),normalized(item["series"]),normalized(item["substyle"]))).fetchone()
            if known:self.intake.group(row["id"],batch_id,item,json.loads(row["evidence"] or "[]"),submission)

    def identify(self, item_id: str, changes: dict):
        if set(changes)-{"brand","category","product_id","series","substyle"}:
            raise AgentError("Identity changes cannot replace a validated link; use replace-link")
        check=self.store.db.execute("SELECT status FROM link_checks WHERE item_id=?",(item_id,)).fetchone()
        if check and check[0]!="valid":raise AgentError("Link validation must succeed before identity can enter the production queue")
        with self.store.transaction():
            result=self.intake.identify(item_id,changes)
            batch=self.store.db.execute("SELECT batch_id FROM batch_items WHERE id=?",(item_id,)).fetchone()[0]
            self.release_local(batch)
            return result

    def retry(self, item_id: str):
        with self.store.transaction():
            check=self.store.db.execute("SELECT status FROM link_checks WHERE item_id=?",(item_id,)).fetchone()
            if not check or check[0] not in {"invalid","needs_input","error"}:raise AgentError("Link is not awaiting validation retry")
            self.store.db.execute("UPDATE link_checks SET status='pending',owner=NULL,lease_until=NULL,result=NULL WHERE item_id=?",(item_id,))
            self.store.db.execute("UPDATE batch_items SET status='validating',reason=NULL WHERE id=?",(item_id,))

    def replace(self, item_id: str, changes: dict):
        row=self.store.db.execute("SELECT * FROM batch_items WHERE id=?",(item_id,)).fetchone()
        if not row or row["run_id"]:raise AgentError("Grouped input is frozen; submit a new batch")
        original=json.loads(row["data"]) if row["data"] else {"kind":"url","value":""}
        submission=json.loads(self.store.db.execute("SELECT request FROM batches WHERE id=?",(row["batch_id"],)).fetchone()[0])
        item,evidence=self.intake.prepare(original | changes,submission["config"]["execution"])
        if item["kind"]!="url":raise AgentError("Replace-link accepts a URL input")
        with self.store.transaction():
            current=self.store.db.execute("SELECT run_id FROM batch_items WHERE id=?",(item_id,)).fetchone()
            if current[0]:raise AgentError("Input was grouped while it was being edited")
            self.store.db.execute("UPDATE batch_items SET data=?,status='validating',reason=NULL,evidence=? WHERE id=?",(canonical(item),canonical(evidence),item_id))
            self.store.db.execute("""INSERT INTO link_checks(item_id,status,created_at) VALUES(?,'pending',?)
                ON CONFLICT(item_id) DO UPDATE SET status='pending',token=token+1,owner=NULL,lease_until=NULL,result=NULL""",(item_id,time.time()))


class LinkWorker:
    def __init__(self, root: Path, validator=isolated_probe):
        self.store=Store(root);self.validator=validator;self.owner=uuid.uuid4().hex
        self.next_session_check=0

    def close(self):self.store.close()

    def once(self, mock_only: bool=False, *, collection_worker=None):
        with ExitStack() as browser:
            return self._once(mock_only,collection_worker,browser)

    def _once(self, mock_only, collection_worker, browser):
        from .workbench_verification import KIND, account_key, continue_queued_collection, in_progress, reserve, save

        integrated=collection_worker is not None
        if integrated and self.validator is _BUILTIN_LINK_VALIDATOR:
            from .workbench_collection import check_one
            selected,result=check_one(self,collection_worker)
            if selected:return result
        if not mock_only and time.monotonic()>=self.next_session_check:
            self.next_session_check=time.monotonic()+2
            self.resume_verified_links()
        with self.store.transaction():
            if self.store.db.execute("SELECT COUNT(*) FROM link_checks WHERE status='running' AND lease_until>?",(time.time(),)).fetchone()[0]>=4:return None
            row=self.store.db.execute("""WITH collection_links AS (
                SELECT c.item_id,c.status,c.lease_until,c.created_at,i.position,
                    'account:' || json_extract(b.request,'$.config.platform_options.account_id') AS resource
                FROM link_checks c JOIN batch_items i ON i.id=c.item_id JOIN batches b ON b.id=i.batch_id
                WHERE json_extract(b.request,'$.config.collection_only')=1
                AND c.status IN ('pending','running')
            ) SELECT c.*,i.data,i.batch_id,i.evidence FROM link_checks c JOIN batch_items i ON i.id=c.item_id
                JOIN batches b ON b.id=i.batch_id
                LEFT JOIN collection_links own ON own.item_id=c.item_id
                WHERE (own.item_id IS NULL OR i.batch_id NOT GLOB 'collection-*')
                AND ((c.status='pending' AND COALESCE(json_extract(c.result,'$.retry_at'),0)<=?) OR (c.status='running' AND c.lease_until<?))
                AND NOT EXISTS (SELECT 1 FROM collection_holds h
                    WHERE h.resource='account:' || json_extract(b.request,'$.config.platform_options.account_id'))
                AND NOT EXISTS (SELECT 1 FROM resource_pauses p WHERE p.resource=own.resource)
                AND NOT EXISTS (SELECT 1 FROM leases l WHERE l.resource=own.resource AND l.expires_at>?)
                AND NOT EXISTS (SELECT 1 FROM runs r WHERE r.status IN ('queued','running','cancelling')
                    AND json_extract(r.config,'$.collection_only')=1
                    AND 'account:' || json_extract(r.config,'$.platform_options.account_id')=own.resource)
                AND NOT EXISTS (SELECT 1 FROM collection_links previous WHERE previous.resource=own.resource
                    AND previous.item_id<>c.item_id AND (previous.status='running' AND previous.lease_until>?
                        OR (previous.created_at,previous.position,previous.item_id)<(c.created_at,i.position,c.item_id)))
                AND (?=0 OR json_extract(i.data,'$.value') LIKE 'mock://%')
                AND (?=0 OR (own.resource IS NOT NULL AND COALESCE(json_extract(b.request,
                    '$.config.platform_options.collection_dataset_version'),0)=1)=?)
                ORDER BY c.created_at,i.position,c.item_id LIMIT 1""",
                (time.time(),time.time(),time.time(),time.time(),int(mock_only),int(self.validator is _BUILTIN_LINK_VALIDATOR),int(integrated))).fetchone()
            if not row:return None
            token=row["token"]+1;started=time.time()
            submission=json.loads(self.store.db.execute("SELECT request FROM batches WHERE id=?",(row["batch_id"],)).fetchone()[0])
            options=submission['config']['platform_options']
            attempt=None
            if integrated:
                if in_progress(self.store,options):return None
                attempt=reserve(self.store,options,row['item_id'],automatic=True)
                def release():
                    with self.store.transaction():
                        resource=account_key(options)
                        current=self.store.get(resource,KIND,'current',{})
                        if current.get('id')==attempt['id']:
                            self.store.db.execute('DELETE FROM records WHERE job=? AND kind=? AND key=?',(resource,KIND,'current'))
                browser.callback(release)
            lease_seconds=90 if registry.for_adapter(submission["config"]["platform_adapter"]) else 15
            self.store.db.execute("UPDATE link_checks SET status='running',owner=?,token=?,lease_until=?,attempts=attempts+1,started_at=? WHERE item_id=?",
                                 (self.owner,token,started+lease_seconds,started,row["item_id"]))
        item=json.loads(row["data"])
        config=submission['config'];v2=config.get('production_workflow_version')==2
        collection_only=config.get('collection_only')
        adapter=config['platform_adapter']
        refused=None;session=None;ident=None
        if v2 and config['execution']=='mock' and urlsplit(item['value']).scheme!='mock':refused='unsupported_platform'
        elif v2 and config['execution']!='mock' and adapter!='visual_style_agent.frozen_platform:FrozenPlatform':
            try:
                package=registry.for_adapter(adapter)
                link=registry.identify(item['value'])
                if not package or not link or link['platform']!=package.config.id:refused='unsupported_platform'
                elif config['platform_options'].get('source_mode','browser')!='browser' and not config['platform_options'].get('capture_manifest'):
                    refused='unsupported_platform'
            except (ValueError,AgentError):refused='not_product_page'
        try:
            if refused:result={'status':'invalid','reason':refused,'identity':{}}
            elif self.validator is isolated_probe and submission['config']['platform_adapter']=='visual_style_agent.frozen_platform:FrozenPlatform':
                from .frozen_platform import FrozenPlatform
                result=FrozenPlatform(submission['config']['platform_options']).validate_url(item['value'])
            elif self.validator is isolated_probe and registry.for_adapter(submission["config"]["platform_adapter"]):
                account=submission["config"]["platform_options"].get("account_id")
                paused=account and self.store.db.execute("SELECT reason FROM resource_pauses WHERE resource=?",("account:"+str(account),)).fetchone()
                held=account and self.store.db.execute("SELECT 1 FROM collection_holds WHERE resource=?",("account:"+str(account),)).fetchone()
                options={'session_directory':str(self.store.root/'platform-sessions')} | submission['config']['platform_options']
                reason='resource_busy' if held else paused[0] if paused else None
                if (v2 or account) and not reason and not options.get('capture_manifest'):
                    from .browser_session import session_status
                    observed=session_status(options)
                    if (observed.get('restricted_until') or 0)>time.time():
                        reason='platform_restricted'
                    elif observed.get('reason') in (PLATFORM_ACCOUNT_PAUSES if collection_only else PLATFORM_ACCESS_PAUSES) or (
                        v2 and observed['status']!='authenticated'):
                        reason=observed.get('reason') or 'login'
                if collection_only:options['collection_auth_check']=True
                if reason:result={'status':'needs_input','reason':reason,'identity':{}}
                elif integrated:
                    from .browser_session import ChromiumSession
                    session=browser.enter_context(ChromiumSession(options))
                    result=registry.collector(options).validate_url(item['value'],session=session)
                else:result=isolated_probe(item['value'],options)
            else:result=self.validator(item["value"])
        except NeedsInput as error:
            result={'status':'needs_input','reason':error.reason,'identity':{}}
            if error.retry_at is not None:result['retry_at']=error.retry_at
        except Exception as error:result={"status":"error","reason":type(error).__name__,"identity":{}}
        try:result=LinkVerdict.model_validate(result).model_dump(exclude_none=True)
        except ValueError:result={"status":"error","reason":"invalid_validator_result","identity":{}}
        if (v2 or collection_only) and (result['reason']=='needs_evidence' or result['status']=='valid' and config['execution']!='mock' and
            not all(result.get('identity',{}).get(key) for key in ('brand','category','product_id'))):
            result={'status':'error','reason':'page_unviewable','identity':{}}
        result=result | {"elapsed_ms":round((time.time()-started)*1000,2)}
        if result["reason"]=="resource_busy" and result["status"]=="needs_input":result["retry_at"]=time.time()+5
        due=result.get("retry_at")
        deferred=result["status"]=="needs_input" and result["reason"] in {"platform_budget","resource_busy"} and type(due) in {int,float} and time.time()<due<=time.time()+3600
        if result["status"]=="valid":
            identity=result.get("identity",{})
            existing=(item.get("brand") or {}).get("name")
            observed=(identity.get("brand") or {}).get("name")
            if existing and observed and normalized(existing)!=normalized(observed):
                namespace=(item.get("brand") or {}).get("namespace","user")
                matches={r[0] for r in self.store.db.execute("SELECT brand_id FROM brand_keys WHERE namespace=? AND value IN (?,?)",(normalized(namespace),normalized(existing),normalized(observed)))}
                known=self.store.db.execute("SELECT COUNT(DISTINCT value) FROM brand_keys WHERE namespace=? AND kind='name' AND value IN (?,?)",(normalized(namespace),normalized(existing),normalized(observed))).fetchone()[0]
                if len(matches)!=1 or known!=2:result.update(status="needs_input",reason="brand_mismatch")
            if item.get("category") and identity.get("category") and normalized(item["category"])!=normalized(identity["category"]):
                result.update(status="needs_input",reason="category_mismatch")
        with self.store.transaction():
            current=self.store.db.execute("SELECT owner,token,lease_until FROM link_checks WHERE item_id=?",(row["item_id"],)).fetchone()
            if current["owner"]!=self.owner or current["token"]!=token or current["lease_until"]<time.time():return None
            self.store.db.execute("UPDATE link_checks SET status=?,finished_at=?,result=?,owner=NULL,lease_until=NULL WHERE item_id=?",
                                 ("pending" if deferred else result["status"],time.time(),canonical(result),row["item_id"]))
            if result.get("reason") in PLATFORM_ACCOUNT_PAUSES and submission["config"]["platform_options"].get("account_id"):
                self.store.db.execute("INSERT OR REPLACE INTO resource_pauses VALUES(?,?)",("account:"+str(submission["config"]["platform_options"]["account_id"]),result["reason"]))
            if result["status"]=="valid":
                for key,value in result.get("identity",{}).items():
                    if key in {"brand","category","product_id"} and not item.get(key):item[key]=value
                item=BatchItem.model_validate(item).model_dump()
                submission=json.loads(self.store.db.execute("SELECT request FROM batches WHERE id=?",(row["batch_id"],)).fetchone()[0])
                evidence=json.loads(row["evidence"] or "[]")+[{"source":result.get("reason","validation"),"value":result.get("final_url",item["value"])}]
                if result.get("identity"):evidence.append({"source":{registry.installed()[registry.LEGACY].spec:'tmall_platform','visual_style_agent.frozen_platform:FrozenPlatform':'frozen_collection'}.get(submission['config']['platform_adapter'],'page_jsonld'),"value":result["identity"]})
                Intake(self.store).group(row["item_id"],row["batch_id"],item,evidence,submission)
                Ingress(self.store).release_local(row["batch_id"],submission)
                if integrated:
                    grouped=self.store.db.execute('SELECT run_id,status FROM batch_items WHERE id=?',(row['item_id'],)).fetchone()
                    if grouped['status']=='grouped':ident=grouped['run_id']
            elif deferred:
                self.store.db.execute("UPDATE batch_items SET status='validating',reason=? WHERE id=?",(result["reason"],row["item_id"]))
            else:
                self.store.db.execute("UPDATE batch_items SET status=?,reason=? WHERE id=?",
                    ("invalid" if result["status"]=="invalid" or (v2 or collection_only) and result['status']=='error' else "needs_identity",result.get("reason"),row["item_id"]))
        if v2:
            from .notify_desktop import notify_links
            notify_links(self.store,row['batch_id'],config['execution'])
        if ident and session is not None:
            try:
                finished=continue_queued_collection(collection_worker,options,attempt,session,ident)
                if finished is not None:return finished
            except NeedsInput as error:
                if error.reason not in PLATFORM_ACCOUNT_PAUSES | {'platform_connection'}:raise
                return collection_worker.scheduler.run(ident)
        return {"item_id":row["item_id"],**result}

    def resume_verified_links(self):
        from .browser_session import account_store, session_status
        from .scheduler import Scheduler
        from .workbench_verification import in_progress
        rows=self.store.db.execute('''SELECT DISTINCT json_extract(b.request,'$.config.platform_options') AS options, p.reason
            FROM batch_items i JOIN batches b ON b.id=i.batch_id
            JOIN resource_pauses p ON p.resource='account:' || json_extract(b.request,'$.config.platform_options.account_id')
            WHERE json_extract(b.request,'$.config.collection_only')=1 AND i.batch_id NOT GLOB 'collection-*' AND i.status IN ('validating','needs_identity')''').fetchall()
        for row in rows:
            options=json.loads(row['options'])
            if in_progress(self.store,options):continue
            resource='account:'+options['account_id']
            path=account_store(options)/'risk.json'
            risk=json.loads(path.read_bytes()) if path.is_file() else {}
            if risk.get('status')=='paused':
                if risk.get('reason') in PLATFORM_ACCESS_PAUSES | {'captcha'} and row['reason']=='login':
                    with self.store.transaction():
                        self.store.db.execute('UPDATE resource_pauses SET reason=? WHERE resource=? AND reason=\'login\'',
                            (risk['reason'],resource))
                continue
            if row['reason'] in PLATFORM_ACCESS_PAUSES | {'captcha'} and (
                risk.get('status')!='active' or risk.get('access_verified') is not True):continue
            state=session_status(options)
            if state['verification_required']:continue
            scheduler=Scheduler(self.store.root)
            try:
                with scheduler.store.transaction():
                    if not scheduler.collection_session_recovered(resource, options):continue
                    scheduler.unblock(resource)
                    requeue_collection_links(scheduler.store, options['account_id'])
            except AgentError:
                # A running collection's hold takes precedence over link validation.
                continue
            finally:scheduler.close()

    def drain(self, mock_only=False, limit=200):
        results=[]
        for _ in range(limit):
            result=self.once(mock_only)
            if result is None:break
            results.append(result)
        return results


def start_link_workers(root: Path, stop: threading.Event, validator=isolated_probe, count=4):
    initialized=Store(root);initialized.close()
    def run():
        worker=LinkWorker(root,validator)
        try:
            while not stop.is_set():
                if worker.once() is None:stop.wait(.05)
        finally:worker.close()
    threads=[threading.Thread(target=run,daemon=True) for _ in range(count)]
    for thread in threads:thread.start()
    return threads


if __name__=="__main__":
    if len(sys.argv)==3 and sys.argv[2]=="--tmall":
        result=registry.collector(json.load(sys.stdin)).validate_url(sys.argv[1])
    else:result=probe_url(sys.argv[1])
    print(canonical(result))
