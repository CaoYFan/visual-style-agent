from __future__ import annotations

from contextlib import ExitStack, nullcontext

import json
import re
import time
from urllib.parse import parse_qs, urljoin, urlsplit

from .browser_session import ChromiumSession
from .domain import AgentError, NeedsInput
from .http_assets import https_url
from .storage import canonical,write_json


# Confirmed shared platform price notice; its presence is not product-description evidence.
PLATFORM_NOTICE_IMAGE="O1CN01XU1Y2d1Sk7fIMOkeU_!!6000000002284-2-tps-1125-1446"
PLATFORM_PLACEHOLDER_IMAGE="O1CN01xN0lYV1QN6FJYemEM_!!6000000001963-2-tps-790-300"


def product_detail(row):
    path=urlsplit(row.get("url") or row.get("source_url") or "").path
    return row.get("role")=="detail" and not any(v in path for v in (PLATFORM_NOTICE_IMAGE,PLATFORM_PLACEHOLDER_IMAGE,'spaceball.gif')) and not path.endswith(('/s.gif','/t.gif'))


# 页面图片读取上限，含重复图；高于 max_images 上限，截断由下载上限与此标记分别记录。
DOM_IMAGE_LIMIT=200
SNAPSHOT_JS=r"""() => {
 const DOM_IMAGE_LIMIT=__DOM_IMAGE_LIMIT__;
 const area=document.getElementById('page-content-area')||document.body;
 const text=area.innerText||'';
 const start=text.indexOf('参数信息\n\n');
 let end=start<0?-1:text.indexOf('\n\n尺码信息',start);
 if(end<0&&start>=0)end=text.indexOf('\n\n图文详情',start);
 const nav=document.querySelector('#J_SiteNavLogin a[href*="my_itaobao"]');
 const shopLabel=Array.from(area.querySelectorAll('span[title]')).find(e=>/旗舰店|专卖店|专营店/.test(e.title));
 const shopAnchor=shopLabel?.closest('a[href]');
 const properties={};
 for(const row of area.querySelectorAll('[class^="generalParamsInfoItem--"],[class^="emphasisParamsInfoItem--"]')){
   const emphasis=row.className.startsWith('emphasisParamsInfoItem--');
   const title=row.querySelector('[class^="generalParamsInfoItemTitle--"],[class^="emphasisParamsInfoItemTitle--"]')?.textContent?.trim();
   const subtitle=row.querySelector('[class^="generalParamsInfoItemSubTitle--"],[class^="emphasisParamsInfoItemSubTitle--"]')?.textContent?.trim();
   if(title&&subtitle)properties[emphasis?subtitle:title]=emphasis?title:subtitle;
 }
 const sourceOf=i=>i.getAttribute('data-ks-lazyload')||i.getAttribute('data-src')||i.getAttribute('data-original')||i.currentSrc||i.src;
 const images=Array.from(area.querySelectorAll('img')).filter(i=>!i.classList.contains('desc_anchor')&&(/^(mainPic--|thumbnailPic--|descV8-)/.test(i.className)||(i.classList.contains('richImg')&&i.closest('.descV8-richtext')))).slice(0,DOM_IMAGE_LIMIT).map(i=>({
   role:i.className.startsWith('mainPic--')?'main':i.className.startsWith('thumbnailPic--')?'gallery':'detail',
   url:sourceOf(i),width:i.naturalWidth,height:i.naturalHeight}));
 return {url:location.href,title:document.title,product_title:area.querySelector('[class^="mainTitle--"]')?.textContent?.trim()||'',
   parameters:start>=0?text.slice(start,end>start?end:start+5000):'',properties,images,
   description_candidates:Array.from(area.querySelectorAll('img')).filter(i=>i.closest('[class*="desc"],[class*="Desc"]')&&/alicdn\.com/.test(i.src)).slice(0,DOM_IMAGE_LIMIT).map(i=>({url:i.currentSrc||i.src,source_url:sourceOf(i),class:i.className,parent_class:i.parentElement?.className||''})),
   shop:shopLabel?.title||null,shop_url:shopAnchor?.href||null,
   authenticated:!!nav&&!!nav.textContent?.trim()&&!/登录/.test(nav.textContent),
   login_prompt:/请登录/.test(document.querySelector('#J_SiteNavLogin')?.innerText||''),
   login_frame:Array.from(document.querySelectorAll('iframe')).some(f=>/login\.taobao\.com/.test(f.src)&&f.getBoundingClientRect().height>100),
   jsonld:Array.from(document.querySelectorAll('script[type="application/ld+json"]')).slice(0,20).map(s=>s.textContent.slice(0,500000))};
}""".replace("__DOM_IMAGE_LIMIT__",str(DOM_IMAGE_LIMIT))


