from __future__ import annotations

from contextlib import nullcontext

import hashlib
import json
import random
import re
import time
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit

from .browser_session import ChromiumSession
from .domain import AgentError, NeedsInput, ProductUnavailable
from .intake import normalized
from .storage import file_hash, single_task_lock, write_json
from .tmall_browser import SNAPSHOT_JS, TmallBrowser, parse_snapshot


LISTING_JS=r"""() => ({title:document.title,url:location.href,authenticated:!!document.querySelector('#J_SiteNavLogin a[href*="my_itaobao"]')?.textContent.trim(),links:Array.from(document.querySelectorAll('a[href]')).filter(a=>{
 try {const u=new URL(a.href);return ['detail.tmall.com','item.taobao.com'].includes(u.hostname)&&u.pathname==='/item.htm';}catch{return false;}
}).slice(0,200).map(a=>({url:a.href,title:(a.title||a.querySelector('img')?.alt||'').trim().slice(0,200),text:a.innerText.trim().slice(0,500)})),
next:Array.from(document.querySelectorAll('a[href]')).filter(a=>a.rel==='next'||/^(下一页|下页)/.test(a.innerText.trim())).slice(0,5).map(a=>({url:a.href,raw_href:a.getAttribute('href'),text:a.innerText.trim()}))})"""


def shop_url(value):
    u=urlsplit(value or "");host=u.hostname or ""
    valid=bool(re.fullmatch(r"shop[0-9]+\.taobao\.com",host) or (host.endswith(".tmall.com") and host.split(".")[0] not in {"detail","login","www","list","cart"}))
    if not valid or u.scheme!="https" or u.username or u.password or u.port not in {None,443} or u.path not in {"","/","/category.htm","/search.htm","/index.htm"}:
        raise AgentError("Expected an observed Taobao/Tmall store catalog URL")
    return value


def shop_origin(value):
    u=urlsplit(shop_url(value));return "https://"+u.hostname


def public_shop_url(value):
    u=urlsplit(shop_url(value));query=parse_qs(u.query)
    allowed={k:v[0] for k,v in query.items() if k in {"topIds","pageNo","pageNum","page","search","orderType","keyword","cid"} and len(v)==1}
    return urlunsplit((u.scheme,u.netloc,u.path,urlencode(allowed),""))


def candidate_link(value):
    from .tmall import product_link
    try:
        u=urlsplit(value)
        if u.hostname not in {"detail.tmall.com","item.taobao.com"} or u.scheme!="https" or u.username or u.password or u.port not in {None,443} or u.path!="/item.htm":return None
        values=parse_qs(u.query,keep_blank_values=True).get("id",[])
        if len(values)!=1 or not re.fullmatch(r"[1-9][0-9]{0,19}",values[0]):return None
        return product_link("https://detail.tmall.com/item.htm?id="+values[0])
    except (ValueError,AgentError):return None


def merge_candidates(found,rows,seed_url,limit):
    for row in rows:
        link=candidate_link(row.get("url",""))
        if not link or link["canonical_url"]==seed_url:continue
        title=next((line for value in (row.get('title',''),row.get('text','')) for entry in value.splitlines()
            if (line:=re.sub(r'^TOP\s*\d+\s*', '',entry.strip(),flags=re.IGNORECASE)) and
            not re.match(r'^(?:月销|已售|[￥¥])',line)), '')
        sold=re.search(r'(?:月销|已售)\s*([0-9]+(?:\.[0-9]+)?)\s*(万|千)?',row.get('text',''))
        sales={'count':int(float(sold[1])*{'万':10_000,'千':1_000,None:1}[sold[2]]),'basis':sold[0][:32]} if sold else None
        old=found.get(link["product_id"])
        if old:
            if not old.get('title'):old['title']=title
            if sales and not old.get('sales'):old['sales']=sales
        elif len(found)<limit:
            found[link['product_id']]={'id':link['product_id'],'source_url':link['canonical_url'],'title':title}
            if sales:found[link['product_id']]['sales']=sales


def ranked_catalog(candidates):
    bases={row['sales']['basis'][:2] for row in candidates if row.get('sales')}
    if len(bases)!=1:return candidates,'store_order_unverified'
    return sorted(candidates,key=lambda row:row.get('sales',{}).get('count',-1),reverse=True),'observed_sales_partial' if any(not row.get('sales') for row in candidates) else 'observed_sales'


