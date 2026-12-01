from __future__ import annotations

from contextlib import nullcontext

import hashlib
import json
import random
import re
import time
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit

from .session import ChromiumSession
from ..category_rules import apparel_family, diverse_catalog, sports_equipment
from ...domain import AgentError, NeedsInput, ProductUnavailable
from ...intake import normalized
from ...storage import file_hash, single_task_lock, write_json
from .browser import SNAPSHOT_JS, TmallBrowser, parse_snapshot


CATALOG_READY_JS=r"""() => Array.from(document.querySelectorAll('a[href]')).some(link => {
  try {
    const url = new URL(link.href), ids = url.searchParams.getAll('id'), box = link.getBoundingClientRect();
    return ['detail.tmall.com','item.taobao.com'].includes(url.hostname) && url.pathname === '/item.htm'
        && ids.length === 1 && /^[1-9]\d{0,19}$/.test(ids[0])
        && box.width > 0 && box.height > 0 && getComputedStyle(link).visibility === 'visible';
  } catch { return false; }
})"""


LISTING_JS=r"""() => {
 const anchors=Array.from(document.querySelectorAll('a[href]'));
 const itemId=a=>{
   try {const u=new URL(a.href), ids=u.searchParams.getAll('id');
     if (['detail.tmall.com','item.taobao.com'].includes(u.hostname)&&u.pathname==='/item.htm'&&ids.length===1&&/^[1-9]\d{0,19}$/.test(ids[0])) return ids[0];
   } catch {}
   return null;
 };
 // 商品卡片：向上最多 6 层、且不含其他商品链接的最外层容器；标题和销量取自卡片文字而非图片 alt。
 const card=(a,id)=>{
   let found=a;
   for (let node=a.parentElement,depth=1;node&&node!==document.body&&depth<6;node=node.parentElement,depth++) {
     if (Array.from(node.querySelectorAll('a[href]')).some(other=>{const key=itemId(other);return key&&key!==id;})) break;
     found=node;
   }
   return found;
 };
 const salesLabel=(a,box)=>{
   if (!a.getClientRects().length||getComputedStyle(a).visibility!=='visible') return '';
   const labels=[...new Set(box.innerText.match(/(?:月销|已售)\s*\d+(?:\.\d+)?\s*(?:万|千)?/g)||[])];
   return labels.length===1?labels[0].trim():'';
 };
 return {title:document.title,url:location.href,authenticated:!!document.querySelector('#J_SiteNavLogin a[href*="my_itaobao"]')?.textContent.trim(),
   links:anchors.filter(itemId).slice(0,200).map(a=>{const box=card(a,itemId(a));return {url:a.href,title:(a.title||a.querySelector('img')?.alt||'').trim().slice(0,200),
     text:a.innerText.trim().slice(0,500),card_text:box===a?'':box.innerText.trim().slice(0,500),sales_text:salesLabel(a,box)};}),
   next:anchors.filter(a=>a.rel==='next'||/^(下一页|下页|>|›|»)/.test(a.innerText.trim())||/下一页/.test((a.title||'')+(a.getAttribute('aria-label')||''))
     ||/(^|[\s_-])next($|[\s_-])/i.test(typeof a.className==='string'?a.className:'')).slice(0,5).map(a=>({url:a.href,raw_href:a.getAttribute('href'),text:a.innerText.trim()}))};
}"""

# 图片 alt 的通用占位词不是商品标题。
PLACEHOLDER_TITLES={'商品图片','宝贝图片','商品主图','图片','主图'}


def shop_url(value):
    u=urlsplit(value or "");host=u.hostname or ""
    valid=bool(re.fullmatch(r"shop[0-9]+\.taobao\.com",host) or (host.endswith(".tmall.com") and host.split(".")[0] not in {"detail","login","www","list","cart"}))
    if not valid or u.scheme!="https" or u.username or u.password or u.port not in {None,443} or u.path not in {"","/","/category.htm","/search.htm","/index.htm"}:
        raise AgentError("Expected an observed Taobao/Tmall store catalog URL")
    return value


def shop_origin(value):
    u=urlsplit(shop_url(value));return "https://"+u.hostname