def media_url(value):
    value=https_url(urljoin("https://detail.tmall.com/",value))
    host=urlsplit(value).hostname
    if not host or not (host=="alicdn.com" or host.endswith(".alicdn.com")):raise AgentError("Product media must come from the observed Alibaba image CDN")
    return value


def response_product(body,ident):
    """Keep only the requested item's fields, never persist complete API/account payloads."""
    if len(body)>4_000_000:return None
    text=body.decode("utf-8",errors="replace").strip()
    if not text.startswith("{"):
        match=re.fullmatch(r"[\w.$]+\((.*)\);?",text,re.S)
        if not match:return None
        text=match[1]
    value=json.loads(text)
    if any(any(code in str(row) for code in ("SESSION_EXPIRED","USER_VALIDATE","RGV587","NEED_LOGIN")) for row in value.get("ret",[])):
        raise NeedsInput("login","Platform product response requires login or verification")
    data=value.get("data",{});item=data.get("item",{})
    item_id=str(item.get("itemId") or item.get("id") or "")
    if item_id!=ident:return None
    props={}
    for group in data.get("props",{}).get("groupProps",[]):
        if not isinstance(group,dict):continue
        for rows in group.values():
            if isinstance(rows,list):
                for row in rows:
                    if isinstance(row,dict):props.update({k:v for k,v in row.items() if k in {"品牌","填充物","品类","类目","细分款式","货号","裤长","裤型","腰型","裤门襟"} and isinstance(v,str)})
    return {"id":item_id,"title":item.get("title"),"category_id":str(item.get("categoryId") or "") or None,
        "brand":props.get("品牌"),"properties":props,"images":[v for v in item.get("images",[]) if isinstance(v,str)][:20]}


