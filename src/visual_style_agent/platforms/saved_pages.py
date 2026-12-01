"""Offline image extraction and review for saved product documents."""
from hashlib import sha256
from io import BytesIO
import json
from pathlib import PurePosixPath
import re
from urllib.parse import urljoin, urlsplit, unquote, urlunsplit

from PIL import Image
from ..domain import AgentError
from ..storage import canonical, write_json
from . import registry
from .category_rules import classify_listing
from .saved_html import NO_IMAGES, saved_document


def public_url(value):
    parts=urlsplit(value or '')
    if parts.scheme not in {'https','http'} or not parts.hostname or parts.username or parts.password:
        raise AgentError('缺少保存网页的原始商品网址，请用浏览器重新保存')
    return urlunsplit((parts.scheme,parts.netloc,parts.path,parts.query,''))


def product_schema(scripts):
    def walk(value):
        if isinstance(value,list):
            for obj in value:yield from walk(obj)
        elif isinstance(value,dict):
            if value.get('@type')=='Product' or isinstance(value.get('@type'),list) and 'Product' in value['@type']:yield value
            yield from walk(value.get('@graph',[]))
    for attrs,script in scripts:
        if attrs.get('type')=='application/ld+json':
            try:
                for obj in walk(json.loads(script)):return obj
            except (ValueError,TypeError):continue
    return {}


