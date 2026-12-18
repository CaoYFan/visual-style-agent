from __future__ import annotations

import re
import hashlib
import json
import os
import random
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack,contextmanager,nullcontext
from io import BytesIO
from pathlib import Path
from urllib.parse import urljoin
from urllib.parse import parse_qs, urlsplit

from PIL import Image

from .domain import AgentError, NeedsInput, Product, ProductUnavailable
from .storage import atomic_write, file_hash, single_task_lock, write_json

# 保存件导入时下载原图的间隔（秒，均匀随机），与在线采集 BrowserPacing 的 CDN 默认间隔一致。
SAVED_CDN_DELAY=(1.5,4.0)


def product_link(value: str):
    """URL identity only; never infer brand/category or claim page validation."""
    parts=urlsplit(value)
    if parts.hostname!="detail.tmall.com":return None
    if parts.scheme not in {"http","https"} or parts.username or parts.password or parts.port not in {None,80,443} or parts.path!="/item.htm":
        raise AgentError("Expected a Tmall item detail URL")
    identifiers=parse_qs(parts.query,keep_blank_values=True).get("id",[])
    if len(identifiers)!=1 or not re.fullmatch(r"[1-9][0-9]{0,19}",identifiers[0]):
        raise AgentError("Expected one unambiguous numeric Tmall item ID")
    ident=identifiers[0]
    return {"product_id":ident,"canonical_url":"https://detail.tmall.com/item.htm?id="+ident}


def page_matches(requested: dict, final_url: str, identity: dict):
    final=product_link(final_url)
    return bool(final and final["product_id"]==requested["product_id"] and
                identity.get("product_id")==requested["product_id"] and identity.get("brand") and identity.get("category"))


def matched_product_jsonld(url,scripts,*,strict_url=False):
    link=product_link(url)
    if not link:raise ProductUnavailable("Not a supported Tmall product URL")
    def products(value):
        if isinstance(value,list):
            for child in value:yield from products(child)
        elif isinstance(value,dict):
            kinds=value.get("@type",[])
            if "Product" in ([kinds] if isinstance(kinds,str) else kinds):yield value
            if "@graph" in value:yield from products(value["@graph"])
    for script in scripts:
        try:values=list(products(json.loads(script)))
        except (ValueError,TypeError,RecursionError):continue
        for value in values:
            declared=value.get("productID")
            claimed=None
            if isinstance(value.get("url"),str):
                try:claimed=product_link(urljoin(url,value["url"]))
                except (AgentError,ValueError):pass
            if declared is not None and str(declared)!=link["product_id"]:continue
            if strict_url and value.get("url") is not None and not claimed:continue
            if claimed and claimed["product_id"]!=link["product_id"]:continue
            if declared is None and not claimed:continue
            yield value


def product_page(url,html):
    from .links import PageMetadata
    link=product_link(url)
    if not link:raise ProductUnavailable("Not a supported Tmall product URL")
    page=PageMetadata();page.feed(html)
    if any(word in " ".join(page.titles).casefold() for word in ("登录","验证码","安全验证","captcha","sign in")):
        raise NeedsInput("login","Tmall login or verification requires user action")
    found=[]
    for value in matched_product_jsonld(url,page.scripts):
        brand=value.get("brand");brand=brand.get("name") if isinstance(brand,dict) else brand
        category=value.get("category");category=category.get("name") if isinstance(category,dict) else category
        image=value.get("image")
        if isinstance(image,list):image=image[0] if image else None
        if isinstance(image,dict):image=image.get("contentUrl") or image.get("url")
        if not all(isinstance(v,str) and v.strip() for v in (brand,category,image)):continue
        from .http_assets import https_url
        image=https_url(urljoin(url,image))
        found.append({"id":link["product_id"],"brand":brand.strip(),"category":category.strip(),"image_url":image,"source_url":link["canonical_url"]})
    if not found:raise NeedsInput("needs_evidence","Tmall page has no matching product, brand, category and original image evidence")
    if any(p!=found[0] for p in found[1:]):raise NeedsInput("needs_evidence","Tmall product metadata is ambiguous")
    return found[0]


# 单商品媒体上限。完整详情页可能超过 60 张；体积仍受单图 25MB、每商品 100MB 约束。
MAX_IMAGES=120


def normalize_product_image(original):
    with Image.open(BytesIO(original)) as image:image.verify();kind=image.format
    with Image.open(BytesIO(original)) as image:
        output=BytesIO();image.convert('RGB').save(output,format='PNG');width,height=image.size
    pixels=output.getvalue()
    return pixels,kind,width,height,hashlib.sha256(pixels).hexdigest(),hashlib.sha256(original).hexdigest()


def media_checkpoint_paths(directory,source,sha=None):
    root=directory.resolve()
    cache=root/'.media-cache'
    receipt=cache/(hashlib.sha256(source.encode()).hexdigest()+'.json')
    blob=cache/'originals'/sha if sha else None
    if not receipt.resolve().is_relative_to(root) or blob and not blob.resolve().is_relative_to(root):
        raise AgentError('Product media checkpoint escaped its dataset')
    return receipt,blob