def parse_snapshot(url,snapshot,responses=(),*,allow_unknown_category=False):
    from .tmall import product_link, product_page
    requested=product_link(url);final=product_link(snapshot["url"])
    if not requested or not final or requested["product_id"]!=final["product_id"]:raise NeedsInput("login","The browser left the requested product page")
    ident=requested["product_id"];rows=[r for r in responses if r.get("id")==ident]
    if rows and any(r!=rows[0] for r in rows[1:]):raise NeedsInput("needs_evidence","Conflicting product responses")
    network=rows[0] if rows else {}
    props={k:v for k,v in snapshot.get("properties",{}).items() if isinstance(k,str) and isinstance(v,str)}
    lines=[s.strip() for s in snapshot.get("parameters","").splitlines() if s.strip()]
    for index,line in enumerate(lines[:-1]):
        if line in {"品牌","填充物","品类","类目","细分款式","货号","材质成分"} and line not in props:props[line]=lines[index+1]
    brand=props.get("品牌") or network.get("brand")
    title=snapshot.get("product_title") or network.get("title")
    if network.get("brand") and props.get("品牌") and network["brand"]!=props["品牌"]:raise NeedsInput("needs_evidence","Product brand sources disagree")
    category=props.get("品类") or props.get("类目")
    category_source="product_property" if category else None
    if not category and props.get('细分款式')=='冲锋衣':
        category='冲锋衣';category_source='product_subcategory_property'
    if not category and title and "羽绒服" in title and any(v in (props.get("填充物") or network.get("properties",{}).get("填充物", "")) for v in ("鹅绒","鸭绒","羽绒")):
        category="羽绒服";category_source="product_title_and_filling"
    if (not category and title and re.search(r'卫衣|连帽衫',title) and not re.search(r'套装|两件套|三件套',title)
        and props.get('袖长类型') in {'长袖','短袖','无袖'} and props.get('是否连帽') in {'是','否'}):
        category='卫衣';category_source='product_title_and_sweatshirt_properties'
    if (not category and title and re.search(r'长裤|短裤|休闲裤|阔腿裤|直筒裤|西装裤|卫裤|牛仔裤|工装裤|喇叭裤|西裤|裤子',title)
        and not re.search(r'套装|两件套|三件套|裤袜|袜子|裙裤|裤裙',title)
        and any((props|network.get('properties',{})).get(k) for k in ('裤长','裤型','腰型','裤门襟'))):
        category='裤装';category_source='product_title_and_pants_properties'
    if not category and allow_unknown_category and not snapshot.get('jsonld'):
        category='unclassified';category_source='not_provided_by_page'
    assets=[];occurrences=[];seen=set();unresolved_details=0
    ordered=sorted(snapshot.get("images",[]),key=lambda i:{"main":0,"gallery":1,"detail":2}.get(i.get("role"),3))
    ordered += [{"url":v,"role":"gallery","network_fallback":True} for v in network.get("images",[])]
    for row in ordered:
        try:source=media_url(row["url"])
        except (AgentError,ValueError,TypeError):
            if row.get("role")=="detail":unresolved_details+=1
            continue
        if row.get("role")=="detail" and not product_detail(row) and PLATFORM_NOTICE_IMAGE not in urlsplit(source).path:
            unresolved_details+=1;continue
        if urlsplit(source).path.endswith(("/s.gif","/t.gif")):continue
        role="notice" if PLATFORM_NOTICE_IMAGE in urlsplit(source).path else row.get("role","gallery")
        if not row.get('network_fallback') or source not in seen:
            occurrences.append({'source_order':len(occurrences)+1,'source_url':source,'role':role,
                'order_evidence':'network_fallback' if row.get('network_fallback') else 'dom'})
        if source in seen:continue
        seen.add(source);assets.append({"url":source,"role":role})
    if not brand or not category or not title or not assets:
        # Older structured public pages remain supported without manufacturing JSON-LD.
        scripts=snapshot.get("jsonld",[])
        if scripts:
            html="<title>"+snapshot.get("title","")+"</title>"+"".join("<script type='application/ld+json'>"+s+"</script>" for s in scripts)
            info=product_page(url,html);info.update(title=title,images=[{"url":info["image_url"],"role":"main"}],identity_source="jsonld")
            return info
        raise NeedsInput("needs_evidence","Product identity, category or gallery is missing from the actual Tmall page")
    variant=parse_qs(urlsplit(snapshot["url"]).query).get("skuId",[None])[0]
    if variant is not None and not re.fullmatch(r"[0-9]{1,30}",variant):variant=None
    return {"id":ident,"variant_id":variant,"brand":brand,"category":category,"title":title,"shop":snapshot.get("shop"),"shop_url":snapshot.get("shop_url"),"properties":props,
        "category_source":category_source,"category_id":network.get("category_id"),"source_url":requested["canonical_url"],
        "image_url":assets[0]["url"],"images":assets,"media_occurrences":occurrences,"unresolved_detail_images":unresolved_details,"description_candidates":snapshot.get("description_candidates",[]),"identity_source":"tmall_response_and_dom" if rows else "tmall_dom"}


