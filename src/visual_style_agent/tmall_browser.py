from __future__ import annotations

from contextlib import ExitStack, nullcontext

import json
import logging
import re
import time
from urllib.parse import parse_qs, urljoin, urlsplit

from .browser_session import ChromiumSession, HTTP_ACCESS_REASONS
from .domain import AgentError, NeedsInput, PLATFORM_ACCOUNT_PAUSES, ProductUnavailable
from .http_assets import https_url
from .storage import canonical,write_json


# Confirmed shared platform price notice; its presence is not product-description evidence.
PLATFORM_NOTICE_IMAGE="O1CN01XU1Y2d1Sk7fIMOkeU_!!6000000002284-2-tps-1125-1446"
PLATFORM_PLACEHOLDER_IMAGE="O1CN01xN0lYV1QN6FJYemEM_!!6000000001963-2-tps-790-300"
DETAIL_RESPONSE_NAMES=("mtop.taobao.pcdetail.data.get","mtop.taobao.detail.getdetail")
VERIFICATION_CATEGORY_LABELS=('商品类目','所属类目','商品类别')


class ProductEvidenceMissing(NeedsInput):
    def __init__(self,fields):
        self.fields=tuple(fields)
        super().__init__('needs_evidence','Product evidence missing: '+', '.join(self.fields))


def product_detail(row):
    path=urlsplit(row.get("url") or row.get("source_url") or "").path
    return row.get("role")=="detail" and not any(v in path for v in (PLATFORM_NOTICE_IMAGE,PLATFORM_PLACEHOLDER_IMAGE,'spaceball.gif')) and not path.endswith(('/s.gif','/t.gif'))


