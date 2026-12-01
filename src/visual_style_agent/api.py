from __future__ import annotations

import hmac
import re
import json
import os
import secrets
import threading
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

from .domain import AgentError
from .links import isolated_probe, start_link_workers
from .service import Service, ServiceError
from .storage import canonical


def api_token(root: Path):
    root.mkdir(parents=True,exist_ok=True)
    path=root/"api-token"
    try:
        fd=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
    except FileExistsError:
        if path.is_symlink() or path.stat().st_mode & 0o077:raise AgentError("API token file must be a private regular file (mode 0600)")
    else:
        with os.fdopen(fd,"w") as stream:stream.write(secrets.token_urlsafe(32))
    value=path.read_text().strip()
    if len(value)<32:raise AgentError("API token is too short")
    return value


class APIServer(ThreadingHTTPServer):
    daemon_threads=True
    allow_reuse_address=True

    def __init__(self, root: Path, host="127.0.0.1", port=8765, token: str | None=None, origins=(), validator=isolated_probe, with_worker=False):
        if host!="127.0.0.1":raise AgentError("The local API only binds to 127.0.0.1")
        self.root=root.resolve();self.token=token or api_token(self.root)
        self.workbench_session=secrets.token_urlsafe(32)
        self.origins=set(origins)
        if any(urlsplit(o).scheme not in {"http","https"} or not urlsplit(o).hostname or o=="*" for o in origins):
            raise AgentError("Explicit HTTP frontend origins are required")
        self.stop_workers=threading.Event()
        self.link_threads=[]
        self.production_thread=None
        super().__init__((host,port),Handler)
        self.link_threads=start_link_workers(self.root,self.stop_workers,validator)
        # Saved pages have their own durable queue. A slow CDN transfer must not occupy a collection worker.
        def parse_pages():
            from .page_imports import process_one
            service=Service(self.root)
            try:
                while not self.stop_workers.is_set():
                    if not process_one(service):self.stop_workers.wait(.3)
            finally:service.close()
        self.import_thread=threading.Thread(target=parse_pages,name='vsa-page-imports',daemon=True)
        self.import_thread.start()
        if with_worker:
            def produce():
                from .worker import Worker
                worker=Worker(self.root,collection_links=validator is isolated_probe)
                try:
                    while not self.stop_workers.is_set():
                        worker.once()
                        self.stop_workers.wait(.5)
                finally:worker.close()
            self.production_thread=threading.Thread(target=produce,name='vsa-production',daemon=True)
            self.production_thread.start()

    def server_close(self):
        self.stop_workers.set()
        super().server_close()
        for thread in self.link_threads:thread.join(timeout=.2)
        self.import_thread.join(timeout=1)
        if self.production_thread:self.production_thread.join(timeout=1)


