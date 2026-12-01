"""Read user-saved Tmall pages as data. Never render uploaded markup."""
from hashlib import sha256
import json
from pathlib import PurePosixPath
import re
from urllib.parse import unquote, urljoin, urlsplit

from ...domain import AgentError, ProductUnavailable
from ..saved_html import saved_document, NO_IMAGES
from .adapter import product_link
from .browser import media_url
from ...storage import canonical, write_json


def cdn(value):
    try:return media_url(value) if value else None
    except (AgentError,ValueError):return None


def parse_page(path,relative,companions,output,options,seed_url):
    from ..registry import pinned
    dom,embedded,origin=saved_document(path.read_bytes(),relative)
    ice={};ld={}
    for attrs,script in dom.scripts:
        if attrs.get('type')=='application/ld+json':
            try:value=json.loads(script)
            except ValueError:continue
            rows=value.get('@graph',[value]) if isinstance(value,dict) else value
            for entry in rows if isinstance(rows,list) else []:
                if isinstance(entry,dict) and entry.get('@type')=='Product':ld=entry
        m=re.search(r'(?:window\.)?__ICE_APP_CONTEXT__\s*=\s*',script)
        if m or attrs.get('id')=='__ICE_APP_CONTEXT__':
            value=(script[m.end():] if m else script).lstrip()
            try:
                decoder=json.JSONDecoder()
                if value.startswith('JSON.parse('):
                    literal,_=decoder.raw_decode(value[len('JSON.parse('):].lstrip())
                    parsed=json.loads(literal) if isinstance(literal,str) else None
                else:parsed,_=decoder.raw_decode(value)
                if isinstance(parsed,dict):ice=parsed
            except ValueError:continue
    res=ice.get('loaderData',{}).get('home',{}).get('data',{}).get('res',{})
    item=res.get('item') or {};seller=res.get('seller') or {}
    address=origin or dom.origin or dom.meta.get('canonical') or dom.meta.get('og:url') or ld.get('url')
    if address:
        link=product_link(address)
        if not link:raise AgentError('这不是商品详情页，请打开具体商品后再保存')
        ident=link['product_id']
        if item.get('itemId') and str(item['itemId'])!=ident:raise AgentError('商品编号与页面不一致')
    else:
        ident=str(item.get('itemId') or ld.get('productID') or dom.meta.get('productID') or '')
        if not re.fullmatch(r'[1-9]\d{0,19}',ident):raise AgentError('这不是商品详情页，请打开具体商品后再保存')
    url='https://detail.tmall.com/item.htm?id='+ident
    if ld:
        from .adapter import matched_product_jsonld
        if ld.get('url') or ld.get('productID'):
            ld=next(matched_product_jsonld(url,[json.dumps(ld)],strict_url=True),{})
    if re.search('安全验证|访问受限|账号登录|滑动验证',dom.fields.get('document_title','')):
        raise AgentError('这不是商品详情页，请打开具体商品后再保存')
    from .browser import response_product
    network=response_product(json.dumps({'data':res}).encode(),ident) or {}
    props=network.get('properties',{}) | dom.fields.get('properties',{})
    brand=item.get('brand') or props.get('品牌') or ld.get('brand') or dom.meta.get('product:brand')
    if isinstance(brand,dict):brand=brand.get('name')
    title=item.get('title') or ld.get('name') or dom.fields.get('title') or dom.meta.get('og:title')
    if not isinstance(brand,str) or not brand.strip() or not isinstance(title,str) or not title.strip():raise AgentError('没有读出商品信息，请重新打开页面并保存')
    category=item.get('categoryName') or props.get('品类') or props.get('类目') or ld.get('category') or 'unclassified'
    shop=seller.get('shopName') or dom.fields.get('shop') or dom.meta.get('shopName')
    shop_id=str(seller.get('shopId') or '')
    seller_id=str(seller.get('sellerId') or seller.get('userId') or '')
    local={};images=[];occurrences=[];lower=set()
    main_urls=[cdn(v) for v in item.get('images',[]) if isinstance(v,str)]
    mhtml=relative.lower().endswith(('.mhtml','.mht'))
    for role,attrs in dom.images:
        values=[attrs.get(k,'') for k in ('data-ks-lazyload','data-src','data-original','src')]
        source=next((u for v in values if (u:=cdn(v))),None)
        for value in values:
            entry=str(PurePosixPath(relative).parent/PurePosixPath(unquote(urlsplit(value).path)))
            blob=embedded.get(value)
            if blob is None and entry in companions:blob=companions[entry].read_bytes()
            if blob is None:continue
            if not source:
                basename=PurePosixPath(entry).name
                source=next((u for u in main_urls if u and PurePosixPath(urlsplit(u).path).name==basename),None)
            if not source:source='cid:'+sha256(blob).hexdigest()
            local[source]=blob
            break
        if source not in local:continue
        occurrences.append({'source_order':len(occurrences)+1,'source_url':source,'role':role,'order_evidence':'saved_dom'})
        if not any(r['url']==source for r in images):images.append({'url':source,'role':role})
    if not images or images[0]['role'] not in {'main','gallery'}:raise AgentError(NO_IMAGES)
    shop_url=seller.get('shopUrl') or dom.fields.get('shop_url')
    if shop_url:
        shop_url=urljoin(url,shop_url)
        parts=urlsplit(shop_url)
        if parts.scheme!='https' or not any((parts.hostname or '').endswith('.'+d) for d in ('tmall.com','taobao.com')):shop_url=None
    from .variants import catalogue
    variants=catalogue([res.get('skuBase')],None)
    info={'category_id':str(item.get('categoryId') or '') or None,'variants':variants,'image_url':images[0]['url'],'id':ident,'source_url':url,'brand':brand,'title':title,'category':str(category),'shop':shop,'shop_url':shop_url,
          'properties':props,'images':images,'media_occurrences':occurrences,'identity_source':'manual_saved_page'}
    output.mkdir(parents=True,exist_ok=True)
    package=pinned(options)
    adapter=package.factory()(package.stamp | {'asset_directory':str(output),'max_images':120,'collection_dataset_version':1})
    capture=canonical({'product':info,'source_kind':'manual_saved_page','file_sha256':path.name}).encode()
    try:product=adapter._save_product('seed' if url==seed_url else ident,info,capture,local.__getitem__)
    except ProductUnavailable as exc:
        raise AgentError('图片下载失败，请重新保存为单个文件') from exc
    manifest=output/(ident+'.source.json')
    proof=json.loads(manifest.read_bytes())
    if proof['collection_status']!='complete':raise AgentError('图片下载失败或超过采集上限，请重新保存为单个文件')
    proof.update(source_kind='manual_saved_page',file_sha256=path.name,order_basis='saved_dom',shop_id=shop_id,seller_id=seller_id,
                 lower_resolution=min(proof["gallery"][0]["width"],proof["gallery"][0]["height"])<600)
    write_json(manifest,proof)
    return product