def has_archived_detail(gallery,occurrences,duplicates):
    if any(product_detail(row) for row in gallery):return True
    hashes={row['sha256'] for row in gallery}
    sources={row['source_url'] for row in gallery}
    sources.update(row['source_url'] for row in duplicates if row['sha256'] in hashes)
    return any(row['source_url'] in sources and product_detail(row) for row in occurrences)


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
 const item=window.__ICE_APP_CONTEXT__?.loaderData?.home?.data?.res?.item;
 const urlId=new URL(location.href).searchParams.get('id');
 const currentCategoryId=urlId && String(item?.itemId)===urlId ? String(item?.categoryId??'') : '';
 const shopLabel=Array.from(area.querySelectorAll('span[title]')).find(e=>/旗舰店|专卖店|专营店/.test(e.title));
 const shopAnchor=shopLabel?.closest('a[href]');
 const properties={};
 for(const row of area.querySelectorAll('[class^="generalParamsInfoItem--"],[class^="emphasisParamsInfoItem--"]')){
   const emphasis=row.className.startsWith('emphasisParamsInfoItem--');
   const title=row.querySelector('[class^="generalParamsInfoItemTitle--"],[class^="emphasisParamsInfoItemTitle--"]')?.textContent?.trim();
   const subtitle=row.querySelector('[class^="generalParamsInfoItemSubTitle--"],[class^="emphasisParamsInfoItemSubTitle--"]')?.textContent?.trim();
   if(title&&subtitle)properties[emphasis?subtitle:title]=emphasis?title:subtitle;
 }
 const sourcesOf=i=>[i.getAttribute('data-ks-lazyload'),i.getAttribute('data-src'),i.getAttribute('data-original'),i.currentSrc,i.src].filter(Boolean);
 const sourceOf=i=>sourcesOf(i)[0];
 const images=Array.from(area.querySelectorAll('img')).filter(i=>!i.classList.contains('desc_anchor')&&(/^(mainPic--|thumbnailPic--|descV8-)/.test(i.className)||(i.classList.contains('richImg')&&i.closest('.descV8-richtext')))).slice(0,DOM_IMAGE_LIMIT).map(i=>({
   role:i.className.startsWith('mainPic--')?'main':i.className.startsWith('thumbnailPic--')?'gallery':'detail',
   url:sourceOf(i)||'',alternate_urls:sourcesOf(i).slice(1),width:i.naturalWidth,height:i.naturalHeight}));
 return {url:location.href,title:document.title,product_title:area.querySelector('[class^="mainTitle--"]')?.textContent?.trim()||'',
   /* VARIANT_FIELDS */
   parameters:start>=0?text.slice(start,end>start?end:start+5000):'',properties,images,current_category_id:currentCategoryId,
   description_candidates:Array.from(area.querySelectorAll('img')).filter(i=>i.closest('[class*="desc"],[class*="Desc"]')&&/alicdn\.com/.test(i.src)).slice(0,DOM_IMAGE_LIMIT).map(i=>({url:i.currentSrc||i.src,source_url:sourceOf(i),class:i.className,parent_class:i.parentElement?.className||''})),
   shop:shopLabel?.title||null,shop_url:shopAnchor?.href||null,
   authenticated:!!nav&&!!nav.textContent?.trim()&&!/登录/.test(nav.textContent),
   login_prompt:/请登录/.test(document.querySelector('#J_SiteNavLogin')?.innerText||''),
   login_frame:Array.from(document.querySelectorAll('iframe')).some(f=>/login\.taobao\.com/.test(f.src)&&f.getBoundingClientRect().height>100),
   jsonld:Array.from(document.querySelectorAll('script[type="application/ld+json"]')).slice(0,20).map(s=>s.textContent.slice(0,500000))};
}""".replace("__DOM_IMAGE_LIMIT__",str(DOM_IMAGE_LIMIT))
DATASET_SNAPSHOT_JS=SNAPSHOT_JS.replace('/* VARIANT_FIELDS */',r"""
   sku_base:(() => {
     const base=window.__ICE_APP_CONTEXT__?.loaderData?.home?.data?.res?.skuBase;
     if (!base || !urlId || String(item?.itemId)!==urlId) return null;
     const list=value=>Array.isArray(value)?value:[];
     const fields=['pid','vid','skuId','skcId','propPath','image'];
     const copy=row=>Object.fromEntries(fields.filter(key=>['string','number'].includes(typeof row?.[key])
       && String(row[key]).length<=4096).map(key=>[key,row[key]]));
     return {props:list(base.props).slice(0,20).map(prop=>({...copy(prop),values:list(prop?.values).slice(0,200).map(copy)})),
       skus:list(base.skus).slice(0,1000).map(copy),skcs:list(base.skcs).slice(0,200).map(copy),
       source_truncated:list(base.props).length>20 || list(base.skus).length>1000 || list(base.skcs).length>200
         || list(base.props).slice(0,20).some(prop=>list(prop?.values).length>200)};
   })(),