def shop_location(value):
    return urlsplit(shop_url(value))._replace(query='',fragment='').geturl()


def public_shop_url(value):
    u=urlsplit(shop_url(value));query=parse_qs(u.query)
    allowed={k:v[0] for k,v in query.items() if k in {"topIds","pageNo","pageNum","page","search","orderType","keyword","cid"} and len(v)==1}
    return urlunsplit((u.scheme,u.netloc,u.path,urlencode(allowed),""))


def candidate_link(value):
    from .adapter import product_link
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
        title=next((line for value in (row.get('title',''),row.get('text',''),row.get('card_text','')) for entry in value.splitlines()
            if (line:=re.sub(r'^TOP\s*\d+\s*', '',entry.strip(),flags=re.IGNORECASE)) and line not in PLACEHOLDER_TITLES and
            not re.match(r'^(?:月销|已售|[￥¥])',line)), '')
        sold=re.search(r'(?:月销|已售)\s*([0-9]+(?:\.[0-9]+)?)\s*(万|千)?',row.get('sales_text',row.get('text','')))
        sales={'count':int(float(sold[1])*{'万':10_000,'千':1_000,None:1}[sold[2]]),'basis':sold[0][:32]} if sold else None
        # 店铺自己的榜单标记，例如“榜单第1名商品”或卡片角标“TOP 1”。
        ranked=re.search(r'榜单第\s*([0-9]{1,3})\s*名|^\s*TOP\s*([0-9]{1,3})\b',row.get('title','')+'\n'+row.get('text',''),re.IGNORECASE|re.MULTILINE)
        store_rank={'rank':int(ranked[1] or ranked[2]),'basis':ranked[0].strip()[:32]} if ranked and int(ranked[1] or ranked[2])>0 else None
        old=found.get(link["product_id"])
        if old:
            if not old.get('title'):old['title']=title
            if sales and not old.get('sales'):old['sales']=sales
            if store_rank and not old.get('store_rank'):old['store_rank']=store_rank
        elif len(found)<limit:
            found[link['product_id']]={'id':link['product_id'],'source_url':link['canonical_url'],'title':title}
            if sales:found[link['product_id']]['sales']=sales
            if store_rank:found[link['product_id']]['store_rank']=store_rank


def ranked_catalog(candidates):
    bases={row['sales']['basis'][:2] for row in candidates if row.get('sales')}
    if len(bases)!=1:return candidates,'store_order_unverified'
    return sorted(candidates,key=lambda row:row.get('sales',{}).get('count',-1),reverse=True),'observed_sales_partial' if any(not row.get('sales') for row in candidates) else 'observed_sales'


TIERED_ORDER='sales_then_store_rank_then_random'


def tiered_catalog(candidates,rng):
    """销量（同一口径）优先，其次店铺榜单名次，其余随机；每款只出现一次，结果随目录冻结。"""
    bases={row['sales']['basis'][:2] for row in candidates if row.get('sales')}
    comparable=len(bases)==1
    sales=[row for row in candidates if comparable and row.get('sales')]
    ranked=[row for row in candidates if row not in sales and row.get('store_rank')]
    rest=[row for row in candidates if row not in sales and row not in ranked]
    rng.shuffle(rest)
    tiers=(('sales',sorted(sales,key=lambda row:-row['sales']['count'])),
        ('store_rank',sorted(ranked,key=lambda row:row['store_rank']['rank'])),('random',rest))
    return [row|{'rank_basis':basis} for basis,rows in tiers for row in rows],TIERED_ORDER