def discovery_path(options):
    from .tmall import product_link
    seed=product_link(options.get("seed_url",""))
    if not seed:raise AgentError("Discovery requires a Tmall seed URL")
    key=hashlib.sha256((seed["canonical_url"]+":"+str(options.get("account_id",""))).encode()).hexdigest()[:24]
    return Path(options["asset_directory"])/".discovery"/(key+".json")


class TmallDiscovery:
    def __init__(self,options):
        self.options=options;self.path=discovery_path(options)
        self.random=random.SystemRandom()
        self.count=options.get("discovery_count",5);self.limit=options.get("candidate_limit",20);self.pages=options.get("discovery_pages",3)
        self.same_category=options.get('discovery_scope','brand_category')=='brand_category'
        self.rank_sales=options.get('discovery_rank')=='observed_sales'
        if options.get('discovery_scope','brand_category') not in {'brand_category','same_store'}:raise AgentError('Unknown store discovery scope')
        # seed_click：即使有冻结的店铺证据，也从种子商品页点击店铺链接进店，用于留下真实点击证据。
        self.entry=options.get('discovery_entry','frozen_store')
        if self.entry not in {'frozen_store','seed_click'}:raise AgentError('Unknown store discovery entry')
        if any(type(v) is not int for v in (self.count,self.limit,self.pages)) or not 1<=self.count<=20 or not 1<=self.pages<=3 or not self.count<=self.limit<=20:
            raise AgentError("Invalid bounded store discovery limits")

    def catalog(self,seed,*,session=None):
        from playwright.sync_api import Error,TimeoutError
        try:return self._catalog(seed,session=session) if session is not None else self._catalog(seed)
        except TimeoutError as error:raise NeedsInput("platform_timeout","Store catalog did not become ready") from error
        except Error as error:raise NeedsInput("platform_connection","Store browser connection failed") from error

    def _catalog(self,seed,*,session=None):
        from playwright.sync_api import TimeoutError
        cached=self.frozen_seed_store(seed)
        path=self.path.with_suffix(".catalog.json")
        binding={k:seed[k] for k in ("source_url","brand","category","sha256")}
        binding.update(count=self.count,limit=self.limit,pages=self.pages)
        if not self.same_category:binding['discovery_scope']='same_store'
        if self.rank_sales:binding['discovery_rank']='observed_sales'
        if self.entry=='seed_click':binding['discovery_entry']='seed_click';cached=None
        progress=json.loads(path.read_text()) if path.exists() else {}
        if progress and progress.get("binding")!=binding:raise NeedsInput("needs_evidence","Frozen catalog scope changed; use a new output/run")
        if progress:
            self.check_scope(progress["seed_store"],seed,same_category=self.same_category)
            if cached and any(cached.get(k)!=progress["seed_store"].get(k) for k in ("shop","shop_url")):
                raise NeedsInput("needs_evidence","Catalog store disagrees with the frozen seed")
            if progress.get("result"):return progress["result"]
        aliases=set(progress.get("aliases",[]));records=progress.get("pages",[])
        found={r["id"]:r for r in progress.get("candidates",[])};seen_pages={r["url"] for r in records}
        source=progress.get("seed_store_source","frozen_capture" if cached else "live_seed_page")
        def checkpoint(next_url,result=None):
            store={k:info[k] for k in ("source_url","brand","category","shop","shop_url")}
            store["shop_url"]=public_shop_url(store["shop_url"])
            write_json(path,{"binding":binding,"seed_store":store,"seed_store_source":source,"aliases":sorted(aliases),
                "pages":records,"candidates":list(found.values()),"next_url":public_shop_url(next_url) if next_url else None,"result":result})
        direct=bool(cached or progress)
        if direct:
            info=progress["seed_store"] if progress else cached;entry=shop_url(info["shop_url"])
            destination=progress.get("next_url") or entry
            if progress and not self.same_catalog(destination,aliases):raise NeedsInput("needs_evidence","Saved catalog navigation left the observed store")
        with (nullcontext(session) if session is not None else ChromiumSession(self.options)) as session:
            if direct:
                session.navigate(destination);session.check_risk()
            else:
                session.navigate(seed["source_url"])
                session.check_risk()
                observed_recovery=getattr(session,'verification_recoveries',0)
                try:
                    session.page.wait_for_function("() => (!!document.querySelector('[class^=\"mainTitle--\"]') && !!document.querySelector('#J_SiteNavLogin')?.innerText.trim() && (document.getElementById('page-content-area')?.innerText||'').includes('品牌')) || /登录|验证|captcha/i.test(document.title)",timeout=20000)
                except TimeoutError:
                    session.check_risk()
                    if getattr(session,'verification_recoveries',0)==observed_recovery:raise
                session.check_risk();session.charge("read_seed_store")
                snapshot=session.page.evaluate(SNAPSHOT_JS)
                if snapshot.get("login_frame") or (snapshot.get("login_prompt") and not snapshot.get("authenticated")):session.require_login("Store discovery requires user login or verification")
                info=parse_snapshot(seed["source_url"],snapshot,allow_unknown_category=not self.same_category)
                self.check_scope(info,seed,same_category=self.same_category)
                if not info.get("shop") or not info.get("shop_url"):raise NeedsInput("needs_evidence","The seed page has no verifiable store link")
                entry=shop_url(info["shop_url"])
                if not snapshot.get("authenticated"):
                    if snapshot.get("login_prompt"):session.require_login("Store discovery requires the saved platform login")
                    raise NeedsInput("platform_timeout","Account header is not ready for store discovery")
                session.save(True)
                aliases.add(shop_origin(entry));checkpoint(entry)
                locator=session.page.get_by_title(info["shop"],exact=True).first.locator("xpath=ancestor::a[1]")
                session.follow_link(locator,entry)
            aliases.add(shop_origin(entry))
            for page_number in range(len(records),self.pages):
                session.check_risk();origin=shop_origin(session.page.url)
                if page_number and origin not in aliases:raise NeedsInput("needs_evidence","Catalog pagination left the seed store")
                aliases.add(origin)
                observed_recovery=getattr(session,'verification_recoveries',0)
                try:
                    session.page.wait_for_function("() => Array.from(document.querySelectorAll('a[href]')).some(a=>{try{const u=new URL(a.href);return ['detail.tmall.com','item.taobao.com'].includes(u.hostname)&&u.pathname==='/item.htm'}catch{return false}})",timeout=10000)
                except TimeoutError:
                    session.check_risk()
                    if getattr(session,'verification_recoveries',0)==observed_recovery:
                        raise NeedsInput("needs_evidence","Store catalog has no visible product links")
                session.check_risk();session.charge("read_store_catalog");listing=session.page.evaluate(LISTING_JS)
                if direct and not listing.get("authenticated"):raise NeedsInput("platform_timeout","Store account header is not ready; saved login was preserved")
                if normalized(info["shop"]) not in normalized(listing["title"]):raise NeedsInput("needs_evidence","Store catalog name disagrees with the seed")
                public=public_shop_url(listing["url"])
                if public in seen_pages:break
                seen_pages.add(public);records.append({"url":public,"title":listing["title"]})
                merge_candidates(found,listing["links"],seed["source_url"],200*self.pages if self.rank_sales else self.limit)
                if (not self.rank_sales and len(found)>=min(self.limit,self.count*2)) or page_number+1>=self.pages:break
                next_row=next((row for row in listing.get("next",[]) if self.same_catalog(row["url"],aliases)),None)
                if not next_row:break
                checkpoint(next_row["url"])
                target=session.page.locator("a[href="+json.dumps(next_row["raw_href"],ensure_ascii=False)+"]").first
                session.follow_link(target,next_row["url"])
            session.save(True)
            candidates=list(found.values());order='randomized_frozen'
            if self.rank_sales:candidates,order=ranked_catalog(candidates)
            else:
                self.random.shuffle(candidates)
                candidates.sort(key=lambda row:seed['category'] not in row['title'])
            result={"shop":info["shop"],"shop_url":public_shop_url(entry),"shop_aliases":sorted(aliases),"pages":records,
                "seed_store_source":source,"candidate_order":order,
                "candidates":candidates}
            checkpoint(None,result)
            return result

    def frozen_seed_store(self,seed):
        """Reuse a hash-bound observed store link; legacy captures keep the live path."""
        asset=Path(seed["asset"]).resolve();base=Path(self.options["asset_directory"]).resolve()
        if not asset.is_relative_to(base):raise NeedsInput("needs_evidence","Seed asset is outside the collection directory")
        manifest=asset.with_suffix(".source.json");capture=asset.with_suffix(".capture.json")
        if not manifest.exists() or not capture.exists():return None
        receipt=json.loads(manifest.read_text())
        if file_hash(capture)!=receipt.get("page_sha256") or file_hash(asset)!=seed["sha256"]:
            raise NeedsInput("needs_evidence","Frozen seed capture or asset hash changed")
        evidence=json.loads(capture.read_text());info=evidence.get("product")
        if not isinstance(info,dict) or evidence.get("authenticated") is not True:return None
        if receipt.get("source")!="browser" or not info.get("shop") or not info.get("shop_url"):return None
        link=candidate_link(info.get("source_url",""))
        if not link or link["canonical_url"]!=seed["source_url"] or info.get("id")!=link["product_id"] or receipt.get("asset_sha256")!=seed["sha256"]:
            raise NeedsInput("needs_evidence","Frozen store evidence does not match the seed")
        self.check_scope(info,seed,same_category=self.same_category)
        if any(receipt.get(k)!=info.get(k) for k in ("brand","category","shop","shop_url")):
            raise NeedsInput("needs_evidence","Frozen store metadata disagrees with its capture")
        shop_url(info["shop_url"])
        return info

    @staticmethod
    def same_catalog(value,aliases):
        try:return shop_origin(value) in aliases
        except (AgentError,ValueError):return False

    @staticmethod
    def check_scope(info,seed,store=None,articles=(),*,same_category=True):
        if normalized(info["brand"])!=normalized(seed["brand"]) or (same_category and normalized(info["category"])!=normalized(seed["category"])):raise ProductUnavailable("Candidate brand/category differs from seed")
        if store and (normalized(info.get("shop") or "")!=normalized(store["shop"]) or not TmallDiscovery.same_catalog(info.get("shop_url"),store["shop_aliases"])):
            raise ProductUnavailable("Candidate is not from the seed store")
        article=normalized(info.get("properties",{}).get("货号") or "")
        if article and article in articles:raise ProductUnavailable("Candidate repeats a collected article/model number")
        return article

    def find(self,seed,consume=None,*,session=None):
        try:
            with single_task_lock(self.path.parent,reentrant=False):
                return self._find(seed,consume,session=session) if session is not None else self._find(seed,consume)
        except AgentError as error:
            if "Another task is running" in str(error):raise NeedsInput("resource_busy","This discovery dataset is already being updated") from error
            raise

    def _find(self,seed,consume=None,*,session=None):
        binding={k:seed[k] for k in ("source_url","brand","category")}
        binding.update(count=self.count,seed_sha256=seed["sha256"],media_scope=self.options.get("media_scope","full"),max_images=self.options.get("max_images",20))
        if not self.same_category:binding['discovery_scope']='same_store'
        if self.rank_sales:binding['discovery_rank']='observed_sales'
        state=json.loads(self.path.read_text()) if self.path.exists() else {"binding":binding,"verified":[],"rejected":[],"status":"discovering"}
        if state["binding"]!=binding:raise NeedsInput("needs_evidence","Frozen discovery scope changed; use a new output/run")
        session_arg={'session':session} if session is not None else {}
        if "catalog" not in state:
            try:
                if callable(session):session_arg['session']=session()
                state["catalog"]=self.catalog(seed,**session_arg);write_json(self.path,state)
            except NeedsInput as error:
                state.update(status="paused",reason=error.reason);write_json(self.path,state);raise
        catalog=state["catalog"];accepted=[];articles=set();hashes={seed["sha256"]}
        seed_manifest=Path(seed["asset"]).with_suffix(".source.json")
        if seed_manifest.exists():
            receipt=json.loads(seed_manifest.read_text())
            if receipt.get("shop") and (normalized(receipt["shop"])!=normalized(catalog["shop"]) or (receipt.get("shop_url") and not self.same_catalog(receipt["shop_url"],catalog["shop_aliases"]))):
                raise NeedsInput("needs_evidence","Seed store identity changed from the frozen discovery scope")
            article=normalized(receipt.get("properties",{}).get("货号") or "")
            if article:articles.add(article)
        verified={r["id"]:r for r in state["verified"]};rejected={r["id"] for r in state["rejected"]}
        try:
            for candidate in catalog["candidates"][:self.limit]:
                ident=candidate["id"]
                if ident in rejected:continue
                prior=verified.get(ident)
                if prior and (not consume or self.valid_cached_product(prior.get("product"))):
                    item=prior
                else:
                    def inspect(info,evidence,download=None):
                        article=self.check_scope(info,seed,catalog,articles,same_category=self.same_category)
                        if self.rank_sales and re.search(r'鞋|帽类|斜挎包|背包|箱包|被子|四季被|床品|枕|家纺',info['category']):
                            raise ProductUnavailable('Category is outside the apparel sample')
                        item={"id":ident,"brand":info["brand"],"category":info["category"],"series":seed["series"],"source_url":info["source_url"],
                            "title":info.get("title"),"article_number":article,"shop":info.get("shop"),"shop_url":info.get("shop_url"),"observed_at":time.time()}
                        if consume:
                            product=consume(ident,info,evidence,download)
                            if product["sha256"] in hashes:raise ProductUnavailable("Candidate primary image duplicates a collected product")
                            item["product"]=product
                        return item
                    try:
                        if callable(session):session_arg['session']=session()
                        if consume:item=TmallBrowser(self.options).read(candidate["source_url"],lambda info,evidence,download:inspect(info,evidence,download),**session_arg)
                        else:
                            info,evidence=TmallBrowser(self.options).read(candidate["source_url"],**session_arg);item=inspect(info,evidence)
                    except ProductUnavailable as error:
                        state["rejected"].append({"id":ident,"reason":str(error)});write_json(self.path,state);continue
                    except NeedsInput as error:
                        if error.reason!="needs_evidence":raise
                        state["rejected"].append({"id":ident,"reason":"identity_incomplete"});write_json(self.path,state);continue
                    verified[ident]=item;state["verified"]=list(verified.values());write_json(self.path,state)
                if item.get("article_number") in articles or (item.get("product") and item["product"]["sha256"] in hashes):
                    state["rejected"].append({"id":ident,"reason":"duplicate_article_or_asset"});write_json(self.path,state);continue
                article=item.get("article_number")
                if article:articles.add(article)
                if item.get("product"):hashes.add(item["product"]["sha256"])
                accepted.append(item)
                if len(accepted)>=self.count:break
            state.update(status="complete" if len(accepted)>=self.count else "insufficient",selected_ids=[r["id"] for r in accepted])
            write_json(self.path,state)
            if len(accepted)<self.count:raise NeedsInput("needs_evidence","Not enough distinct, verified same-store brand/category products within the discovery budget")
            return accepted
        except NeedsInput as error:
            state.update(status="insufficient" if state.get("status")=="insufficient" else "paused",reason=error.reason);write_json(self.path,state);raise

    def valid_cached_product(self,product):
        if not product:return False
        path=Path(product["asset"])
        root=Path(self.options["asset_directory"]).resolve()
        if not path.resolve().is_relative_to(root) or not path.is_file() or file_hash(path)!=product["sha256"]:return False
        manifest=path.with_suffix(".source.json")
        if not manifest.exists():return False
        proof=json.loads(manifest.read_text())
        if proof.get("collection_status")!="complete" or proof.get("media_scope","full")!=self.options.get("media_scope","full"):return False
        if self.options.get("media_scope","full")=="full":
            from .tmall_browser import product_detail
            if not any(product_detail(row) for row in proof.get("gallery",[])):return False
        for row in proof.get("gallery",[]):
            for key,sha in (("path","sha256"),("original_path","original_sha256")):
                asset=Path(row[key])
                if not asset.resolve().is_relative_to(root) or not asset.is_file() or file_hash(asset)!=row[sha]:return False
        return bool(proof.get("gallery"))