class Handler(BaseHTTPRequestHandler):
    protocol_version="HTTP/1.1"

    def setup(self):
        super().setup();self.connection.settimeout(10)

    def log_message(self,*args):pass

    def _origin(self):
        origin=self.headers.get("Origin")
        own={f"http://127.0.0.1:{self.server.server_port}",f"http://localhost:{self.server.server_port}"}
        if origin and origin not in own | self.server.origins:raise ServiceError(403,"Origin is not allowed")
        host=self.headers.get("Host","")
        if host not in {f"127.0.0.1:{self.server.server_port}",f"localhost:{self.server.server_port}"}:
            raise ServiceError(403,"Host is not allowed")

    def _same_origin_browser(self):
        origin=self.headers.get('Origin')
        return (self.headers.get('Sec-Fetch-Site')=='same-origin'
            and self.headers.get('Sec-Fetch-Mode') in {'cors','same-origin'}
            and (origin is None or origin=='http://'+self.headers['Host']))

    def _auth(self,path,write):
        self._origin()
        auth=self.headers.get("Authorization","")
        review_write=write and path.startswith('/v1/workbench/items/') and path.endswith(('/skill-review','/skill-wait'))
        if not review_write and hmac.compare_digest(auth.encode(),("Bearer "+self.server.token).encode()):return False
        parts=path.strip('/').split('/')
        workbench = parts[:2] == ['v1','workbench']
        skill_generation = workbench and len(parts)==6 and parts[2]=='skills' and parts[5]=='generation'
        effect_action = workbench and len(parts)==5 and parts[2]=='runs' and parts[4] in {'tokens','effect-cancel','final-review','album-copy'}
        pipeline_action = workbench and len(parts)==5 and parts[2]=="pipeline" and parts[4] in {"generate","continue","redo","reference","offline"}
        account_action=workbench and len(parts)==4 and parts[2]=="platform-accounts" and parts[3] in {"add","login","confirm"}
        repair_action=workbench and len(parts)==5 and parts[2]=='platform-repairs' and parts[4] in {'approve','reject','recollect'}
        page_import=workbench and parts[2:3]==["items"] and parts[4:5]==["page-imports"]
        allowed = (page_import or repair_action or account_action or pipeline_action or skill_generation or effect_action or path=='/v1/workbench/collections' or workbench and len(parts)==5 and parts[2]=='items'
            and parts[4] in {'verify','retry','recheck','probe','tokens','effects','effect-cancel','effect-assets','final-review','start-distill','redistill','skill-review','skill-wait','model-switch'} or workbench and len(parts)==4 and parts[2]=='items' and self.command=='DELETE') if write else (workbench or len(parts)==5 and parts[:2]==['v1','runs'] and parts[3]=='artifacts')
        if allowed and self._same_origin_browser():
            try:cookie=SimpleCookie(self.headers.get('Cookie','')).get('vsa_workbench')
            except CookieError:cookie=None
            if cookie and hmac.compare_digest(cookie.value.encode(),self.server.workbench_session.encode()):return True
        raise ServiceError(401,"Bearer authentication is required")

    def _headers(self,status,content_type,length=None,extra=None):
        self.send_response(status)
        self.send_header("Content-Type",content_type)
        self.send_header("Cache-Control","no-store")
        self.send_header("X-Content-Type-Options","nosniff")
        for key,value in (extra or {}).items():self.send_header(key,value)
        origin=self.headers.get("Origin")
        if origin and origin in self.server.origins:
            self.send_header("Access-Control-Allow-Origin",origin);self.send_header("Vary","Origin")
        if length is not None:self.send_header("Content-Length",str(length))
        else:self.send_header("Connection","close");self.close_connection=True
        if length is not None and self.close_connection:self.send_header("Connection","close")
        self.end_headers()

    def _json(self,status,value):
        if status>=400:self.close_connection=True
        data=canonical(value).encode()
        self._headers(status,"application/json; charset=utf-8",len(data));self.wfile.write(data)

    def do_OPTIONS(self):
        try:
            self._origin()
            self.send_response(204)
            if self.headers.get("Origin"):self.send_header("Access-Control-Allow-Origin",self.headers["Origin"])
            self.send_header("Access-Control-Allow-Methods","GET, POST, DELETE, OPTIONS")
            self.send_header("Access-Control-Allow-Headers","Authorization, Content-Type, Idempotency-Key, If-Match, Last-Event-ID")
            self.send_header("Content-Length","0");self.end_headers()
        except ServiceError as error:self._json(error.status,{"error":str(error)})

    def _get(self,service,path,query):
        parts=path.strip("/").split("/")
        if path=="/v1/workbench" or path.startswith("/v1/workbench/"):
            from .workbench_data import WorkbenchView
            view=WorkbenchView(service, real_only=self.workbench_request)
            collection_focus=query.get('view')==['collection']
            if path=="/v1/workbench":
                from .pipeline_workbench import overview
                from .collection_handoff import AUTO_CONFIG
                import os
                ready=Path(os.environ.get('VSA_AUTO_DISTILL_CONFIG') or service.store.root/AUTO_CONFIG).is_file()
                return 200,view.overview(collection_focus=collection_focus) | {'pipeline':overview(service.store,self.workbench_request),'pipeline_configured':ready}
            if len(parts)==5 and parts[2]=='items' and parts[4]=='skill-review':
                from .skill_review_page import find_review,next_review,presentation
                row=find_review(service.store,parts[3],query.get('review',[None])[0])
                if 'progress' in query:return 200,next_review(service.store,row)
                return 200,presentation(service.store,row)
            if parts[2:3]==['pipeline'] and (len(parts)==5 and parts[4]=='download' or len(parts)==6 and parts[4]=='images'):
                from .pipeline_workbench import download
                path=download(service.store,parts[3],parts[5] if len(parts)==6 else None)
                if len(parts)==5 and 'file' in query:
                    from .skill_directory import preview
                    return 200,preview(path,query['file'][0])
                binary=path.read_bytes()
                self._headers(200,'image/png' if len(parts)==6 else 'application/zip',len(binary))
                self.wfile.write(binary)
                return None
            if len(parts)==5 and parts[2]=='items' and parts[4]=='import-state':
                from .workbench_collection import row_for,item_state
                row=row_for(service.store,parts[3])
                if not row or row['status']=='removed':raise ServiceError(404,'找不到该采集任务')
                return 200,item_state(service.store,row)
            if len(parts)==7 and parts[2]=='items' and parts[4]=='page-preview':
                from .page_imports import PRODUCT
                product=service.store.get(parts[3],PRODUCT,parts[5],{}).get('product')
                if not product or not re.fullmatch('[0-9a-f]{64}',parts[6]):raise ServiceError(404,'图片不存在')
                file=Path(product['asset']).parent/('preview-'+parts[6])
                root=service.store.root/'jobs'/parts[3]/'manual-pages'
                if not file.resolve().is_relative_to(root.resolve()) or not file.is_file():raise ServiceError(404,'图片不存在')
                from PIL import Image
                from io import BytesIO
                with Image.open(file) as im:
                    im.thumbnail((160,160))
                    out=BytesIO();im.convert('RGB').save(out,'PNG')
                data=out.getvalue();self._headers(200,'image/png',len(data));self.wfile.write(data)
                return None
            if parts[2:3]==['items'] and (len(parts)==6 and parts[4]=='page-images' or len(parts)==5 and parts[4]=='pause-image'):
                from .page_imports import inventory
                from .workbench_collection import row_for
                row=row_for(service.store,parts[3])
                if not row or row['status']=='removed':raise ServiceError(404,'找不到该采集任务')
                if parts[4]=='pause-image':
                    root=service.store.root/'intake'/'platform-diagnostics'/row['id']
                    paths=[json.loads((root/name).read_bytes()) for name in ('obstruction.json','risk.json') if (root/name).is_file()]
                    path=next((Path(r['screenshot']) for r in paths if r.get('screenshot')),None)
                else:
                    root=service.store.root/'jobs'
                    products,_=inventory(service.store,row)
                    path=next((Path(r['product']['asset']) for r in products if r['id']==parts[5] and r.get('product')),None)
                if not path or not path.resolve().is_relative_to(root.resolve()) or path.suffix!='.png' or not path.is_file():
                    raise ServiceError(404,'图片未保存')
                binary=path.read_bytes()
                self._headers(200,'image/png',len(binary));self.wfile.write(binary)
                return None
            if path=="/v1/workbench/platform-accounts":
                from .platforms.accounts import accounts
                from .platforms.repair import queue
                return 200,{"platforms":accounts(service.store.root),"repairs":queue(service.store.root)}
            if path=="/v1/workbench/skills":return 200,{"skills":view.skills()}
            if path=="/v1/workbench/skill-runs":return 200,{"runs":view.skill_runs()}
            if len(parts)==4 and parts[2]=='skill-runs':return 200,view.skill_run_detail(parts[3])
            if path=="/v1/workbench/images":return 200,{"albums":view.albums()}
            if len(parts)==4 and parts[2]=="runs":
                return 200,view.detail(parts[3],query.get("images")==["1"],collection_focus=collection_focus)
            if len(parts)==5 and parts[2]=='runs' and parts[4]=='target':
                from .workbench_effects import LIBRARY_GENERATION
                effect=service.store.get(parts[3],LIBRARY_GENERATION,'current')
                if not effect:raise ServiceError(404,'找不到该出图任务的商品图。')
                data=service.asset_path(effect['target_sha256']).read_bytes()
                self._headers(200,'image/png',len(data));self.wfile.write(data);return None
            if len(parts)==5 and parts[2]=="items" and parts[4]=="skill":
                return 200,view.reviewed_skill(parts[3])
            if parts[2:3]==['items'] and len(parts)>=5:
                if len(parts)==5 and parts[4]=='unknown-calls':
                    return 200,{'calls':view.unknown_calls(parts[3])}
                if parts[4]=='effect-assets':
                    from .workbench_effects import assets,target_path
                    if len(parts)==5:return 200,{'assets':assets(service,parts[3])}
                    if len(parts)==6:
                        data=target_path(service,parts[3],parts[5]).read_bytes()
                        self._headers(200,'image/png',len(data));self.wfile.write(data);return None
            if len(parts)==6 and parts[2]=='skills' and parts[5]=='generation':
                from .collection_handoff import effect_start_block
                from .workbench_skill_generation import generation_inputs, samples
                config,_,_,choices=generation_inputs(service,parts[3],parts[4],real_only=self.workbench_request)
                budget = config.model_budget if config.execution=='custom' else None
                return 200,{'image_calls':config.limits.image_calls,'tokens':None if config.skill_main_only else config.total_token_limit,
                            'amount':str(budget.run.amount) if budget else None,'currency':budget.currency if budget else None,
                            'blocked_reason':effect_start_block(config),'samples':samples(service.store.root),'albums':choices}
            if len(parts)==5 and parts[2]=='skill-samples':
                from .workbench_skill_generation import checked_sample
                data=checked_sample(service.store.root,parts[3],parts[4]).read_bytes()
                self._headers(200,'image/png',len(data));self.wfile.write(data);return None
            if len(parts)==5 and parts[2]=="skills":return 200,view.skill_text(parts[3],parts[4],query.get("file",["SKILL.md"])[0])
            if len(parts)==5 and parts[2]=="captures":
                data=view.capture_image(parts[3],parts[4]).read_bytes()
                self._headers(200,"image/png",len(data));self.wfile.write(data);return None
            if len(parts)==4 and parts[2]=='history':
                file=view.history.file(parts[3])
                if parts[3].endswith('.zip'):
                    from .skill_directory import directory_zip
                    data=directory_zip(file)
                else:data=file.read_bytes()
                kind={'.png':'image/png','.jpg':'image/jpeg','.skill':'application/zip','.zip':'application/zip'}[file.suffix]
                self._headers(200,kind,len(data));self.wfile.write(data);return None
        if path=="/v1/health":return 200,{"status":"ok","production_worker":"running" if self.server.production_thread and self.server.production_thread.is_alive() else "independent","link_worker":"running"}
        if path=='/v1/production-capabilities':
            return 200,{'reference_image':True,'composite':True,'deterministic_labels':True,'masked_edit':False,'try_on':False,
                        'notes':['Reference image generation does not guarantee garment pixels or model pose.','Local composition requires a source-sized user mask; complex scenes require a clean background.','Font metrics, colors and shape must be known before rendering.']}
        if path=="/v1/jobs":return 200,{"runs":[service.run(r[0]) for r in service.store.db.execute("SELECT id FROM runs ORDER BY created_at")],"standalone_jobs":service.standalone_jobs()}
        if path=="/v1/schema":
            from .domain import BatchItem,BatchSubmission,NodeSnapshot,LinkVerdict
            return 200,{"schema_version":1,"batch":BatchSubmission.model_json_schema(),"item":BatchItem.model_json_schema(),"node":NodeSnapshot.model_json_schema(),"validation":LinkVerdict.model_json_schema()}
        if path=="/v1/workflow":
            from .progress import workflow_definition
            return 200,workflow_definition({"reference_count":int(query.get("reference_count",[5])[0])},query.get("reuse")==["1"])
        if path=="/v1/snapshot":return 200,service.snapshot()
        if len(parts)==3 and parts[1]=='standalone':return 200,service.standalone_detail(parts[2])
        if path=="/v1/tasks":return 200,{"tasks":service.tasks(),"cursor":service.cursor()}
        if path=="/v1/pending":return 200,{"pending":service.pending(),"cursor":service.cursor()}
        if path=="/v1/batches":return 200,{"batches":[service.batch(r[0]) for r in service.store.db.execute("SELECT id FROM batches ORDER BY created_at")],"cursor":service.cursor()}
        if path=="/v1/runs":return 200,{"runs":[service.run(r[0]) for r in service.store.db.execute("SELECT id FROM runs ORDER BY created_at")],"cursor":service.cursor()}
        if path=="/v1/resources":return 200,{"resources":[dict(r) | {"version":service.store.version("resource",r["resource"])} for r in service.store.db.execute("SELECT resource,reason FROM resource_pauses")],
            "leases":[dict(r) for r in service.store.db.execute("SELECT resource,run_id,expires_at FROM leases")]}
        if len(parts)==4 and parts[1]=="budgets":
            return 200,{"budget":service.scheduler.budget(parts[2],parts[3]),"version":service.store.version("budget",parts[2]+"/"+parts[3])}
        if path=="/v1/events":
            after=int(query.get("after",[self.headers.get("Last-Event-ID","0")])[0])
            if "text/event-stream" in self.headers.get("Accept","") or query.get("stream")==["1"]:
                service.events(after,1)
                self._headers(200,"text/event-stream; charset=utf-8")
                self.wfile.write(b": connected\n\n");self.wfile.flush()
                while not self.server.stop_workers.is_set():
                    page=service.events(after,100,query.get("run_id",[None])[0])
                    for event in page["events"]:
                        frame=f"id: {event['id']}\nevent: {event['event']}\ndata: {canonical(event)}\n\n".encode()
                        self.wfile.write(frame)
                    after=page["next_cursor"]
                    if not page["events"]:self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
                    if not page["has_more"]:self.server.stop_workers.wait(.2)
                return None
            return 200,service.events(after,int(query.get("limit",[100])[0]),query.get("run_id",[None])[0])
        if len(parts)==3 and parts[1]=="tasks":
            task=next((t for t in service.tasks() if t["id"]==parts[2]),None)
            if not task:raise ServiceError(404,"Unknown task")
            return 200,task
        if len(parts)==3 and parts[1]=="batches":return 200,service.batch(parts[2])
        if len(parts)==3 and parts[1]=="runs":return 200,service.run(parts[2])
        if len(parts)==4 and parts[1]=='runs' and parts[3]=='delivery':
            from .delivery import delivery_summary
            return 200,delivery_summary(service.store,parts[2])
        if len(parts)==4 and parts[1]=="runs" and parts[3]=="nodes":
            run=service.run(parts[2]);return 200,{"run_id":parts[2],"version":run["version"],"nodes":run["nodes"],"progress":run["progress"]}
        if len(parts)==4 and parts[1]=='runs' and parts[3]=='learning-inputs':return 200,service.learning_inputs(parts[2])
        if len(parts)==4 and parts[1]=='runs' and parts[3]=='presentation':return 200,service.presentation(parts[2])
        if len(parts)==5 and parts[1]=="runs" and parts[3]=="reviews":return 200,service.review(parts[2],parts[4])
        if len(parts)==5 and parts[1]=='runs' and parts[3]=='learning-reviews':
            row=service.store.get(parts[2],'learning_reviews',parts[4])
            if not row:raise ServiceError(404,'Unknown learning review')
            return 200,row
        if len(parts)==5 and parts[1]=="runs" and parts[3]=="stages":
            row=service.store.db.execute("SELECT key,task,status,result FROM stages WHERE job=? AND key=?",(parts[2],parts[4])).fetchone()
            if not row:raise ServiceError(404,"Unknown stage")
            return 200,{"id":row["key"],"task":row["task"],"status":row["status"],"result":json.loads(row["result"]) if row["result"] else None}
        if len(parts)==4 and parts[1]=="runs" and parts[3]=="events":
            return 200,service.events(int(query.get("after",[0])[0]),int(query.get("limit",[100])[0]),parts[2])
        if len(parts)==5 and parts[1]=="runs" and parts[3]=="artifacts":
            file=service.artifact(parts[2],parts[4],review_preview='file' in query)
            if 'file' in query and file.suffix in {'.skill','.zip'}:
                from .skill_directory import preview
                return 200,preview(file,query['file'][0])
            if query.get('layout')==['directory'] and file.suffix in {'.skill','.zip'}:
                from .skill_directory import directory_zip
                data=directory_zip(file)
            else:data=file.read_bytes()
            kind='application/zip' if file.suffix in {'.skill','.zip'} else 'image/jpeg' if file.suffix in {'.jpg','.jpeg'} else 'image/png'
            self._headers(200,kind,len(data));self.wfile.write(data);return None
        if len(parts)==3 and parts[1]=="assets":
            data=service.asset_path(parts[2]).read_bytes()
            self._headers(200,"image/png",len(data));self.wfile.write(data);return None
        if len(parts)==3 and parts[1]=="items":
            row=service.store.db.execute("SELECT batch_id FROM batch_items WHERE id=?",(parts[2],)).fetchone()
            if not row:raise ServiceError(404,"Unknown item")
            return 200,next(i for i in service.batch(row[0])["items"] if i["id"]==parts[2])
        raise ServiceError(404,"Unknown endpoint")

    def _handle(self,write=False):
        service=None
        try:
            url=urlsplit(self.path);path=unquote(url.path)
            static={'/':'business.html','/operator':'index.html',
                    '/ui/page-imports.js':'page-imports.js','/ui/skill-directory.js':'skill-directory.js','/ui/business.js':'business.js','/ui/business.css':'business.css',
                    '/skill-review':'skill-review.html','/ui/skill-review.js':'skill-review.js','/ui/skill-review.css':'skill-review.css','/ui/app.js':'app.js','/ui/style.css':'style.css'}
            if not write and path in static:
                self._origin()
                data=(Path(__file__).parent/'workbench'/static[path]).read_bytes()
                mime='text/html' if not path.startswith('/ui/') else 'text/javascript' if path.endswith('.js') else 'text/css'
                self._headers(200,mime+'; charset=utf-8',len(data),{
                    'Content-Security-Policy':"default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' blob: data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
                    'Referrer-Policy':'no-referrer'})
                self.wfile.write(data);return
            if self.command=='POST' and path=='/v1/workbench/session':
                self._origin()
                if not self._same_origin_browser() or self.headers.get('Origin')!='http://'+self.headers['Host']:
                    raise ServiceError(403,'Open the local workbench directly to connect')
                self.close_connection=True
                self._headers(204,'application/json',0,{'Set-Cookie':
                    f'vsa_workbench={self.server.workbench_session}; HttpOnly; SameSite=Strict; Path=/v1'})
                return
            self.workbench_request=self._auth(path,write)
            service=Service(self.server.root)
            if not path.startswith("/v1/"):raise ServiceError(404,"Unknown endpoint")
            if write:
                if self.headers.get("Transfer-Encoding"):raise ServiceError(400,"Chunked request bodies are not supported")
                size=int(self.headers.get("Content-Length","0"))
                if (size or self.command!="DELETE") and self.headers.get("Content-Type","").split(";")[0]!="application/json":raise ServiceError(415,"Use application/json")
                if size<0 or size>8_000_000:raise ServiceError(413,"Request body is too large")
                self.connection.settimeout(5)
                body=json.loads(self.rfile.read(size)) if size or self.command!="DELETE" else {}
                version=self.headers.get("If-Match")
                expected=int(version.strip('"')) if version is not None else None
                result=service.delete_workbench_item(path,body) if self.command=="DELETE" else service.write(path,body,self.headers.get("Idempotency-Key",""),expected)
            else:
                stream=path=="/v1/events" and ("text/event-stream" in self.headers.get("Accept","") or parse_qs(url.query).get("stream")==["1"])
                consistent=path!="/v1/snapshot" and not stream
                if consistent:service.store.db.execute("BEGIN")
                try:
                    result=self._get(service,path,parse_qs(url.query))
                    if consistent:service.store.db.commit()
                except BaseException:
                    if consistent:service.store.db.rollback()
                    raise
            if result is not None:self._json(*result)
        except (BrokenPipeError,ConnectionResetError):pass
        except ServiceError as error:self._json(error.status,{"error":str(error)})
        except (AgentError,ValueError,KeyError,TypeError,OSError) as error:
            self._json(400,{"error":str(error) if not isinstance(error,KeyError) else "Missing required field"})
        except Exception:
            self._json(500,{"error":"Internal service error"})
        finally:
            if service:service.close()

    def do_GET(self):self._handle()
    def do_POST(self):self._handle(True)
    def do_DELETE(self):self._handle(True)