def parse(path,name,companions,output,options,seed_url,role_for=None,decision=None):
    dom,embedded,origin=saved_document(path.read_bytes(),name)
    ld=product_schema(dom.scripts)
    url=public_url(origin or dom.origin or dom.meta.get('canonical') or dom.meta.get('og:url') or ld.get('url'))
    platform=options.get('platform',registry.LEGACY)
    link=registry.identify(url)
    if platform!='manual-page' and (not link or link['platform']!=platform):raise AgentError('此商品网址不属于任务平台')
    ident=link['product_id'] if platform!='manual-page' else sha256(url.encode()).hexdigest()[:24]
    if platform!='manual-page':url=link['canonical_url']
    title=ld.get('name') or dom.meta.get('og:title') or dom.fields.get('title') or dom.fields.get('document_title')
    if not isinstance(title,str) or not title.strip() or re.search('安全验证|账号登录|访问受限',title):raise AgentError('请保存具体商品详情页')
    props=dom.fields.get('properties',{})
    shop=dom.fields.get('shop')
    brand=ld.get('brand') or props.get('品牌') or dom.fields.get('brand') or dom.meta.get('og:site_name') or shop or options.get('manual_shop')
    if isinstance(brand,dict):brand=brand.get('name')
    missing_brand=not brand
    brand=(decision or {}).get('brand') or brand or title[:40]
    category=ld.get('category') or props.get('品类') or classify_listing(title,[brand,*props.values()])['category'] or 'unclassified'
    declared=ld.get('image') or []
    if not isinstance(declared,list):declared=[declared]
    hints=[v.get('url') or v.get('contentUrl') if isinstance(v,dict) else v for v in declared]+[dom.meta.get('og:image')]
    hints=[v for v in hints if isinstance(v,str) and v]
    rows={};listed=[]
    def observe(attrs,ancestry,position,hint=False):
        values=[attrs.get(k) for k in ('data-ks-lazyload','data-original','data-lazyload','data-src','src')]
        data=None
        for value in filter(None,values):
            resolved=urljoin(url,value)
            data=embedded.get(value) or embedded.get(resolved)
            local=str(PurePosixPath(name).parent/unquote(urlsplit(value).path))
            if not data and local in companions:data=companions[local].read_bytes()
            if data:break
        if not data:return
        key=sha256(data).hexdigest()
        if key not in rows:
            try:
                with Image.open(BytesIO(data)) as image:w,h=image.size
            except (OSError,ValueError):return
            rows[key]={'key':key,'bytes':data,'size':min(w,h),'pos':position,'specific':None,'hint':None,
                'noise':bool(re.search('avatar|qrcode|qr-code|头像|二维码',' '.join(str(v or '') for v in [*values,attrs.get('alt'),attrs.get('class')]),re.I))}
        row=rows[key]
        if not hint and role_for:row['specific']=role_for(attrs|{'_product_id':ident},ancestry) or row['specific']
        for index,v in enumerate(hints):
            if v in values or any(urlsplit(v).path.rsplit('/',1)[-1]==unquote(urlsplit(x).path).rsplit('/',1)[-1] for x in values if x):
                row['hint']=index;break
        if key not in listed:listed.append(key)
    for index,(attrs,ancestry) in enumerate(dom.all_images):observe(attrs,ancestry,index)
    for index,v in enumerate(hints):observe({'src':v},'',index,True)
    generic=not any(r['specific']=='main' for r in rows.values())
    # The platform's gallery order takes precedence over metadata hints.
    if not generic:
        for r in rows.values():r['hint']=None
    candidates=[]
    declared_main=any(r['hint'] is not None and not r['noise'] and r['size']>=200 for r in rows.values())
    found_main=False
    for key in listed:
        r=rows[key]
        if generic:
            if r['noise'] or r['size']<200:continue
            if r['hint'] is not None or not declared_main and not found_main and r['size']>=400:
                role='main'
                found_main=True
            else:
                role='detail' if r['size']>=400 else 'unused'
        else:
            role=r['specific']
            if not role:continue
        candidates.append({'key':key,'role':role})
    candidates.sort(key=lambda c:(c['role']!='main',rows[c['key']]['hint'] if rows[c['key']]['hint'] is not None else 100000+rows[c['key']]['pos']))
    if not any(c['role']=='main' for c in candidates):raise AgentError(NO_IMAGES)
    approval=next((a for a in options.get('saved_group_approvals',[]) if a['group']==[urlsplit(url).hostname,shop]),{})
    if generic and decision is None and approval.get('group')==[urlsplit(url).hostname,shop]:
        if missing_brand:brand=approval['brand']
        template=approval.get('template')
        if template and len(template)==len(candidates):
            decision={'brand':brand,'choices':[{'key':candidates[i]['key'],'role':role} for i,role in template],'inherited':True}
    if decision and decision.get('choices') is not None:
        choices=decision['choices']
        if (not isinstance(choices,list) or len(choices)!=len(candidates) or any(not isinstance(c,dict) or set(c)!={'key','role'} for c in choices) or
            {c['key'] for c in choices}!={c['key'] for c in candidates} or
            any(c['role'] not in {'main','detail','unused'} for c in choices) or not any(c['role']=='main' for c in choices)):
            raise AgentError('图片清单已更新，请重新确认')
        candidates=sorted(choices,key=lambda c:c['role']!='main')
    basis='saved_dom_generic' if generic else 'saved_dom'
    images=[{'url':'cid:'+c['key'],'role':c['role']} for c in candidates if c['role']!='unused']
    occ=[{'source_order':i,'source_url':r['url'],'role':r['role'],'order_evidence':basis} for i,r in enumerate(images,1)]
    package=registry.pinned(options)
    # The archive writer consumes supplied bytes and emits the same collection contract.
    writer=registry.bundled()[registry.LEGACY].factory()(package.stamp|{'asset_directory':str(output),'max_images':120})
    output.mkdir(parents=True,exist_ok=True)
    info={'id':ident,'source_url':url,'category':category,'title':title,'brand':brand,'shop':shop,'properties':props,'identity_source':'manual_saved_page','images':images,'media_occurrences':occ}
    receipt={'product':info,'source_kind':'manual_saved_page','file_sha256':path.name}
    if decision:receipt['image_review']=decision
    product=writer._save_product('seed' if url==seed_url else ident,info,canonical(receipt).encode(),lambda key:rows[key[4:]]['bytes'])
    manifest=output/(ident+'.source.json');proof=json.loads(manifest.read_bytes())
    if proof['collection_status']!='complete':raise AgentError('商品图片未完整保存，请重新保存网页')
    if generic:
        from ..storage import atomic_write
        for c in candidates:atomic_write(output/('preview-'+c['key']),rows[c['key']]['bytes'])
    proof.update(adapter_version='saved-page-v7',variants={'skus':[],'skcs':[]},region_notes={} if any(c['role']=='detail' for c in candidates) else {'detail':'网页没有本地详情图'})
    proof.update(source_kind='manual_saved_page',order_basis=basis,file_sha256=path.name,domain=urlsplit(url).hostname,
        image_choices=candidates if generic else [],adjusted=bool(decision and decision.get('choices')),brand_suggested=missing_brand,lower_resolution=rows[images[0]['url'][4:]]['size']<600)
    write_json(manifest,proof)
    return product