def discovery_path(options):
    from .adapter import product_link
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
        self.dataset=options.get('collection_dataset_version')==1
        self.sales_rank=options.get('discovery_rank')
        self.rank_sales=self.sales_rank in ('observed_sales','verified_sales')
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

    def catalog_binding(self,seed):
        binding={k:seed[k] for k in ("source_url","brand","category","sha256")}
        binding.update(count=self.count,limit=self.limit,pages=self.pages)
        if not self.same_category:binding['discovery_scope']='same_store'
        if self.rank_sales:binding['discovery_rank']=self.sales_rank
        if self.entry=='seed_click':binding['discovery_entry']='seed_click'
        if self.dataset:binding['collection_dataset_version']=1
        return binding

    def _catalog(self,seed,*,session=None):
        from playwright.sync_api import TimeoutError
        cached=self.frozen_seed_store(seed) if self.entry!='seed_click' or self.dataset else None
        if self.dataset and cached is None:
            raise NeedsInput('needs_evidence','The archived seed has no verified store entry')
        path=self.path.with_suffix(".catalog.json")
        binding=self.catalog_binding(seed)
        progress=json.loads(path.read_text()) if path.exists() else {}
        if progress and progress.get("binding")!=binding:raise NeedsInput("needs_evidence","Frozen catalog scope changed; use a new output/run")
        if progress:
            self.check_scope(progress["seed_store"],seed,same_category=self.same_category)
            if cached:
                saved=progress['seed_store']
                matches=(shop_location(cached['shop_url'])==shop_location(saved['shop_url'])) if self.dataset else cached['shop_url']==saved['shop_url']
                if cached['shop']!=saved['shop'] or not matches:
                    raise NeedsInput("needs_evidence","Catalog store disagrees with the frozen seed")
            if progress.get("result"):return progress["result"]
        aliases=set(progress.get("aliases",[]));records=progress.get("pages",[])
        found={r["id"]:r for r in progress.get("candidates",[])};seen_pages={r["url"] for r in records}
        source=progress.get("seed_store_source","live_seed_page")
        def checkpoint(next_url,result=None):
            store={k:info[k] for k in ("source_url","brand","category","shop","shop_url")}
            store["shop_url"]=public_shop_url(store["shop_url"])
            write_json(path,{"binding":binding,"seed_store":store,"seed_store_source":source,"aliases":sorted(aliases),
                "pages":records,"candidates":list(found.values()),"next_url":public_shop_url(next_url) if next_url else None,"result":result})
        if callable(session):session=session()
        reuse_seed_page=session is not None and self.entry=='seed_click'
        on_seed_page=reuse_seed_page and candidate_link(getattr(session.page,'url',''))==candidate_link(seed['source_url'])
        direct=bool(progress or cached and (not self.dataset or not on_seed_page))
        if direct:
            if not progress:source='frozen_capture'
            info=progress["seed_store"] if progress else cached;entry=shop_url(info["shop_url"])
            destination=progress.get("next_url") or entry
            if progress and not self.same_catalog(destination,aliases):raise NeedsInput("needs_evidence","Saved catalog navigation left the observed store")
        with (nullcontext(session) if session is not None else ChromiumSession(self.options)) as session:
            if direct:
                session.navigate(destination);session.check_risk()
            else:
                if not on_seed_page:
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
                if self.dataset and cached:
                    if (candidate_link(snapshot['url'])!=candidate_link(seed['source_url'])
                        or snapshot.get('shop')!=cached['shop']
                        or not snapshot.get('shop_url')
                        or shop_location(snapshot['shop_url'])!=shop_location(cached['shop_url'])):
                        raise NeedsInput('needs_evidence','The open seed store differs from the archived product')
                    info=cached | {'shop_url':snapshot['shop_url']}
                else:info=parse_snapshot(seed["source_url"],snapshot,allow_unknown_category=not self.same_category)
                self.check_scope(info,seed,same_category=self.same_category)
                if not info.get("shop") or not info.get("shop_url"):raise NeedsInput("needs_evidence","The seed page has no verifiable store link")
                entry=shop_url(info["shop_url"])
                if not snapshot.get("authenticated"):
                    if snapshot.get("login_prompt"):session.require_login("Store discovery requires the saved platform login")
                    raise NeedsInput("platform_timeout","Account header is not ready for store discovery")
                session.save(True)
                aliases.add(shop_origin(entry))
                if self.entry!='seed_click' or self.dataset:checkpoint(entry)
                locator=session.page.get_by_title(info["shop"],exact=True).first.locator("xpath=ancestor::a[1]")
                session.follow_link(locator,entry)
            aliases.add(shop_origin(entry))
            for page_number in range(len(records),self.pages):
                session.check_risk();origin=shop_origin(session.page.url)
                if page_number and origin not in aliases:raise NeedsInput("needs_evidence","Catalog pagination left the seed store")
                aliases.add(origin)
                observed_recovery=getattr(session,'verification_recoveries',0)
                try:
                    session.page.wait_for_function(CATALOG_READY_JS,timeout=10000)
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
            if self.sales_rank=='verified_sales':candidates,order=tiered_catalog(candidates,self.random)
            elif self.rank_sales:candidates,order=ranked_catalog(candidates)
            else:
                self.random.shuffle(candidates)
                candidates.sort(key=lambda row:seed['category'] not in row['title'])
            if self.options.get('visual_pipeline')==1:
                candidates=diverse_catalog(candidates,seed['category'] if seed['category']!='unclassified' else info.get('title',''))
            result={"shop":info["shop"],"shop_url":public_shop_url(entry),"shop_aliases":sorted(aliases),"pages":records,
                "seed_store_source":source,"candidate_order":order,
                "candidates":candidates}
            checkpoint(None,result)
            return result

    def frozen_seed_store(self,seed):
        """Reuse a hash-bound observed store link; legacy captures keep the live path."""
        return self.archived_store_evidence(seed)

    def archived_store_evidence(self,product):
        asset=Path(product["asset"]).resolve();base=Path(self.options["asset_directory"]).resolve()
        if not asset.is_relative_to(base):raise NeedsInput("needs_evidence","Seed asset is outside the collection directory")
        manifest=asset.with_suffix(".source.json");capture=asset.with_suffix(".capture.json")
        if not manifest.exists() or not capture.exists():return None
        if not all(path.resolve().is_relative_to(base) for path in (manifest,capture)):
            raise NeedsInput('needs_evidence','Product evidence is outside the collection directory')
        receipt=json.loads(manifest.read_text())
        if file_hash(capture)!=receipt.get("page_sha256") or file_hash(asset)!=product["sha256"]:
            raise NeedsInput("needs_evidence","Frozen seed capture or asset hash changed")
        evidence=json.loads(capture.read_text());info=evidence.get("product")
        saved=receipt.get('source_kind')==evidence.get('source_kind')=='manual_saved_page'
        if not isinstance(info,dict) or not (saved or evidence.get('authenticated') is True):return None
        if receipt.get("source")!="browser" or not info.get("shop") or not info.get("shop_url"):return None
        link=candidate_link(info.get("source_url",""))
        if not link or link["canonical_url"]!=product["source_url"] or info.get("id")!=link["product_id"] or receipt.get("asset_sha256")!=product["sha256"]:
            raise NeedsInput("needs_evidence","Frozen store evidence does not match the seed")
        self.check_scope(info,product,same_category=self.same_category)
        if any(receipt.get(k)!=info.get(k) for k in ("brand","category","shop","shop_url")):
            raise NeedsInput("needs_evidence","Frozen store metadata disagrees with its capture")
        shop_url(info["shop_url"])
        return info

    def archived_candidate(self,candidate,seed):
        path=Path(self.options['asset_directory'])/(candidate['id']+'.png')
        manifest=path.with_suffix('.source.json')
        if not manifest.is_file():return None
        if not manifest.resolve().is_relative_to(Path(self.options['asset_directory']).resolve()):
            raise NeedsInput('collection_checkpoint','Candidate receipt escaped the collection directory')
        proof=json.loads(manifest.read_bytes())
        if proof.get('collection_status')!='complete':return None
        product={'id':candidate['id'],'brand':proof['brand'],'category':proof['category'],'series':seed['series'],
            'source_url':candidate['source_url'],'asset':str(path.resolve()),'sha256':proof.get('asset_sha256'),'is_mock':False}
        if not self.valid_cached_product(product):
            raise NeedsInput('collection_checkpoint','Previously archived candidate images changed')
        info=self.archived_store_evidence(product)
        if not info:raise NeedsInput('collection_checkpoint','Previously archived candidate store evidence is missing')
        return info,product
    @staticmethod
    def same_catalog(value,aliases):
        try:return shop_origin(value) in aliases
        except (AgentError,ValueError):return False

    @staticmethod
    def check_scope(info,seed,store=None,articles=(),*,same_category=True,seed_category_id=None):
        category_matches=normalized(info["category"])==normalized(seed["category"])
        if seed_category_id and info.get('category_id'):category_matches=info['category_id']==seed_category_id
        if normalized(info["brand"])!=normalized(seed["brand"]) or (same_category and not category_matches):raise ProductUnavailable("Candidate brand/category differs from seed")
        if store and (normalized(info.get("shop") or "")!=normalized(store["shop"]) or not TmallDiscovery.same_catalog(info.get("shop_url"),store["shop_aliases"])):
            raise ProductUnavailable("Candidate is not from the seed store")
        key=TmallDiscovery.identity_key(info,store)
        if key and key in articles:raise ProductUnavailable("Candidate repeats a collected article number or shop listing")
        return key

    @staticmethod
    def identity_key(info,store=None):
        """有货号用货号；否则用店铺名+店铺链接+商品名称作为去重与核对键。"""
        article=normalized(info.get("properties",{}).get("货号") or "")
        if article:return article
        title=normalized(info.get("title") or "")
        if not title or not info.get("shop") or not info.get("shop_url"):return ""
        # 已核验属于种子店铺时，用冻结目录中固定的店铺域名，避免 tmall/taobao 别名生成不同的键。
        try:origin=shop_origin(min(store["shop_aliases"]) if store and store.get("shop_aliases") else info["shop_url"])
        except (AgentError,ValueError):return ""
        return "listing:"+normalized(info["shop"])+"|"+origin+"|"+title

    def find(self,seed,consume=None,*,session=None):
        try:
            with single_task_lock(self.path.parent,reentrant=False):
                return self._find(seed,consume,session=session) if session is not None else self._find(seed,consume)
        except AgentError as error:
            if "Another task is running" in str(error):raise NeedsInput("resource_busy","This discovery dataset is already being updated") from error
            raise

    def discovery_binding(self,seed):
        binding={k:seed[k] for k in ("source_url","brand","category")}
        binding.update(count=self.count,seed_sha256=seed["sha256"],media_scope=self.options.get("media_scope","full"),max_images=self.options.get("max_images",20))
        if not self.same_category:binding['discovery_scope']='same_store'
        if self.rank_sales:binding['discovery_rank']=self.sales_rank
        if self.options.get('media_limit_policy'):binding['media_limit_policy']=self.options['media_limit_policy']
        if self.sales_rank=='verified_sales':binding['discovery_entry']=self.entry
        if self.dataset:binding['collection_dataset_version']=1
        return binding

    def _find(self,seed,consume=None,*,session=None):
        binding=self.discovery_binding(seed)
        state=json.loads(self.path.read_text()) if self.path.exists() else {"binding":binding,"verified":[],"rejected":[],"status":"discovering"}
        if state["binding"]!=binding:raise NeedsInput("needs_evidence","Frozen discovery scope changed; use a new output/run")
        session_arg={'session':session} if session is not None else {}
        if "catalog" not in state:
            try:
                if callable(session) and not self.dataset:session_arg['session']=session()
                state["catalog"]=self.catalog(seed,**session_arg);write_json(self.path,state)
            except NeedsInput as error:
                state.update(status="paused",reason=error.reason);write_json(self.path,state);raise
        catalog=state["catalog"];accepted=[];articles=set();hashes={seed["sha256"]}
        primary_sources=set()
        seed_manifest=Path(seed["asset"]).with_suffix(".source.json")
        seed_category_id=None
        if seed_manifest.exists():
            receipt=json.loads(seed_manifest.read_text())
            if self.dataset:seed_category_id=receipt.get('category_id')
            if self.dataset and receipt.get('gallery'):primary_sources.add(receipt['gallery'][0]['source_url'])
            if receipt.get("shop") and (normalized(receipt["shop"])!=normalized(catalog["shop"]) or (receipt.get("shop_url") and not self.same_catalog(receipt["shop_url"],catalog["shop_aliases"]))):
                raise NeedsInput("needs_evidence","Seed store identity changed from the frozen discovery scope")
            article=self.identity_key(receipt,catalog)
            if article:articles.add(article)
        verified={r["id"]:r for r in state["verified"]};rejected={r["id"] for r in state["rejected"]}
        try:
            candidates=catalog['candidates']
            if saved:=getattr(self,'saved_products',{}):
                # The user already supplied these same-store pages. Prefer their verified local archives.
                candidates=[{'id':key,'source_url':p['source_url']} for key,p in saved.items() if p['id']!='seed']+[
                    p for p in candidates if p['id'] not in saved]
            if self.sales_rank=='verified_sales' and catalog['candidate_order']!=TIERED_ORDER:
                raise NeedsInput('needs_evidence','Store catalog was frozen under an older ordering rule; use a new output/run')
            read_product=getattr(self,'read_product',None) or TmallBrowser(self.options).read
            for candidate in candidates[:self.limit]:
                ident=candidate["id"]
                if ident in rejected:continue
                prior=verified.get(ident)
                if prior and (not consume or self.valid_cached_product(prior.get("product"))):
                    item=prior
                else:
                    if prior and (self.dataset or self.options.get('require_resume_checkpoint')):
                        raise NeedsInput('collection_checkpoint','A verified candidate checkpoint changed; authorize a fresh collection or skip')
                    def screen(info):
                        if self.options.get('visual_pipeline')==1 and sports_equipment(info.get('category'),info.get('title')):
                            raise ProductUnavailable('Candidate is sports equipment outside the apparel sample')
                        if self.dataset and info.get('image_url') in primary_sources:
                            raise ProductUnavailable('Candidate main image source repeats a collected product')
                        return self.check_scope(info,seed,catalog,articles,same_category=self.same_category,
                            seed_category_id=seed_category_id)
                    def inspect(info,evidence,download=None,*,product=None):
                        if product is not None and ident in getattr(self,'saved_products',{}):
                            # Inventory verified the shop/seller ID or a user confirmed this exact archive.
                            # A locally saved page may have no shop anchor to compare against catalog aliases.
                            key=self.identity_key(info,catalog)
                            if self.same_category and normalized(info['category'])!=normalized(seed['category']):
                                raise ProductUnavailable('Candidate category differs from seed')
                        else:key=screen(info)
                        article=normalized(info.get("properties",{}).get("货号") or "")
                        if self.rank_sales and not self.dataset and re.search(r'鞋|帽类|斜挎包|背包|箱包|被子|四季被|床品|枕|家纺',info['category']):
                            raise ProductUnavailable('Category is outside the apparel sample')
                        item={"id":ident,"brand":info["brand"],"category":info["category"],"series":seed["series"],"source_url":info["source_url"],
                            "title":info.get("title"),"article_number":article,"identity_key":key,"shop":info.get("shop"),"shop_url":info.get("shop_url"),"observed_at":time.time()}
                        if not article:item["article_number_source"]="not_provided_by_page"
                        if self.sales_rank=='verified_sales':
                            item.update({k:candidate[k] for k in ('rank_basis','sales','store_rank') if k in candidate})
                        if consume:
                            if product is None:product=consume(ident,info,evidence,download)
                            if self.sales_rank=='verified_sales' and not self.valid_cached_product(product):
                                raise ProductUnavailable('Candidate gallery lacks complete in-scope evidence')
                            if product["sha256"] in hashes:raise ProductUnavailable("Candidate primary image duplicates a collected product")
                            item["product"]=product
                        return item
                    try:
                        saved_product=getattr(self,'saved_products',{}).get(ident)
                        if saved_product:
                            if not self.valid_cached_product(saved_product):
                                raise NeedsInput('collection_checkpoint','保存的商品凭据已变化')
                            asset=Path(saved_product['asset'])
                            proof=json.loads(asset.with_suffix('.source.json').read_bytes())
                            capture=asset.with_suffix('.capture.json')
                            if file_hash(capture)!=proof['page_sha256']:
                                raise NeedsInput('collection_checkpoint','保存的商品网页凭据已变化')
                            archived=(json.loads(capture.read_bytes())['product'],saved_product)
                        else:archived=self.archived_candidate(candidate,seed) if self.dataset and consume else None
                        if archived:
                            info,product=archived
                            item=inspect(info,None,product=product)
                        elif consume:
                            if callable(session):session_arg['session']=session()
                            screening={'screen':screen} if self.dataset else {}
                            item=read_product(candidate["source_url"],inspect,**session_arg,**screening)
                        else:
                            if callable(session):session_arg['session']=session()
                            info,evidence=read_product(candidate["source_url"],**session_arg);item=inspect(info,evidence)
                    except ProductUnavailable as error:
                        state["rejected"].append({"id":ident,"reason":str(error)});write_json(self.path,state);continue
                    except NeedsInput as error:
                        if error.reason not in {'needs_evidence','page_unviewable'}:raise
                        state["rejected"].append({"id":ident,"reason":"identity_incomplete",
                            "missing":list(getattr(error,'fields',())),"detail":str(error)[:200]});write_json(self.path,state);continue
                    verified[ident]=item;state["verified"]=list(verified.values());write_json(self.path,state)
                # 旧检查点没有 identity_key 时沿用其货号。
                key=item.get("identity_key",item.get("article_number"))
                if (key and key in articles) or (item.get("product") and item["product"]["sha256"] in hashes):
                    state["rejected"].append({"id":ident,"reason":"duplicate_article_or_asset"});write_json(self.path,state);continue
                if key:articles.add(key)
                if item.get("product"):
                    hashes.add(item["product"]["sha256"])
                    if self.dataset:
                        proof=json.loads(Path(item['product']['asset']).with_suffix('.source.json').read_bytes())
                        primary_sources.add(proof['gallery'][0]['source_url'])
                accepted.append(item)
                if len(accepted)>=self.count:break
            state.update(status="complete" if len(accepted)>=self.count else "insufficient",selected_ids=[r["id"] for r in accepted])
            state.pop('reason',None)
            write_json(self.path,state)
            if len(accepted)<self.count and not self.options.get("workbench_live"):raise NeedsInput("needs_evidence","Not enough distinct, verified same-store brand/category products within the discovery budget")
            return accepted
        except NeedsInput as error:
            state.update(status="insufficient" if state.get("status")=="insufficient" else "paused",reason=error.reason);write_json(self.path,state);raise

    def valid_cached_product(self,product):
        if not product:return False
        path=Path(product["asset"])
        root=Path(self.options["asset_directory"]).resolve()
        if not path.resolve().is_relative_to(root) or not path.is_file() or file_hash(path)!=product["sha256"]:return False
        manifest=path.with_suffix(".source.json")
        if not manifest.resolve().is_relative_to(root) or not manifest.is_file():return False
        proof=json.loads(manifest.read_text())
        if proof.get("collection_status")!="complete" or proof.get("media_scope","full")!=self.options.get("media_scope","full"):return False
        if self.dataset and (proof.get('collection_dataset_version')!=1 or not isinstance(proof.get('variants'),dict)
            or proof.get('source_url')!=product['source_url'] or proof.get('asset_sha256')!=product['sha256']):return False
        if self.options.get('media_limit_policy')=='verified_cap':
            limit=self.options.get('max_images',20)
            if proof.get('source_kind')!='manual_saved_page' and (proof.get('image_cap')!=limit or not 1<=len(proof.get('gallery',[]))<=limit):return False
        if self.options.get("media_scope","full")=="full":
            from .browser import has_archived_detail, product_detail
            gallery=proof.get('gallery',[])
            has_detail=has_archived_detail(gallery,proof.get('media_occurrences',[]),proof.get('duplicate_sources',[])) if self.dataset else any(product_detail(row) for row in gallery)
            if not has_detail and proof.get('source_kind')!='manual_saved_page':return False
        for row in proof.get("gallery",[]):
            for key,sha in (("path","sha256"),("original_path","original_sha256")):
                asset=Path(row[key])
                if not asset.resolve().is_relative_to(root) or not asset.is_file() or file_hash(asset)!=row[sha]:return False
        return bool(proof.get("gallery"))