def cached_original(directory,source):
    try:
        receipt,_=media_checkpoint_paths(directory,source)
        sha=json.loads(receipt.read_bytes())['sha256']
        if not isinstance(sha,str) or not re.fullmatch('[0-9a-f]{64}',sha):return None
        _,blob=media_checkpoint_paths(directory,source,sha)
        if blob.stat().st_size>25_000_000:return None
        original=blob.read_bytes()
        if hashlib.sha256(original).hexdigest()==sha:return original
    except (OSError,ValueError,KeyError,TypeError):pass
    return None


def checkpoint_original(directory,source,original,sha,raw_path):
    receipt,blob=media_checkpoint_paths(directory,source,sha)
    if not blob.is_file() or file_hash(blob)!=sha:
        if raw_path and not blob.exists():
            blob.parent.mkdir(parents=True,exist_ok=True)
            try:os.link(raw_path,blob)
            except OSError:atomic_write(blob,original)
        else:atomic_write(blob,original)
    write_json(receipt,{'sha256':sha})


class TmallPlatform:
    """Structured public pages or explicit local captures; credentials stay outside options."""
    def __init__(self,options,client=None):
        if options.get("source_mode","browser") not in {"public_http","browser","saved_pages"}:raise AgentError("Unknown Tmall source mode")
        if type(options.get("candidate_limit",20)) is not int or not 1<=options.get("candidate_limit",20)<=20:raise AgentError("Tmall candidate limit must be between one and twenty")
        if type(options.get("max_images",20)) is not int or not 1<=options.get("max_images",20)<=MAX_IMAGES:raise AgentError(f"Image limit must be between one and {MAX_IMAGES}")
        if options.get('media_limit_policy') not in (None,'verified_cap'):raise AgentError('Unknown Tmall media limit policy')
        if type(options.get("automatic_discovery",True)) is not bool:raise AgentError("automatic_discovery must be boolean")
        self.options=options;self.directory=Path(options.get("asset_directory","."))
        self.client=client
        self.capture=None;self.pages={}
        if options.get("capture_manifest"):
            path=Path(options["capture_manifest"]).resolve()
            if path.stat().st_size>20_000_000:raise AgentError("Capture manifest is too large")
            self.base=path.parent;self.capture=json.loads(path.read_text())
            for row in self.capture.get("pages",[]):
                link=product_link(row["url"])
                if not link:raise AgentError("Capture contains an unsupported product URL")
                if link["product_id"] in self.pages:raise AgentError("Capture contains duplicate product identities")
                self.pages[link["product_id"]]=row
        # saved_pages：风控时人工保存的商品页，导入时已离线解析并冻结（saved_import.py）。
        self.saved=None
        if options.get("source_mode")=="saved_pages":
            from .saved_import import load_manifest
            if not options.get("saved_pages"):raise AgentError("Saved-page collection requires its frozen import manifest")
            self.saved_manifest,self.saved=load_manifest(options["saved_pages"])
        self.urls={}
        for row in options.get("batch_inputs",[])+options.get("supplied_candidates",[]):
            value=row.get("value") or row.get("source_url")
            if value:
                link=product_link(value)
                if link:self.urls[link["product_id"]]=link["canonical_url"]
        for ident,row in self.pages.items():self.urls[ident]=product_link(row["url"])["canonical_url"]
        for ident,row in (self.saved or {}).items():self.urls[ident]=row["url"]

    def _file(self,value):
        path=(self.base/value).resolve()
        if not path.is_relative_to(self.base):raise AgentError("Capture file escaped its directory")
        if path.stat().st_size>25_000_000:raise AgentError("Capture file is too large")
        return path

    def _browser_page(self,url):
        from .tmall_browser import TmallBrowser
        return TmallBrowser(self.options).read(url)

    def _page(self,url):
        link=product_link(url)
        if not link:raise ProductUnavailable("Unsupported Tmall URL")
        if self.saved is not None:
            # 只读冻结的保存件与解析结果；load_manifest 已核对哈希，这里不联网、不开浏览器。
            row=self.saved.get(link["product_id"])
            if not row:raise ProductUnavailable("Product is absent from the saved-page import")
            base=Path(row["base"])
            info=json.loads((base/row["info"]).read_bytes())
            page=(base/row["file"]).read_bytes()
            if hashlib.sha256(page).hexdigest()!=row["sha256"]:raise NeedsInput("needs_evidence","保存件已改动，请重新导入")
            return info,page
        if self.capture is not None:
            row=self.pages.get(link["product_id"])
            if not row:raise ProductUnavailable("Product is absent from the authorized capture")
            data=self._file(row["html_file"]).read_bytes()
        else:
            if os.environ.get("VSA_TMALL_LIVE_ENABLED")!="1":raise NeedsInput("provider_disabled","Live Tmall collection is disabled")
            if self.options.get("source_mode","browser")=="browser":
                return self._browser_page(link["canonical_url"])
            if self.client is None:
                from . import http_assets
                self.client=http_assets
            status,headers,data=self.client.request(link["canonical_url"])
            if status in {301,302,303,307,308,401,403,407,429}:raise NeedsInput("login","Tmall access requires a dedicated authenticated session")
            if status in {404,410}:raise ProductUnavailable("Tmall product is unavailable")
            if status!=200:raise NeedsInput("needs_evidence","Tmall page could not be read")
            if "html" not in headers.get("content-type",""):raise NeedsInput("needs_evidence","Tmall returned no HTML page")
        if len(data)>4_000_000:raise NeedsInput("needs_evidence","Tmall page exceeds capture limit")
        info=product_page(link["canonical_url"],data.decode("utf-8",errors="replace"))
        return info,data

    def validate_url(self,url,*,session=None,preopened=False):
        try:
            if session is None:info,_=self._page(url)
            else:
                from .tmall_browser import TmallBrowser
                info,_=TmallBrowser(self.options).read(url,session=session,preserve_page=True,preopened=preopened)
            result={"status":"valid","reason":"tmall_product_evidence","final_url":info["source_url"],
                "identity":{"brand":{"namespace":"tmall","name":info["brand"]},"category":info["category"],"product_id":info["id"]}}
            if info.get('shop') and info.get('shop_url'):
                from .tmall_discovery import public_shop_url
                try:result.update(shop_name=info['shop'][:200],shop_url=public_shop_url(info['shop_url']).split('?')[0])
                except (AgentError,ValueError):pass
            return result
        except NeedsInput as error:return {"status":"needs_input","reason":error.reason,"identity":{}} | ({"retry_at":error.retry_at} if error.retry_at is not None else {})
        except ProductUnavailable:return {"status":"invalid","reason":"product_unavailable","identity":{}}
        except (AgentError,OSError,ValueError,KeyError):return {"status":"error","reason":"tmall_capture_or_transport_error","identity":{}}

    def collect(self,product_id,*,session=None):
        url=self.options.get("seed_url") if product_id=="seed" else self.urls.get(product_id)
        if not url and self.capture is None and self.options.get("seed_url"):
            self._restore_discovered_urls();url=self.urls.get(product_id)
        if not url:raise ProductUnavailable("No authorized URL is registered for this Tmall product")
        if self.capture is None and self.options.get("source_mode","browser")=="browser":
            from .tmall_browser import TmallBrowser
            if callable(session):session=session()
            session_arg={'session':session} if session is not None else {}
            return TmallBrowser(self.options).read(url,lambda info,page,download:self._save_product(product_id,self._confirmed_category(product_id,info),page,download),**session_arg)
        info,page=self._page(url)
        info=self._confirmed_category(product_id,info)
        def download(source):
            if self.saved is not None:
                # 保存件里多是缩略图；原图按 CDN 原地址无 Cookie 下载，节奏与在线采集的 CDN 间隔一致。
                from . import http_assets
                delay=SAVED_CDN_DELAY
                if delay[1]>0:time.sleep(random.uniform(*delay))
                return http_assets.download(source)
            if self.capture is not None:
                asset=self.pages[info["id"]].get("asset_files",{}).get(source)
                if not asset:raise NeedsInput("needs_evidence","Capture is missing the original product image")
                return self._file(asset).read_bytes()
            return self.client.download(source)
        return self._save_product(product_id,info,page,download)

    def _confirmed_category(self,product_id,info):
        """种子页没写品类（unclassified）时，用提交链接时人工确认的品类；页面写了品类则以页面为准。"""
        category=self.options.get('seed_category')
        if product_id!='seed' or not category or info.get('category')!='unclassified':return info
        return info|{'category':category,'category_source':'user_confirmed'}

    def _save_product(self,product_id,info,page,download):
        limit=self.options.get("max_images",20)
        capped=self.options.get('media_limit_policy')=='verified_cap'
        dataset=self.options.get('collection_dataset_version')==1
        sources=info.get("images") or [{"url":info["image_url"],"role":"main"}]
        manifest=self.directory/(info["id"]+".source.json")
        old=json.loads(manifest.read_text()) if manifest.exists() else {}
        cache={row["source_url"]:row for row in old.get("gallery",[]) if old.get("product_id")==info["id"] and old.get("brand")==info["brand"] and old.get("category")==info["category"]}
        gallery=[];missing=[];duplicates=[];hashes=set();total=0;cached=0;cap_excluded=0
        occurrences=info.get('media_occurrences') or [
            {'source_order':i+1,'source_url':r['url'],'role':r['role'],'order_evidence':'capture_input'} for i,r in enumerate(sources)]
        eligible=[entry for entry in sources if entry['role']!='notice'] if capped else sources[:limit]
        missing_modules=info.get('missing_modules',[])
        capture_suffix=".capture.json" if self.capture is None and self.options.get("source_mode","browser")=="browser" else ".capture.html"
        atomic_write(self.directory/(info["id"]+capture_suffix),page)
        def checkpoint(status,pause_reason=None):
            from .tmall_variants import archive

            primary=gallery[0] if gallery else {}
            write_json(manifest,{"source_url":info["source_url"],"product_id":info["id"],"brand":info["brand"],"category":info["category"],
                "title":info.get("title"),"shop":info.get("shop"),"shop_url":info.get("shop_url"),"variant_id":info.get("variant_id"),"category_source":info.get("category_source"),"category_id":info.get("category_id"),
                "identity_source":info.get("identity_source","jsonld"),"properties":info.get("properties",{}),
                "page_sha256":hashlib.sha256(page).hexdigest(),"original_sha256":primary.get("original_sha256"),"asset_sha256":primary.get("sha256"),
                "source":"capture" if self.capture is not None else self.options.get("source_mode","browser"),
                "adapter_version":"playwright-tmall-v1","gallery":gallery,"missing_media":missing,"duplicate_sources":duplicates,
                "media_occurrences":occurrences,"occurrence_version":1,
                "detected_media":len(sources),"truncated_media":0 if capped else max(0,len(sources)-limit),"missing_modules":missing_modules,
                "cached_media":cached,"collection_status":status,"pause_reason":pause_reason,"media_scope":info.get("media_scope","full"),
                "excluded_by_scope":info.get("excluded_by_scope",0),"unrequested_modules":info.get("unrequested_modules",[]),"transfer_stats":info.get("transfer_stats",{}),
                "description_candidates":info.get("description_candidates",[]),"unresolved_detail_images":info.get("unresolved_detail_images",0),
                "unresolved_detail_evidence":info.get("unresolved_detail_evidence",[])}
                | ({'image_cap':limit,'excluded_by_image_cap':cap_excluded,'excluded_platform_notices':len(sources)-len(eligible),
                    'dom_image_limit_reached':'dom_image_limit' in info.get('missing_modules',[])} if capped else {})
                | ({'collection_dataset_version':1,'variants':archive(info['variants'],gallery,duplicates)} if dataset else {}))
        def record_error(index,entry,error):
            if not gallery:raise ProductUnavailable("Primary product image could not be downloaded or verified") from error
            missing.append({"index":index,"role":entry["role"],"reason":type(error).__name__})
            checkpoint('partial')
        def persist(index,entry,download_url,original,resolve):
            try:
                pixels,kind,width,height,sha,original_sha=resolve()
                aliases=[{'source_url':row['url'],'role':row['role'],'sha256':sha} for row in entry.get('aliases',[])]
                if sha in hashes:
                    if dataset:checkpoint_original(self.directory,download_url,original,original_sha,None)
                    duplicates.extend([{"source_url":entry["url"],"role":entry["role"],"sha256":sha},*aliases])
                    if dataset or aliases:checkpoint('partial')
                    return
                stem=info["id"] if not gallery else info["id"]+f"-{len(gallery)+1:02}"
                path=self.directory/(stem+".png");atomic_write(path,pixels)
                suffix={"PNG":"png","JPEG":"jpg","WEBP":"webp"}.get(kind,"image")
                raw_path=self.directory/(stem+".original."+suffix);atomic_write(raw_path,original)
                if dataset:checkpoint_original(self.directory,download_url,original,original_sha,raw_path)
                hashes.add(sha)
                duplicates.extend(aliases)
                gallery.append({"path":str(path.resolve()),"sha256":sha,"original_path":str(raw_path.resolve()),
                    "original_sha256":original_sha,"width":width,"height":height,"role":entry["role"],"source_url":entry["url"]}
                    | ({'download_url':download_url} if 'download_url' in entry else {}))
            except (AgentError,OSError,ValueError) as error:
                record_error(index,entry,error);return
            checkpoint("partial")
        pending=deque()
        visited=0
        with (ThreadPoolExecutor(max_workers=2) if capped else nullcontext()) as workers:
            for index,entry in enumerate(eligible):
                while pending and (not gallery or len(pending)>=2 or len(gallery)+len(pending)>=limit):
                    persist(*pending.popleft())
                if capped and len(gallery)>=limit:break
                visited+=1
                try:
                    source=entry['url']
                    download_url=entry.get('download_url',source)
                    previous=cache.get(source)
                    original=cached_original(self.directory,download_url) if dataset else None
                    if previous and original is None and previous.get('download_url')==source and download_url!=source:
                        # A verified fallback from this interrupted product is already available.
                        fallback_url=source
                    else:fallback_url=download_url
                    if previous and original is None and previous.get('download_url',source)==fallback_url:
                        raw=Path(previous["original_path"]);normalized=Path(previous["path"])
                        if all(p.resolve().is_relative_to(self.directory.resolve()) and p.is_file() for p in (raw,normalized)) and file_hash(raw)==previous["original_sha256"] and file_hash(normalized)==previous["sha256"]:
                            original=raw.read_bytes()
                            download_url=fallback_url
                    if original is not None:cached+=1
                    else:
                        try:original=download(download_url)
                        except ProductUnavailable:
                            if download_url==source:raise
                            download_url=source
                            original=download(source)
                    total+=len(original)
                    if len(original)>25_000_000 or total>100_000_000:raise AgentError("Product media exceeds download limits")
                except NeedsInput as error:
                    while pending:persist(*pending.popleft())
                    checkpoint("paused",error.reason);raise
                except (AgentError,OSError,ValueError) as error:
                    while pending:persist(*pending.popleft())
                    record_error(index,entry,error);continue
                if workers:pending.append((index,entry,download_url,original,workers.submit(normalize_product_image,original).result))
                else:persist(index,entry,download_url,original,lambda:normalize_product_image(original))
            while pending:persist(*pending.popleft())
        if not gallery:raise ProductUnavailable("No readable product image")
        if capped:
            from .tmall_browser import has_archived_detail, product_detail
            omitted={row['url'] for entry in eligible[visited:] for row in (entry,*entry.get('aliases',[]))}
            omitted.update(entry['url'] for entry in sources if entry['role']=='notice')
            cap_excluded=len(eligible)-visited
            occurrences=[row|{'source_order':number} for number,row in enumerate(
                (row for row in occurrences if row['source_url'] not in omitted),1)]
            has_detail=has_archived_detail(gallery,occurrences,duplicates) if dataset else any(product_detail(row) for row in gallery)
            if len(gallery)==limit and has_detail:missing_modules=[module for module in missing_modules if module!='dom_image_limit']
            if info.get('media_scope','full')=='full' and not has_detail:
                missing_modules=list(dict.fromkeys([*missing_modules,'detail_images']))
        primary=gallery[0]
        checkpoint("partial" if missing or (not capped and len(sources)>limit) or missing_modules else "complete")
        return Product(id=product_id,brand=info["brand"],category=info["category"],series=self.options.get("series","unspecified"),
            source_url=info["source_url"],asset=primary["path"],sha256=primary["sha256"],is_mock=bool((self.capture or {}).get("is_mock",False))).model_dump()

    def discover(self,seed):
        if self.capture is None and self.options.get("source_mode","browser")=="browser" and self.options.get("automatic_discovery",True):
            from .tmall_discovery import TmallDiscovery,discovery_path
            registered=[u for u in self.urls.values() if u!=seed["source_url"]]
            if discovery_path(self.options).exists() or len(registered)<self.options.get("discovery_count",5):
                found=TmallDiscovery(self.options).find(seed,lambda ident,info,page,download:self._save_product(ident,info,page,download))
                for row in found:self.urls[row["id"]]=row["source_url"]
                return [{k:r[k] for k in ("id","brand","category","series","source_url")} for r in found]
        result=[]
        for ident,url in list(self.urls.items())[:self.options.get("candidate_limit",20)]:
            try:info,_=self._page(url)
            except ProductUnavailable:continue
            if info["source_url"]==seed["source_url"]:continue
            if info["brand"]==seed["brand"] and info["category"]==seed["category"]:
                result.append({"id":ident,"brand":info["brand"],"category":info["category"],"series":self.options.get("series","unspecified"),"source_url":info["source_url"]})
        return result

    def _restore_discovered_urls(self):
        from .tmall_discovery import discovery_path
        path=discovery_path(self.options)
        if not path.exists():return
        state=json.loads(path.read_text())
        expected=product_link(self.options.get("seed_url",""))
        if not expected or state.get("binding",{}).get("source_url")!=expected["canonical_url"]:raise AgentError("Discovery seed identity changed")
        for row in state.get("verified",[]):
            link=product_link(row["source_url"])
            if link and link["product_id"]==row["id"]:self.urls[row["id"]]=link["canonical_url"]

    @contextmanager
    def measured_session(self,session=None):
        from .browser_session import ChromiumSession
        from .collection_metrics import CollectionMetrics

        if self.capture is not None or self.options.get('source_mode','browser')!='browser':
            raise AgentError('Measured collection requires the browser collector')
        reused=session is not None
        session=session if reused else ChromiumSession(self.options)
        with CollectionMetrics(self.directory,session.pacing.cdn_concurrency).attempt() as metrics:
            metrics.configure_pacing(session.pacing.model_dump())
            if not reused:
                session.metrics=metrics
                with session:yield session
                return
            # Verified seed navigation occurred during link intake, before these collection metrics.
            metrics.data['reused_browser_session']=True
            prior_options,prior_metrics=session.options,session.metrics
            session.metrics=metrics
            session.options=prior_options | self.options
            try:yield session
            finally:session.options,session.metrics=prior_options,prior_metrics

    def collect_measured_seed(self):
        from .tmall_discovery import TmallDiscovery

        with single_task_lock(self.directory/".reference-set-lock",reentrant=False):
            with self.measured_session() as session:
                product=self.collect('seed',session=session)
                if not TmallDiscovery(self.options).valid_cached_product(product):
                    raise NeedsInput('needs_evidence','Measured seed collection is incomplete or its pixels changed')
                return product

    def collect_reference_set(self,*,session=None):
        try:
            with single_task_lock(self.directory/".reference-set-lock",reentrant=False):
                if session is not None:
                    with self.measured_session(session) as active:
                        return self._collect_reference_set(session=active)
                if not self.options.get('shared_collection_session') or self.capture is not None or self.options.get('source_mode','browser')!='browser':
                    return self._collect_reference_set()
                with ExitStack() as collection:
                    browser=None
                    def get_session():
                        nonlocal browser
                        if browser is None:
                            browser=collection.enter_context(self.measured_session())
                        return browser
                    return self._collect_reference_set(session=get_session)
        except AgentError as error:
            if "Another task is running" in str(error):raise NeedsInput("resource_busy","This reference collection dataset is already running") from error
            raise

    def _collect_reference_set(self,*,session=None):
        from .tmall_discovery import TmallDiscovery,discovery_path
        session_arg={'session':session} if session is not None else {}
        if self.options.get('require_resume_checkpoint'):self.validate_reference_resume()
        if self.options.get("reference_manifest"):return self._collect_frozen_reference_set(**session_arg)
        if self.saved is not None:return self._collect_saved_reference_set()
        checker=TmallDiscovery(self.options)
        binding={k:self.options.get(k) for k in ('seed_url','account_id','media_scope','max_images','discovery_scope')}
        if self.options.get('media_limit_policy'):binding['media_limit_policy']=self.options['media_limit_policy']
        if checker.dataset:binding['collection_dataset_version']=1
        checkpoint=self.directory/'.reference-set-seed.json'
        state=json.loads(checkpoint.read_text()) if checkpoint.exists() else None
        if state and state['binding']!=binding:raise NeedsInput('needs_evidence','Frozen seed collection scope changed')
        seed=state['product'] if state else None
        if not seed:
            # Adopt a complete, authenticated capture left by the earlier entry
            # path. This verifies the original receipt rather than revisiting it.
            link=product_link(self.options['seed_url']);source=self.directory/(link['product_id']+'.source.json')
            if source.exists():
                proof=json.loads(source.read_text());asset=self.directory/(link['product_id']+'.png')
                candidate={'id':'seed','brand':proof['brand'],'category':proof['category'],'series':self.options.get('series','unspecified'),
                    'source_url':link['canonical_url'],'asset':str(asset.resolve()),'sha256':proof.get('asset_sha256'),'is_mock':False}
                if checker.valid_cached_product(candidate) and checker.frozen_seed_store(candidate):seed=candidate
            if not seed:seed=self.collect('seed',**session_arg)
        source=self.verified_reference_seed(seed,checker,state)
        if not state:write_json(checkpoint,{'binding':binding,'product':seed,'source_sha256':file_hash(source)})
        def consume(ident,info,evidence,download):return self._save_product(ident,info,evidence,download)
        references=checker.find(seed,consume,**session_arg)
        products=[seed]+[row["product"] for row in references]
        if not all(TmallDiscovery(self.options).valid_cached_product(product) for product in products):
            raise NeedsInput("needs_evidence","Reference collection is partial; inspect the product source manifests")
        result={"status":"collected","media_scope":self.options.get("media_scope","full"),"products":products,
            "canonical_ids":[product_link(p["source_url"])["product_id"] for p in products],"distinct_primary_hashes":len({p["sha256"] for p in products}),
            "discovery_manifest":str(discovery_path(self.options).resolve()),"model_calls":0,"image_generation_calls":0}
        if self.options.get('workbench_live'):
            result.update(platform='tmall',target_products=checker.count+1,
                insufficient_products=len(products)<checker.count+1,
                canonical_ids=['tmall:'+ident for ident in result['canonical_ids']])
        if checker.dataset:
            result['collection_dataset_version']=1
            result['product_archives']=[]
            for product in products:
                path=Path(product['asset']).with_suffix('.source.json')
                proof=json.loads(path.read_bytes())
                variants=proof['variants']
                public_id='tmall:'+proof['product_id'] if self.options.get('workbench_live') else proof['product_id']
                result['product_archives'].append({'product_id':public_id,'manifest':str(path),'sha256':file_hash(path),
                    'sku_count':len(variants['skus']),'skc_count':len(variants['skcs']),
                    'sku_with_images':sum(bool(row['images']) for row in variants['skus']),
                    'skc_with_images':sum(bool(row['images']) for row in variants['skcs'])})
        write_json(self.directory/"reference-set.json",result)
        return result

    def _collect_saved_reference_set(self):
        """人工保存的种子 + 同店 5 款：逐个归档成与在线采集相同的相册清单，再写 reference-set.json。"""
        from .tmall_discovery import TmallDiscovery
        manifest=self.saved_manifest
        checker=TmallDiscovery(self.options)
        seed_id=manifest["seed_product_id"]
        if product_link(self.options["seed_url"])["product_id"]!=seed_id:raise AgentError("Saved-page import seed differs from the task seed")
        products=[self.collect("seed")]
        for page in manifest["pages"]:
            if page["product_id"]!=seed_id:products.append(self.collect(page["product_id"]))
        incomplete=[p["source_url"] for p in products if not checker.valid_cached_product(p)]
        if incomplete:raise NeedsInput("needs_evidence","保存件商品的图片没有归档完整："+"、".join(incomplete))
        result={"status":"collected","media_scope":self.options.get("media_scope","full"),"products":products,
            "canonical_ids":[product_link(p["source_url"])["product_id"] for p in products],"distinct_primary_hashes":len({p["sha256"] for p in products}),
            "source":"saved_pages","saved_import":str(Path(self.options["saved_pages"]).resolve()),"model_calls":0,"image_generation_calls":0}
        if checker.dataset:
            result['collection_dataset_version']=1
            result['product_archives']=[]
            for product in products:
                path=Path(product['asset']).with_suffix('.source.json')
                proof=json.loads(path.read_bytes())
                variants=proof['variants']
                result['product_archives'].append({'product_id':proof['product_id'],'manifest':str(path),'sha256':file_hash(path),
                    'sku_count':len(variants['skus']),'skc_count':len(variants['skcs']),
                    'sku_with_images':sum(bool(row['images']) for row in variants['skus']),
                    'skc_with_images':sum(bool(row['images']) for row in variants['skcs'])})
        write_json(self.directory/"reference-set.json",result)
        return result

    def verified_reference_seed(self,seed,checker,state):
        source=Path(seed['asset']).with_suffix('.source.json')
        if not checker.valid_cached_product(seed):raise NeedsInput('needs_evidence','Seed collection is partial or its pixels changed')
        expected=product_link(self.options['seed_url'])
        if not source.resolve().is_relative_to(self.directory.resolve()):raise AgentError('Seed manifest escaped its dataset')
        proof=json.loads(source.read_text());capture=Path(seed['asset']).with_suffix('.capture.json' if proof['source']=='browser' else '.capture.html')
        if (seed['id']!='seed' or product_link(seed['source_url'])!=expected or proof['product_id']!=expected['product_id']
            or any(proof[k]!=seed[k] for k in ('source_url','brand','category')) or proof['asset_sha256']!=seed['sha256']):
            raise NeedsInput('needs_evidence','Frozen seed identity differs from its source receipt')
        if not capture.resolve().is_relative_to(self.directory.resolve()):raise AgentError('Seed capture escaped its dataset')
        if not capture.is_file() or file_hash(capture)!=proof['page_sha256']:raise NeedsInput('needs_evidence','Seed capture changed before collection resume')
        if state and state['source_sha256']!=file_hash(source):raise NeedsInput('needs_evidence','Frozen seed manifest changed')
        return source

    def validate_reference_resume(self):
        from .collection_recovery import is_resume_checkpoint_error
        from .tmall_discovery import TmallDiscovery
        try:
            if self.options.get('reference_manifest'):
                raise AgentError('Fixed reference-manifest recovery requires a separate checkpoint')
            checker=TmallDiscovery(self.options)
            seed_path=self.directory/'.reference-set-seed.json'
            catalog=checker.path.with_suffix('.catalog.json')
            for path in (seed_path,checker.path,catalog):
                if not path.resolve().is_relative_to(self.directory.resolve()):
                    raise AgentError('A checkpoint escaped its dataset')
            state=json.loads(seed_path.read_bytes())
            binding={key:self.options.get(key) for key in ('seed_url','account_id','media_scope','max_images','discovery_scope')}
            if self.options.get('media_limit_policy'):binding['media_limit_policy']=self.options['media_limit_policy']
            if checker.dataset:binding['collection_dataset_version']=1
            if state['binding']!=binding:raise AgentError('Frozen seed collection scope changed')
            seed=state['product']
            self.verified_reference_seed(seed,checker,state)
            metrics=self.directory/'collection-metrics.json'
            if metrics.is_file() and not checker.path.is_file() and not catalog.is_file():
                if len(json.loads(metrics.read_bytes()).get('navigations',[]))>1:
                    raise AgentError('Previously visited catalog has no remaining checkpoint')
            if checker.path.is_file():
                discovery=json.loads(checker.path.read_bytes())
                if discovery['binding']!=checker.discovery_binding(seed):raise AgentError('Frozen discovery scope changed')
                for row in discovery['verified']:
                    if not checker.valid_cached_product(row.get('product')):raise AgentError('A verified candidate asset is missing or changed')
            if catalog.is_file() and json.loads(catalog.read_bytes())['binding']!=checker.catalog_binding(seed):
                raise AgentError('Frozen store catalog scope changed')
        except (KeyError,TypeError,ValueError,OSError,AgentError) as error:
            if not is_resume_checkpoint_error(error):raise
            raise NeedsInput('collection_checkpoint',f'Checkpoint cannot be safely resumed ({error}); authorize a fresh collection or skip') from error

    def _collect_frozen_reference_set(self,*,session=None):
        from .tmall_discovery import TmallDiscovery,shop_origin
        source=Path(self.options["reference_manifest"]).resolve()
        if source.parent==self.directory.resolve():raise AgentError("Extend frozen references into a new output directory")
        document=json.loads(source.read_text());selected=document["products"]
        if len(selected)!=self.options.get("discovery_count",5)+1:raise AgentError("Frozen reference count does not match the requested set")
        links=[product_link(row["source_url"]) for row in selected]
        if not all(links) or len({link["product_id"] for link in links})!=len(selected):raise AgentError("Frozen references must have distinct Tmall identities")
        if links[0]!=product_link(self.options["seed_url"]):raise AgentError("Frozen seed URL does not match the request")
        proofs=[]
        for row,link in zip(selected,links):
            asset=Path(row["asset"]).resolve()
            if not asset.is_relative_to(source.parent) or not asset.is_file() or file_hash(asset)!=row["sha256"]:raise AgentError("Frozen reference asset is missing, changed or outside its dataset")
            proof=json.loads(asset.with_suffix(".source.json").read_text())
            if proof.get("product_id")!=link["product_id"] or proof.get("source_url")!=link["canonical_url"]:raise AgentError("Frozen source identity disagrees with its product")
            proofs.append(proof)
        seed=selected[0];catalog={"shop":proofs[0]["shop"],"shop_aliases":[shop_origin(proofs[0]["shop_url"])]}
        if document.get("discovery_manifest"):
            discovery=Path(document["discovery_manifest"]).resolve()
            if not discovery.is_relative_to(source.parent):raise AgentError("Frozen discovery evidence escaped its dataset")
            original=json.loads(discovery.read_text())
            if original["binding"]["source_url"]!=links[0]["canonical_url"]:raise AgentError("Frozen discovery seed changed")
            catalog={k:original["catalog"][k] for k in ("shop","shop_aliases")}
        elif document.get("shop_scope"):catalog=document["shop_scope"]
        for row,proof in zip(selected,proofs):
            same_category=self.options.get('discovery_scope','brand_category')=='brand_category'
            TmallDiscovery.check_scope(proof,seed,catalog,same_category=same_category)
            if row["brand"]!=seed["brand"] or (same_category and row["category"]!=seed["category"]):raise AgentError("Frozen product scope changed")
        binding={"source_sha256":file_hash(source),"identity_sha256":hashlib.sha256(json.dumps(proofs,sort_keys=True).encode()).hexdigest(),
            "media_scope":self.options.get("media_scope","full"),"max_images":self.options.get("max_images",20)}
        if self.options.get('discovery_scope')=='same_store':binding['discovery_scope']='same_store'
        progress=self.directory/"reference-set-progress.json"
        state=json.loads(progress.read_text()) if progress.exists() else {"binding":binding,"products":[],"status":"collecting"}
        if state["binding"]!=binding:raise NeedsInput("needs_evidence","Frozen full-collection inputs changed; use a new output directory")
        (self.directory/"reference-set.json").unlink(missing_ok=True)
        state.update(status="collecting");state.pop("reason",None);write_json(progress,state)
        cached={product_link(p["source_url"])["product_id"]:p for p in state["products"]}
        checker=TmallDiscovery(self.options);products=[];articles=set();hashes=set()
        self.urls.update({link["product_id"]:link["canonical_url"] for link in links})
        try:
            for index,(row,link,expected) in enumerate(zip(selected,links,proofs)):
                ident=link["product_id"];product=cached.get(ident)
                if not product:
                    manifest=self.directory/(ident+".source.json")
                    if manifest.exists():
                        prior=json.loads(manifest.read_text());product=row|{"asset":str((self.directory/(ident+".png")).resolve()),"sha256":prior.get("asset_sha256")}
                if checker.valid_cached_product(product):
                    prior=json.loads(Path(product["asset"]).with_suffix(".source.json").read_text())
                    try:TmallDiscovery.check_scope(prior,seed,catalog,articles,same_category=same_category)
                    except ProductUnavailable:product=None
                else:product=None
                if not product:product=self.collect("seed" if index==0 else ident,**({'session':session} if session is not None else {}))
                actual=json.loads(Path(product["asset"]).with_suffix(".source.json").read_text())
                if actual.get("source_url")!=link["canonical_url"]:raise NeedsInput("needs_evidence","Collected product left its frozen identity")
                article=TmallDiscovery.check_scope(actual,seed,catalog,articles,same_category=same_category)
                if expected.get("properties",{}).get("货号")!=actual.get("properties",{}).get("货号"):raise NeedsInput("needs_evidence","Frozen article number changed")
                if TmallDiscovery.identity_key(expected,catalog)!=TmallDiscovery.identity_key(actual,catalog):
                    raise NeedsInput("needs_evidence","Frozen shop listing identity changed")
                if product["sha256"] in hashes:raise NeedsInput("needs_evidence","Frozen products contain duplicate primary images")
                if not checker.valid_cached_product(product):raise NeedsInput("needs_evidence","Frozen product gallery is partial; inspect its source manifest")
                if article:articles.add(article)
                hashes.add(product["sha256"]);products.append(product)
                state.update(status="collecting",products=products);write_json(progress,state)
            result={"status":"collected","media_scope":self.options.get("media_scope","full"),"products":products,
                "canonical_ids":[link["product_id"] for link in links],"distinct_primary_hashes":len(hashes),"reference_manifest":str(source),"shop_scope":catalog,"model_calls":0,"image_generation_calls":0}
            state.update(status="complete",products=products);state.pop("reason",None);write_json(progress,state)
            write_json(self.directory/"reference-set.json",result);return result
        except (NeedsInput,ProductUnavailable) as error:
            state.update(status="paused",reason=error.reason if isinstance(error,NeedsInput) else "needs_evidence");write_json(progress,state)
            if isinstance(error,ProductUnavailable):raise NeedsInput("needs_evidence",str(error)) from error
            raise