""")


def media_url(value):
    value=https_url(urljoin("https://detail.tmall.com/",value))
    host=urlsplit(value).hostname
    if not host or not (host=="alicdn.com" or host.endswith(".alicdn.com")):raise AgentError("Product media must come from the observed Alibaba image CDN")
    return value


def original_media_url(source):
    parts=urlsplit(media_url(source))
    if parts.query:return source
    # Keep the explicit file extension. A suffix by itself does not identify the original format.
    path=re.sub(r'(\.(?:jpe?g|png|webp))(?:(?:_q\d+|_\d+x\d+)\.jpg(?:_\.webp)?|_\.webp)$',
        r'\1',parts.path,flags=re.I)
    return parts._replace(path=path).geturl()


def album_downloads(images):
    result=[];seen={}
    for row in images:
        if row['role'] not in {'main','gallery'}:
            result.append(row)
            continue
        source=row['url']
        original=original_media_url(source)
        parts=urlsplit(original)
        key=parts._replace(netloc='img.alicdn.com').geturl() if parts.netloc in {'img.alicdn.com','gw.alicdn.com'} else original
        if key in seen:
            seen[key].setdefault('aliases',[]).append(row)
            continue
        entry=row | ({'download_url':original} if original!=source else {})
        seen[key]=entry
        result.append(entry)
    return result


def detail_source(row):
    state='missing_source'
    for value in (row.get('url'),*row.get('alternate_urls',[])):
        if not value:continue
        if isinstance(value,str) and value.startswith(('data:','blob:')):
            return None,'inline_or_blob_source'
        try:source=media_url(value)
        except (AgentError,ValueError,TypeError):return None,'unsupported_source'
        if PLATFORM_NOTICE_IMAGE in urlsplit(source).path or product_detail({'role':'detail','url':source}):
            return source,None
        state='known_placeholder'
    return None,state


def response_product(body,ident,*,variant_sources=None):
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
    if variant_sources is not None and isinstance(data.get('skuBase'),dict):
        from .tmall_variants import sku_rows
        base=sku_rows(data['skuBase'])
        if len(variant_sources)<4 and base not in variant_sources:variant_sources.append(base)
    props={}
    for group in data.get("props",{}).get("groupProps",[]):
        if not isinstance(group,dict):continue
        for rows in group.values():
            if isinstance(rows,list):
                for row in rows:
                    if isinstance(row,dict):props.update({k:v for k,v in row.items() if k in {"品牌","填充物","品类","类目","细分款式","货号","款号","裤长","裤型","腰型","裤门襟"} and isinstance(v,str)})
    return {"id":item_id,"title":item.get("title"),"category_id":str(item.get("categoryId") or "") or None,
        "brand":props.get("品牌"),"properties":props,"images":[v for v in item.get("images",[]) if isinstance(v,str)][:20]}


def numeric_category_id(value):
    return str(value) if type(value) in (str,int) and re.fullmatch(r'[1-9][0-9]{0,19}',str(value)) else None


def verification_category(url,snapshot,properties,observed_category_ids):
    from .tmall import matched_product_jsonld
    ids={value for raw in (snapshot.get('current_category_id'),*observed_category_ids) if (value:=numeric_category_id(raw))}
    if len(ids)>1:raise ProductEvidenceMissing(('conflicting category IDs',))
    for label in VERIFICATION_CATEGORY_LABELS:
        if properties.get(label,'').strip():return properties[label].strip(),'product_property'
    categories=set()
    for row in matched_product_jsonld(url,snapshot.get('jsonld',[]),strict_url=True):
        category=row.get('category')
        if isinstance(category,dict):category=category.get('name')
        if isinstance(category,str) and category.strip():categories.add(category.strip())
    if len(categories)>1:raise ProductEvidenceMissing(('conflicting structured category names',))
    if categories:return categories.pop(),'matched_product_jsonld_category'
    if ids:return ids.pop(),'matched_product_category_id'
    return None,None


def parse_snapshot(url,snapshot,responses=(),*,allow_unknown_category=False,verify_category_id=False,observed_category_ids=(),
                   variant_catalogue_sources=None,allow_explicit_title_category=False):
    from .tmall import product_link, product_page
    requested=product_link(url);final=product_link(snapshot["url"])
    if not requested or not final or requested["product_id"]!=final["product_id"]:raise NeedsInput("login","The browser left the requested product page")
    ident=requested["product_id"];rows=[r for r in responses if r.get("id")==ident]
    if rows and any(r!=rows[0] for r in rows[1:]):raise NeedsInput("needs_evidence","Conflicting product responses")
    network=rows[0] if rows else {}
    props={k:v for k,v in snapshot.get("properties",{}).items() if isinstance(k,str) and isinstance(v,str)}
    if variant_catalogue_sources is not None:props=network.get('properties',{}) | props
    lines=[s.strip() for s in snapshot.get("parameters","").splitlines() if s.strip()]
    for index,line in enumerate(lines[:-1]):
        if (line in {"品牌","填充物","品类","类目","细分款式","货号","款号","材质成分"} or
            verify_category_id and line in VERIFICATION_CATEGORY_LABELS) and line not in props:props[line]=lines[index+1]
    if not props.get("货号","").strip() and props.get("款号","").strip():
        props["货号"]=props["款号"].strip()
    brand=props.get("品牌") or network.get("brand")
    title=snapshot.get("product_title") or network.get("title")
    if network.get("brand") and props.get("品牌") and network["brand"]!=props["品牌"]:raise NeedsInput("needs_evidence","Product brand sources disagree")
    category=props.get("品类") or props.get("类目")
    category_source="product_property" if category else None
    if verify_category_id and not category:
        category,category_source=verification_category(url,snapshot,props,observed_category_ids)
    if not category and allow_explicit_title_category and title and '运动外套' in title:
        category='运动外套';category_source='explicit_product_title_type'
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
    if variant_catalogue_sources is not None and category_source not in (
        'product_property','matched_product_jsonld_category','matched_product_category_id','product_subcategory_property',
        'explicit_product_title_type'):
        category=category_source=None
    # 同店不限品类：页面未给出可核验品类时记为未分类，品牌、店铺与货号仍需页面证据。
    if not category and allow_unknown_category and (verify_category_id or not snapshot.get('jsonld')):
        category='unclassified';category_source='not_provided_by_page'
    assets=[];occurrences=[];seen=set();unresolved_details=[]
    ordered=sorted(enumerate(snapshot.get("images",[]),1),key=lambda pair:{"main":0,"gallery":1,"detail":2}.get(pair[1].get("role"),3))
    ordered += [(None,{"url":v,"role":"gallery","network_fallback":True}) for v in network.get("images",[])]
    for index,row in ordered:
        if row.get('role')=='detail':
            source,state=detail_source(row)
            if source is None:
                unresolved_details.append({'snapshot_index':index,'reason':state})
                continue
        else:
            try:source=media_url(row["url"])
            except (AgentError,ValueError,TypeError):continue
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
        if scripts and not verify_category_id:
            html="<title>"+snapshot.get("title","")+"</title>"+"".join("<script type='application/ld+json'>"+s+"</script>" for s in scripts)
            info=product_page(url,html);info.update(title=title,images=[{"url":info["image_url"],"role":"main"}],identity_source="jsonld")
            return info
        raise ProductEvidenceMissing(field for field,value in (('brand',brand),('category',category),('title',title),('images',assets)) if not value)
    variant=parse_qs(urlsplit(snapshot["url"]).query).get("skuId",[None])[0]
    if variant is not None and not re.fullmatch(r"[0-9]{1,30}",variant):variant=None
    variants={}
    category_id=network.get('category_id')
    if variant_catalogue_sources is not None:
        from .tmall_variants import catalogue, variant_sources
        ids={value for raw in (snapshot.get('current_category_id'),category_id,*observed_category_ids) if (value:=numeric_category_id(raw))}
        if len(ids)>1:raise ProductEvidenceMissing(('conflicting category IDs',))
        category_id=next(iter(ids),None)
        variants['variants']=catalogue([snapshot.get('sku_base'),*variant_catalogue_sources],variant)
        assets=variant_sources(assets,variants['variants'])
        for row in assets:
            if row['role'] in {'sku','skc'}:
                occurrences.append({'source_order':len(occurrences)+1,'source_url':row['url'],'role':row['role'],'order_evidence':'variant_binding'})
    return {"id":ident,"variant_id":variant,"brand":brand,"category":category,"title":title,"shop":snapshot.get("shop"),"shop_url":snapshot.get("shop_url"),"properties":props,
        "category_source":category_source,"category_id":category_id,"source_url":requested["canonical_url"],
        "image_url":assets[0]["url"],"images":assets,"media_occurrences":occurrences,"unresolved_detail_images":len(unresolved_details),
        "unresolved_detail_evidence":unresolved_details,"description_candidates":snapshot.get("description_candidates",[]),"identity_source":"tmall_response_and_dom" if rows else "tmall_dom"} | variants


class TmallBrowser:
    def __init__(self,options):
        self.options=options
        if options.get("media_scope","full") not in {"full","main"}:raise AgentError("Unknown product media scope")

    def read(self,url,consume=None,*,session=None,preserve_page=False,screen=None,preopened=False):
        from .tmall import product_link
        from playwright.sync_api import Error, TimeoutError
        ident=product_link(url)["product_id"]
        try:
            shared=session is not None
            with (nullcontext(session) if shared else ChromiumSession(self.options)) as session, ExitStack() as cleanup:
                verified=getattr(session,'verified_collection_page',None)
                reuse=bool(verified and verified[0] is session.page and verified[1]['source_url']==url
                    and product_link(session.page.url)==product_link(url))
                dataset=self.options.get('collection_dataset_version')==1
                if dataset and verified and verified[1]['source_url']==url and not reuse:
                    session.check_risk()
                    raise NeedsInput('platform_connection','The verified product tab is no longer on the requested product')
                responses=list(verified[3]) if reuse and len(verified)>3 else []
                variants=(list(verified[4]) if reuse and len(verified)>4 else []) if dataset else None
                risk=[]
                if not reuse or not hasattr(session,'media_cache'):
                    session.media_cache={};session.media_cache_bytes=0
                    session.media_stats={"browser_cache_hits":0,"cdn_requests":0}
                def recoveries():return getattr(session,'verification_recoveries',0)
                def pending_risk():
                    return any((kind!='captcha' and not self.options.get('workbench_live')) or epoch==recoveries() for kind,epoch in risk)
                def response(row):
                    self.capture_media(session,row)
                    path=urlsplit(row.url).path.lower()
                    if not any(name in path for name in DETAIL_RESPONSE_NAMES):return
                    if row.status in {401,403,429}:risk.append(('access',recoveries()));return
                    try:
                        body=row.body()
                        value=response_product(body,ident,variant_sources=variants)
                        if value and value not in responses:responses.append(value)
                    except NeedsInput:
                        login=any(code in body for code in (b'SESSION_EXPIRED',b'NEED_LOGIN'))
                        risk.append(('login' if login else 'captcha',recoveries()))
                    except (Error,ValueError,TypeError,AttributeError):pass
                session.page.on("response",response)
                if shared:cleanup.callback(session.page.remove_listener,'response',response)
                if reuse:
                    session.verified_collection_page=None
                    session.expected_url=url
                    session.deadline=time.monotonic()+session.timeout
                elif not preopened:
                    session.navigate(url)
                session.check_risk()
                remaining=max(1,session.deadline-time.monotonic())
                observed_recovery=recoveries()
                try:
                    if not reuse:
                        session.page.wait_for_function("() => !!document.querySelector('script[type=\"application/ld+json\"]') || (!!document.querySelector('[class^=\"mainTitle--\"]') && !!document.querySelector('#J_SiteNavLogin')?.innerText.trim() && (document.getElementById('page-content-area')?.innerText||'').includes('品牌')) || /登录|验证|captcha/i.test(document.title) || /login\\.taobao\\.com/.test(location.hostname)",timeout=remaining*1000)
                except TimeoutError:
                    session.check_risk()
                    if self.options.get('collection_auth_check') and pending_risk() and not any(kind=='login' for kind,_ in risk):
                        session.pause_account('platform_restricted','Product access failed without a confirmed manual prompt')
                    if pending_risk():session.require_login("Platform product response requires login or verification")
                    if recoveries()==observed_recovery:raise
                session.check_risk()
                def snapshot_page(*,charge=True):
                    session.check_risk()
                    if charge:session.charge("read_product")
                    snapshot=session.page.evaluate(DATASET_SNAPSHOT_JS if dataset else SNAPSHOT_JS)
                    if self.options.get('collection_auth_check'):
                        if snapshot.get('login_frame') or snapshot.get('login_prompt') or any(kind=='login' for kind,_ in risk):
                            session.require_login('Tmall explicitly requests login for the submitted product')
                        if pending_risk():
                            session.pause_account('platform_restricted','Product access failed without a confirmed manual prompt')
                        if product_link(snapshot['url'])!=product_link(url):raise ProductUnavailable('The submitted product is unavailable')
                        if not snapshot.get('authenticated'):
                            raise NeedsInput('platform_timeout','Could not confirm the current account session on the product page')
                    else:
                        if pending_risk() or snapshot.get("login_frame") or re.search(r"登录|验证码|安全验证|访问受限|captcha",snapshot.get("title",""),re.I):session.require_login("Tmall requires user login or verification")
                        final=product_link(snapshot["url"])
                        if not final or final["product_id"]!=ident:session.require_login("The browser left the requested product")
                    return snapshot
                def product(snapshot):
                    ids=([row.get('category_id') for row in responses] if dataset else [])
                    if reuse:ids.extend(verified[2])
                    info=parse_snapshot(url,snapshot,responses,verify_category_id=dataset or reuse,
                        observed_category_ids=ids,variant_catalogue_sources=variants,
                        allow_explicit_title_category=self.options.get('workbench_live',False),
                        allow_unknown_category=self.options.get('discovery_scope')=='same_store')
                    if self.options.get('workbench_live'):
                        # 货号并非各店铺/类目必填；缺失时以店铺名+店铺链接+商品名称去重核对，这里不拒绝。
                        missing=[field for field,ready in (('shop',info.get('shop')),('shop_url',info.get('shop_url')),
                            ('title',(info.get('title') or '').strip() or info.get('properties',{}).get('货号','').strip())) if not ready]
                        if missing:
                            error=NeedsInput('page_unviewable','The product lacks verified evidence: '+', '.join(missing))
                            error.fields=tuple(missing)
                            raise error
                    return info
                full_collection=bool(consume) and self.options.get("media_scope","full")=="full"
                if screen:screen(product(snapshot_page()))
                details_ready=reuse and any(product_detail(row) for row in verified[1].get('images',[]))
                if full_collection and not (dataset and details_ready):
                    headings=session.page.get_by_text("图文详情",exact=True)
                    if headings.count():
                        session.charge("scroll_detail")
                        try:
                            headings.last.scroll_into_view_if_needed(timeout=max(1,min(5,session.deadline-time.monotonic()))*1000)
                            session.page.wait_for_function("() => Array.from(document.querySelectorAll('img[class*=\"descV8-\"],.descV8-richtext img.richImg')).some(i => {const s=i.getAttribute('data-ks-lazyload')||i.getAttribute('data-src')||i.getAttribute('data-original')||i.src;return /alicdn\\.com/.test(s)&&!s.includes("+json.dumps(PLATFORM_NOTICE_IMAGE)+")&&!s.includes("+json.dumps(PLATFORM_PLACEHOLDER_IMAGE)+")&&!/spaceball\\.gif|\\/s\\.gif$/.test(s)})",timeout=max(1,min(12,session.deadline-time.monotonic()))*1000)
                        except TimeoutError:pass
                snapshot=snapshot_page(charge=not screen)
                authenticated=snapshot.get("authenticated",False)
                previous=session_status_safe(session)
                if previous=="authenticated" and not authenticated:
                    if snapshot.get("login_prompt"):session.require_login("Stored platform session is no longer authenticated")
                    raise NeedsInput("platform_timeout","Account header is not ready; saved login state was preserved")
                session.save(authenticated)
                try:
                    info=product(snapshot)
                    if reuse:
                        original=verified[1]
                        same_category=info['category']==original['category']
                        original_id=original.get('category_id') or (verified[2][0] if len(verified[2])==1 else None)
                        if dataset and original_id and info['category_id']:
                            same_category=info['category_id']==original_id
                        if not same_category or any(info[key]!=original[key] for key in ('id','brand')):
                            raise NeedsInput('needs_evidence','The verified product identity changed during collection')
                except NeedsInput as error:
                    if self.options.get('workbench_live') and not full_collection:
                        logging.getLogger(__name__).warning(
                            'Tmall product %s validation failed: %s; DOM property labels=%s, category ID=%s, '
                            'structured data=%d, detail responses=%d, image roles=%s',
                            ident,error,sorted(snapshot.get('properties',{})),
                            bool(numeric_category_id(snapshot.get('current_category_id'))),len(snapshot.get('jsonld',[])),
                            len(responses),sorted({row['role'] for row in snapshot.get('images',[])}))
                    if full_collection:
                        rows=snapshot.get('images',[])
                        detail_sources=(detail_source(row)[0] for row in rows if row.get('role')=='detail')
                        if any(row.get('role') in {'main','gallery'} and row.get('url') for row in rows) and not any(
                            source and product_detail({'role':'detail','url':source}) for source in detail_sources):
                            session.pause_account('platform_detail_missing','Full collection has gallery media but no usable product detail images; review the original product before resuming')
                    # Keep only public product fields; never page/account HTML,
                    # cookies or the complete platform API response.
                    if self.options.get('asset_directory'):
                        from pathlib import Path
                        safe={k:snapshot.get(k) for k in ('url','title','product_title','properties','parameters','images','shop','shop_url','authenticated')}
                        safe['images']=[{k:row[k] for k in ('role','url','width','height') if k in row} for row in snapshot.get('images',[])]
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
                        if not any(product_detail(row) for row in info.get('media_occurrences',info['images'])):
                            session.pause_account('platform_detail_missing','Full collection has gallery media but no usable product detail images; review the original product before resuming')
                        info["missing_modules"]=[] if any(product_detail(i) for i in info["images"]) else ["detail_images"]
                        if len(snapshot.get("images",[]))>=DOM_IMAGE_LIMIT:info["missing_modules"].append("dom_image_limit")
                        if info.get("unresolved_detail_images"):info["missing_modules"].append("lazy_detail_images")
                evidence=canonical({"product":info,"authenticated":authenticated,"responses":responses}).encode()
                if consume:
                    info["images"]=album_downloads(info["images"])
                    info["transfer_stats"]=session.media_stats
                    try:result=consume(info,evidence,lambda source:self.download(session,source))
                    except NeedsInput as error:
                        if error.reason not in PLATFORM_ACCOUNT_PAUSES:session.check_risk();session.save(authenticated)
                        raise
                    session.check_risk();session.save(authenticated)
                    return result
                if preserve_page:
                    ids=tuple(value for value in [snapshot.get('current_category_id'),*(row.get('category_id') for row in responses)] if numeric_category_id(value))
                    session.verified_collection_page=(session.page,info,ids,responses,variants)
                return info,evidence
        except NeedsInput:raise
        except ProductUnavailable:
            if self.options.get('workbench_live') and session is not None:
                location=urlsplit(session.page.url)
                logging.getLogger(__name__).warning(
                    'Tmall product %s was unavailable while the browser was on %s%s',
                    ident,location.hostname or '',location.path)
            raise
        except TimeoutError as error:raise NeedsInput("platform_timeout","Tmall page did not become ready before the browser deadline") from error
        except Error as error:
            if self.options.get('workbench_live'):
                heading=str(error).partition('\n')[0]
                logging.getLogger(__name__).warning('Tmall product %s browser operation failed: %s',
                    ident,re.sub(r'https?://\S+', '<URL>', heading)[:220])
            raise NeedsInput("platform_connection","Chromium page or connection failed") from error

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
        from playwright.sync_api import Error
        source=media_url(source);session.check_risk()
        metrics=getattr(session,'metrics',None)
        if source in session.media_cache:
            session.media_stats["browser_cache_hits"]+=1
            if metrics:metrics.cache_hit()
            return session.media_cache[source]
        # Separate request context: platform cookies are never sent to the image CDN.
        client=session.playwright.request.new_context()
        redirects=0
        reset_retries=int(bool(getattr(session,'options',{}).get('workbench_live')))
        try:
            while redirects<4:
                session.check_risk();session.before_media_request()
                session.check_risk()
                with (metrics.media_request() if metrics else nullcontext()):
                    session.media_stats["cdn_requests"]+=1
                    try:
                        response=client.get(source,timeout=10000,max_redirects=0)
                    except Error as error:
                        if 'ECONNRESET' not in str(error):raise
                        if not reset_retries:
                            raise NeedsInput('platform_connection','The CDN connection was reset') from error
                        reset_retries-=1
                        continue
                    try:
                        if response.status in {301,302,303,307,308}:
                            source=media_url(urljoin(source,response.headers.get("location","")))
                            redirects+=1
                            continue
                        if reason:=HTTP_ACCESS_REASONS.get(response.status):
                            session.pause_account(reason,'Image CDN restricted collection; automatic access stopped')
                        if response.status in {404,410}:raise ProductUnavailable("CDN image URL is unavailable")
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