class TmallBrowser:
    def __init__(self,options):
        self.options=options
        if options.get("media_scope","full") not in {"full","main"}:raise AgentError("Unknown product media scope")

    def read(self,url,consume=None,*,session=None):
        from .tmall import product_link
        from playwright.sync_api import Error, TimeoutError
        ident=product_link(url)["product_id"]
        try:
            shared=session is not None
            with (nullcontext(session) if shared else ChromiumSession(self.options)) as session, ExitStack() as cleanup:
                responses=[];risk=[]
                session.media_cache={};session.media_cache_bytes=0
                session.media_stats={"browser_cache_hits":0,"cdn_requests":0}
                def recoveries():return getattr(session,'verification_recoveries',0)
                def pending_risk():
                    return any(kind!='captcha' or epoch==recoveries() for kind,epoch in risk)
                def response(row):
                    self.capture_media(session,row)
                    path=urlsplit(row.url).path.lower()
                    if not any(name in path for name in ("mtop.taobao.pcdetail.data.get","mtop.taobao.detail.getdetail")):return
                    if row.status in {401,403,429}:risk.append(('access',recoveries()));return
                    try:
                        body=row.body()
                        value=response_product(body,ident)
                        if value and value not in responses:responses.append(value)
                    except NeedsInput:
                        login=any(code in body for code in (b'SESSION_EXPIRED',b'NEED_LOGIN'))
                        risk.append(('login' if login else 'captcha',recoveries()))
                    except (Error,ValueError,TypeError,AttributeError):pass
                session.page.on("response",response)
                if shared:cleanup.callback(session.page.remove_listener,'response',response)
                session.navigate(url)
                session.check_risk()
                remaining=max(1,session.deadline-time.monotonic())
                observed_recovery=recoveries()
                try:
                    session.page.wait_for_function("() => !!document.querySelector('script[type=\"application/ld+json\"]') || (!!document.querySelector('[class^=\"mainTitle--\"]') && !!document.querySelector('#J_SiteNavLogin')?.innerText.trim() && (document.getElementById('page-content-area')?.innerText||'').includes('品牌')) || /登录|验证|captcha/i.test(document.title) || /login\\.taobao\\.com/.test(location.hostname)",timeout=remaining*1000)
                except TimeoutError:
                    session.check_risk()
                    if pending_risk():session.require_login("Platform product response requires login or verification")
                    if recoveries()==observed_recovery:raise
                session.check_risk()
                if consume and self.options.get("media_scope","full")=="full":
                    headings=session.page.get_by_text("图文详情",exact=True)
                    if headings.count():
                        session.charge("scroll_detail")
                        try:
                            headings.last.scroll_into_view_if_needed(timeout=max(1,min(5,session.deadline-time.monotonic()))*1000)
                            session.page.wait_for_function("() => Array.from(document.querySelectorAll('img[class*=\"descV8-\"],.descV8-richtext img.richImg')).some(i => {const s=i.getAttribute('data-ks-lazyload')||i.getAttribute('data-src')||i.getAttribute('data-original')||i.src;return /alicdn\\.com/.test(s)&&!s.includes("+json.dumps(PLATFORM_NOTICE_IMAGE)+")&&!s.includes("+json.dumps(PLATFORM_PLACEHOLDER_IMAGE)+")&&!/spaceball\\.gif|\\/s\\.gif$/.test(s)})",timeout=max(1,min(12,session.deadline-time.monotonic()))*1000)
                        except TimeoutError:pass
                session.check_risk();session.charge("read_product");snapshot=session.page.evaluate(SNAPSHOT_JS)
                if pending_risk() or snapshot.get("login_frame") or re.search(r"登录|验证码|安全验证|访问受限|captcha",snapshot.get("title",""),re.I):session.require_login("Tmall requires user login or verification")
                final=product_link(snapshot["url"])
                if not final or final["product_id"]!=ident:session.require_login("The browser left the requested product")
                authenticated=snapshot.get("authenticated",False)
                previous=session_status_safe(session)
                if previous=="authenticated" and not authenticated:
                    if snapshot.get("login_prompt"):session.require_login("Stored platform session is no longer authenticated")
                    raise NeedsInput("platform_timeout","Account header is not ready; saved login state was preserved")
                session.save(authenticated)
                try:info=parse_snapshot(url,snapshot,responses,allow_unknown_category=self.options.get('discovery_scope')=='same_store')
                except NeedsInput:
                    # Keep only public product fields; never page/account HTML,
                    # cookies or the complete platform API response.
                    if self.options.get('asset_directory'):
                        from pathlib import Path
                        safe={k:snapshot.get(k) for k in ('url','title','product_title','properties','parameters','images','shop','shop_url','authenticated')}
                        write_json(Path(self.options['asset_directory'])/'.diagnostics'/(ident+'.json'),safe)
                    raise
                if info.get("shop_url"):
                    from urllib.parse import urlunsplit
                    shop=urlsplit(info["shop_url"]);info["shop_url"]=urlunsplit((shop.scheme,shop.netloc,shop.path,"",""))
                if consume:
                    info["media_scope"]=self.options.get("media_scope","full")
                    info["excluded_by_scope"]=0
                    if info["media_scope"]=="main":
                        info["excluded_by_scope"]=len(info["images"])-1;info["images"]=info["images"][:1]
                        info["unrequested_modules"]=["gallery_images","detail_images"];info["missing_modules"]=[]
                    else:
                        info["missing_modules"]=[] if any(product_detail(i) for i in info["images"]) else ["detail_images"]
                        if len(snapshot.get("images",[]))>=DOM_IMAGE_LIMIT:info["missing_modules"].append("dom_image_limit")
                        if info.get("unresolved_detail_images"):info["missing_modules"].append("lazy_detail_images")
                evidence=canonical({"product":info,"authenticated":authenticated,"responses":responses}).encode()
                if consume:
                    info["transfer_stats"]=session.media_stats
                    try:result=consume(info,evidence,lambda source:self.download(session,source))
                    except NeedsInput as error:
                        if error.reason not in {"login","platform_restricted"}:session.check_risk();session.save(authenticated)
                        raise
                    session.check_risk();session.save(authenticated)
                    return result
                return info,evidence
        except NeedsInput:raise
        except TimeoutError as error:raise NeedsInput("platform_timeout","Tmall page did not become ready before the browser deadline") from error
        except Error as error:raise NeedsInput("platform_connection","Chromium page or connection failed") from error

    @staticmethod
    def capture_media(session,response):
        from playwright.sync_api import Error
        try:
            source=media_url(response.url)
            if source in session.media_cache or response.status!=200 or response.request.resource_type!="image" or not response.headers.get("content-type","").startswith("image/"):return
            if int(response.headers.get("content-length","0"))>25_000_000 or session.media_cache_bytes>=100_000_000:return
            body=response.body()
            if not body or len(body)>25_000_000 or session.media_cache_bytes+len(body)>100_000_000:return
            session.media_cache[source]=body;session.media_cache_bytes+=len(body)
        except (AgentError,Error,AttributeError,ValueError):return

    @staticmethod
    def download(session,source):
        source=media_url(source);session.check_risk()
        metrics=getattr(session,'metrics',None)
        if source in session.media_cache:
            session.media_stats["browser_cache_hits"]+=1
            if metrics:metrics.cache_hit()
            return session.media_cache[source]
        # Separate request context: platform cookies are never sent to the image CDN.
        client=session.playwright.request.new_context()
        try:
            for _ in range(4):
                session.check_risk();session.before_media_request()
                session.check_risk()
                with (metrics.media_request() if metrics else nullcontext()):
                    session.media_stats["cdn_requests"]+=1
                    response=client.get(source,timeout=10000,max_redirects=0)
                    try:
                        if response.status in {301,302,303,307,308}:
                            source=media_url(urljoin(source,response.headers.get("location","")));continue
                        if response.status in {401,403,429}:
                            if metrics and response.status in {403,429}:
                                session.pause_account('platform_restricted','Image CDN restricted collection; automatic access stopped')
                            session.require_login("Image CDN restricted collection; account paused as a precaution")
                        if response.status!=200:raise AgentError("CDN image download failed")
                        if int(response.headers.get("content-length","0"))>25_000_000:raise AgentError("CDN image exceeds download limit")
                        data=response.body()
                        if len(data)>25_000_000:raise AgentError("CDN image exceeds download limit")
                        return data
                    finally:response.dispose()
            raise AgentError("Too many CDN redirects")
        finally:client.dispose()


def session_status_safe(session):
    from .browser_session import session_status
    return session_status(session.options).get("status")
