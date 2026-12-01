"""Task-local saved pages, chunk receipts and the offline collection hand-off."""
import base64
import hashlib
import json
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import shutil
import stat
import time
import uuid
import zipfile

from .collection_handoff import MINIMUM_REFERENCES
from .domain import AgentError
from .platforms import registry
from .storage import atomic_write, canonical, digest, file_hash, single_task_lock, write_json
from .workbench_collection import CONTROL, options_for, record, row_for

CHUNK=4*1024**2
MAX_FILE=60*1024**2
MAX_TOTAL=1024**3
PAGES={'.html','.htm','.mhtml','.mht'}
IMAGES={'.png','.jpg','.jpeg','.gif','.webp','.avif','.bmp','.ico'}
UPLOAD='saved_page_upload'
PRODUCT='saved_page_product'


def safe_name(value):
    if not isinstance(value,str) or len(value)>512:raise AgentError('文件相对路径无效')
    name=value.replace('\\','/')
    if (PureWindowsPath(name).drive or name.startswith('/') or
        any(p in {'','.','..'} or ':' in p or '\x00' in p for p in name.split('/'))):
        raise AgentError('文件相对路径无效')
    return name


def folder(store,item):
    return store.root/'jobs'/item/'manual-pages'


def create_manual(service,key,label=None,submitted_url=None):
    from .domain import BatchItem, BatchSubmission
    from .pipeline_workers import configuration_file
    from .intake import Intake
    store=service.store
    batch='collection-'+digest(key)[:24];item=batch+'-item-1'
    options=registry.manual_package().stamp|{'target_products':5,'workbench_live':True,'manual_shop':label or '', 'unsupported_link':bool(submitted_url)}
    if configuration_file(store.root).is_file():options['visual_pipeline']=1
    if label is not None and (not isinstance(label,str) or len(label)>120):raise AgentError('店铺名称过长或无效')
    config={'execution':'custom','collection_only':True,'collect_full_reference_set':True,
            'platform_adapter':'manual-page','image_adapter':'disabled','reference_count':4,
            'platform_options':options,'limits':{'image_calls':0}}
    data=BatchItem(kind='url',value='manual-page:'+item).model_dump()
    submission=BatchSubmission(items=[data],config=config).model_dump()
    store.db.execute('INSERT INTO batches VALUES(?,?,?,?)',(batch,digest(submission),canonical(submission),time.time()))
    Intake(store).budget('batch',batch,submission['budget'])
    store.db.execute("INSERT INTO batch_items(id,batch_id,position,source,data,status,reason,evidence) VALUES(?,?,?,?,?,'needs_identity','manual_pages','[]')",
        (item,batch,0,canonical(data),canonical(data)))
    store.db.execute("INSERT INTO link_checks(item_id,status,created_at) VALUES(?,'needs_input',?)",(item,time.time()))
    return 202,service.batch(batch)|{'platform':'manual-page','queue_position':0}


def eligible(store,row):
    if not row or row['status']=='removed':return False
    reason=row['run_reason'] if row['run_id'] else row['reason']
    if reason=='platform_timeout':
        count=sum(e.get('reason')==reason for e in store.records(row['id'],'collection_operations'))
        if row['run_id']:
            count+=store.db.execute("SELECT COUNT(DISTINCT attempt) FROM node_runs WHERE job=? AND node_key='collect_set' AND reason=?",(row['run_id'],reason)).fetchone()[0]
        return count>=2
    return reason in {'manual_pages','platform_restricted','platform_detail_missing','captcha'}


def busy(store,item):
    return any(r['status'] in {'uploading','queued','parsing'} for r in store.records(item,UPLOAD))


def quota(store,item):
    return sum(r['size'] for r in store.records(item,UPLOAD) if r['status']!='cancelled')


def upload(service,item,parts,body):
    store=service.store
    row=row_for(store,item)
    if not eligible(store,row) or row['check_status'] in {'pending','running'}:raise AgentError('当前任务无法导入网页')
    if parts==['shop']:
        name=body.get('shop_name')
        if options_for(row).get('platform')!='manual-page' or not isinstance(name,str) or len(name)>120:
            raise AgentError('店铺名称无效')
        record(store,item,CONTROL,'shop_label',{'name':name.strip()})
        return 200,{'shop_name':name.strip()}
    if parts==['finish']:
        return 200,finish(service,row,body.get('list_hash'))
    if parts in (['seed'],['review']):
        if busy(store,item):raise AgentError('请等待当前文件解析完成')
        pid=body.get('product_id')
        saved=store.get(item,PRODUCT,pid)
        if not saved:raise AgentError('找不到手动商品')
        if parts==['seed']:
            if options_for(row).get('platform')!='manual-page':raise AgentError('任务已指定种子')
            record(store,item,CONTROL,'saved_seed',{'id':pid})
        else:
            current=proof_row(saved['product'],'手动保存')
            if not current['image_choices']:raise AgentError('商品无需分组')
            if body.get('list_hash')!=state(store,row)['list_hash']:raise AgentError('清单已更新，请刷新')
            decision={'brand':str(body.get('brand') or current['brand']).strip()[:200],'choices':body.get('choices')}
            source=store.get(item,UPLOAD,saved['upload_id'])
            product=read_page(store,row,source,decision)
            proof=Path(product['asset']).with_suffix('.source.json')
            write_json(proof,json.loads(proof.read_bytes())|{'reviewed':True})
            record(store,item,PRODUCT,pid,saved|{'product':product})
            group=[current['domain'],current['shop']]
            ordered=[c['key'] for c in current['image_choices']]
            template=[(ordered.index(c['key']),c['role']) for c in decision['choices']] if decision['choices'] else None
            record(store,item,'saved_group_approval',digest(group),{'group':group,'brand':product['brand'],'template':template})
            # Apply the same confirmed rules to sibling pages already parsed in this upload.
            for other in store.records(item,PRODUCT):
                r=proof_row(other['product'],'手动保存')
                if r['id']==pid or not r['image_choices'] or r['reviewed'] or [r['domain'],r['shop']]!=group:continue
                d={'brand':product['brand'] if r['brand_suggested'] else r['brand'],'inherited':True}
                if template and len(template)==len(r['image_choices']):
                    d['choices']=[{'key':r['image_choices'][i]['key'],'role':role} for i,role in template]
                other_upload=store.get(item,UPLOAD,other['upload_id'])
                updated=read_page(store,row,other_upload,d)
                record(store,item,PRODUCT,r['id'],other|{'product':updated})
        maybe_finish(service,row)
        return 200,{'status':'accepted'}
    if parts==['confirm']:
        ident=str(body.get('product_id'))
        view=state(store,row)
        if not any(p['id']==ident and p['status']=='店铺待确认' for p in view['products']):raise AgentError('当前商品无需确认')
        record(store,item,'saved_shop_confirmation',ident,{'binding':shop_binding(store,item,ident,view['products'][0]['id'])})
        maybe_finish(service,row)
        return 200,{'status':'accepted'}
    root=folder(store,item)
    if not parts:
        name=safe_name(body.get('relative_path') or body.get('filename'))
        if PurePosixPath(name).name!=body.get('filename') or Path(name).suffix.lower() not in PAGES|IMAGES|{'.zip'}:raise AgentError('不支持这种文件')
        size=body.get('size');sha=body.get('sha256')
        if type(size)!=int or not 0<size<=MAX_FILE:raise AgentError('单个文件上限 60 MB')
        if not isinstance(sha,str) or not re.fullmatch('[0-9a-f]{64}',sha):raise AgentError('文件哈希无效')
        for prior in store.records(item,UPLOAD):
            if prior['sha256']==sha and prior['status'] not in {'cancelled','error','removed'} and (
                    prior['name']==name or Path(name).suffix.lower() in PAGES):
                return 200,{'upload_id':prior['id'],'duplicate':prior['status']!='uploading','status':prior['status']}
        if quota(store,item)+size>MAX_TOTAL:raise AgentError('任务累计文件上限 1 GB')
        ident=uuid.uuid4().hex
        record(store,item,UPLOAD,ident,{'id':ident,'name':name,'sha256':sha,'size':size,'upload_order':time.time_ns(),'status':'uploading'})
        return 201,{'upload_id':ident}
    if len(parts)!=2:raise AgentError('上传操作无效')
    ident,action=parts
    entry=store.get(item,UPLOAD,ident)
    if not entry:raise AgentError('找不到上传记录')
    if action=='cancel' and entry['status']=='uploading':
        shutil.rmtree(root/'chunks'/ident,ignore_errors=True)
        record(store,item,UPLOAD,ident,entry|{'status':'cancelled'})
        maybe_finish(service,row)
        return 200,{'status':'cancelled'}
    if action=='complete' and entry['status'] in {'queued','parsing','done'}:return 202,{'status':entry['status']}
    if entry['status']!='uploading':raise AgentError('上传已经结束')
    chunks=root/'chunks'/ident
    n=(entry['size']+CHUNK-1)//CHUNK
    if action=='chunks':
        index=body.get('index')
        if type(index)!=int or not 0<=index<n:raise AgentError('分片序号无效')
        blob=base64.b64decode(body['data'],validate=True)
        if len(blob)!=min(CHUNK,entry['size']-index*CHUNK):raise AgentError('分片大小不符')
        atomic_write(chunks/str(index),blob)
        return 200,{'index':index}
    if action!='complete':raise AgentError('上传操作无效')
    target=root/'blobs'/entry['sha256']
    target.parent.mkdir(parents=True,exist_ok=True)
    merged=chunks/'merged'
    if not chunks.is_dir():raise AgentError('上传分片不完整')
    try:
        with merged.open('wb') as out:
            for index in range(n):
                part=chunks/str(index)
                if not part.is_file():raise AgentError('上传分片不完整')
                with part.open('rb') as src:shutil.copyfileobj(src,out)
        if file_hash(merged)!=entry['sha256']:raise AgentError('上传文件哈希不一致')
        merged.replace(target)
    finally:merged.unlink(missing_ok=True)
    shutil.rmtree(chunks)
    status='done' if Path(entry['name']).suffix.lower() in IMAGES else 'queued'
    record(store,item,UPLOAD,ident,entry|{'status':status})
    if status=='done':
        retry_pages(store,item,entry['name'])
        maybe_finish(service,row)
    return 202,{'status':status}


def retry_pages(store,item,image):
    for r in store.records(item,UPLOAD):
        name=PurePosixPath(r['name'])
        if name.suffix.lower() in {'.html','.htm'} and r['status'] in {'done','error'} and image.startswith(str(name.with_suffix(''))+'_files/'):
            record(store,item,UPLOAD,r['id'],r|{'status':'queued'})


def expand_zip(store,item,entry,path):
    root=path.parent
    total=quota(store,item)
    with zipfile.ZipFile(path) as archive:
        entries=[]
        names=set()
        for z in archive.infolist():
            original=z.filename
            if not z.flag_bits & 0x800 and not original.isascii():
                raw=original.encode('cp437')
                try:original=raw.decode('utf-8')
                except UnicodeDecodeError:original=raw.decode('gbk')
            name=safe_name(original.rstrip('/'))
            if stat.S_ISLNK(z.external_attr>>16):raise AgentError('压缩包不能包含链接')
            if z.is_dir():continue
            ext=Path(name).suffix.lower()
            if ext not in PAGES|IMAGES:continue  # Chrome also saves unused CSS and JS.
            total+=z.file_size
            if total>MAX_TOTAL or z.file_size>MAX_FILE:raise AgentError('解压后的文件超过大小限制')
            if name in names:raise AgentError('压缩包有重复路径')
            names.add(name);entries.append((z,name,ext))
        if not any(ext in PAGES for _,_,ext in entries):raise AgentError('压缩包中没有网页')
        for member_index,(z,name,ext) in enumerate(entries):
            data=archive.read(z);sha=hashlib.sha256(data).hexdigest()
            blob=root/sha
            if not blob.exists():atomic_write(blob,data)
            ident=digest([entry['id'],name])
            record(store,item,UPLOAD,ident,{'id':ident,'name':name,'sha256':sha,'size':len(data),'archive':entry['id'],'upload_order':entry.get('upload_order',0),'member_index':member_index,
                'status':'queued' if ext in PAGES else 'done'})


def proof_row(product,kind):
    path=Path(product['asset']).with_suffix('.source.json')
    proof=json.loads(path.read_bytes())
    roles=[r['role'] for r in proof.get('media_occurrences',[]) or proof['gallery']]
    return {'domain':proof.get('domain'),'image_choices':proof.get('image_choices',[]),'brand_suggested':proof.get('brand_suggested'),
        'reviewed':proof.get('reviewed'),'adjusted':proof.get('adjusted'), 'id':proof['product_id'],'url':product['source_url'],'title':proof.get('title'),'source':kind,
        'shop':proof.get('shop'),'shop_url':proof.get('shop_url'),'shop_id':proof.get('shop_id'),'seller_id':proof.get('seller_id'),
        'brand':product['brand'],'main':sum(r in {'main','gallery'} for r in roles),'detail':roles.count('detail'),
        'main_size':[proof['gallery'][0]['width'],proof['gallery'][0]['height']],'lower_resolution':proof.get('lower_resolution',False),'status':'有效' if 'detail' in roles else '缺详情图',
        'product':product}


def shop_binding(store,item,ident,seed):
    return digest([store.get(item,PRODUCT,key,{}).get('product',{}).get('asset') for key in (seed,ident)])


def inventory(store,row):
    from .collection_recovery import attempt_options
    item=row['id'];options=options_for(row);manual=options.get('platform')=='manual-page'
    seed=None if manual else registry.identify(json.loads(row['data'])['value'])
    rows={};candidates={};shop={}
    if run:=row['run_id']:
        assets=Path(attempt_options(store,run,store.root/'jobs'/run/'assets')['asset_directory'])
        progress=assets/'collection-progress.json'
        if progress.is_file() and not manual and options.get('platform',registry.LEGACY)!=registry.LEGACY:
            data=json.loads(progress.read_bytes())
            shop.update(data.get('seed',{}))
            for url in data.get('seed',{}).get('candidates',[]):
                if link:=registry.identify(url):candidates[link['product_id']]={'url':url}
            for entry in data.get('products',[]):
                product=entry['product']
                receipt=Path(product['asset']).with_suffix('.source.json')
                if file_hash(receipt)!=entry['source_sha256']:raise AgentError('商品断点凭据已变化')
                picked=proof_row(product,'自动采集');rows[picked['id']]=picked
        for path in (assets/'.discovery').glob('*.json'):
            data=json.loads(path.read_bytes());catalog=data.get('catalog') or data.get('result') or data
            candidates.update({p['id']:p for p in catalog.get('candidates',[])})
            shop.update(data.get('seed_store',{}))
            rejected={entry['id'] for entry in data.get('rejected',[])}
            for entry in data.get('verified',[]):
                if entry['id'] in rejected:continue
                if p:=entry.get('product'):rows[entry['id']]=proof_row(p,'自动采集')
        seed_file=assets/'.reference-set-seed.json'
        if seed_file.exists() and (p:=json.loads(seed_file.read_bytes()).get('product')):
            rows[seed['product_id']]=proof_row(p,'自动采集')
    for entry in sorted(store.records(item,PRODUCT),key=lambda r:r.get('upload_order',[0,0])):
        p=entry['product']
        candidate=proof_row(p,'手动保存')
        key=candidate['id']
        if key not in rows or (candidate['detail']>0,candidate['detail']+candidate['main'])>(rows[key]['detail']>0,rows[key]['detail']+rows[key]['main']):
            rows[key]=candidate
    if manual:
        sid=store.get(item,CONTROL,'saved_seed',{}).get('id')
        if sid not in rows:sid=next(iter(rows),'pending')
    else:sid=seed['product_id']
    rows.setdefault(sid,{'id':sid,'url':None if manual else seed['canonical_url'],'status':'未上传'})
    first=rows[sid]
    for p in rows.values():
        group=[p.get('domain'),p.get('shop')]
        approval=store.get(item,'saved_group_approval',digest(group),{})
        if p.get('image_choices') and not p.get('reviewed') and (not approval or approval.get('group')!=group or p.get('brand_suggested') and approval.get('brand')!=p.get('brand')):
            p['status']='图片分组待确认'
        if p is first or p.get('source')!='手动保存':continue
        if manual and p.get('domain')!=first.get('domain'):
            p['status']='非同店，不计入';continue
        same=None
        for key in ('shop_id','seller_id'):
            if first.get(key) and p.get(key):
                same=first[key]==p[key];break
        if manual and first.get('shop') and p.get('shop'):same=first['shop']==p['shop']
        if same is None and first.get('brand') and first.get('shop') and p.get('shop'):
            same=(first['brand'],first['shop'])==(p['brand'],p['shop'])
        if same is False:p['status']='非同店，不计入'
        if same is None and p['status']!='图片分组待确认' and store.get(item,'saved_shop_confirmation',p['id'],{}).get('binding')!=shop_binding(store,item,p['id'],sid):p['status']='店铺待确认'
    for ident,p in candidates.items():
        link=registry.identify(p.get('source_url') or p.get('url') or '')
        if link:rows.setdefault(ident,{'id':ident,'url':link['canonical_url'],'title':p.get('title'),'status':'未上传'})
    ordered=[first]+[r for k,r in rows.items() if k!=sid]
    return ordered,shop


def state(store,row):
    rows,shop=inventory(store,row)
    valid=[p for p in rows if p['status'] in {'有效','缺详情图'}]
    minimum=MINIMUM_REFERENCES+1
    config=json.loads(row['run_config'] or 'null') or json.loads(row['request'])['config']
    target=max(minimum,config['platform_options'].get('target_products') or config.get('reference_count',5)+1)
    uploading=busy(store,row['id'])
    seed_ok=rows[0] in valid
    panel={'upload_only':options_for(row).get('platform')=='manual-page','unsupported_link':options_for(row).get('unsupported_link'),'platform_label':registry.pinned(options_for(row)).config.display_name,'minimum':minimum,'target':target,'valid':len(valid),'missing':max(0,target-len(valid)),'seed_ready':seed_ok,
        'handoff_error':store.get(row['id'],CONTROL,'manual_handoff',{}).get('error'),
        'busy':uploading,'can_finish':seed_ok and len(valid)>=minimum and not uploading,
        'shop_label':store.get(row['id'],CONTROL,'shop_label',{}).get('name',options_for(row).get('manual_shop','')),
        'shop':rows[0].get('shop') or shop.get('shop'),'shop_url':rows[0].get('shop_url') or shop.get('shop_url'),
        'products':[{k:v for k,v in r.items() if k!='product'} | ({'cover':f"/v1/workbench/items/{row['id']}/page-images/{r['id']}"} if 'product' in r else {}) for r in rows],
        'files':[{k:r.get(k) for k in ('id','name','status','message')} for r in store.records(row['id'],UPLOAD) if r['status']=='uploading' or Path(r['name']).suffix.lower() not in IMAGES]}
    panel['list_hash']=digest([(r['id'],r['status'],r.get('product',{}).get('sha256'),r.get('main'),r.get('detail'),
        r.get('product',{}).get('asset')) for r in rows])
    return panel


def remove(store,item,ident):
    row=row_for(store,item)
    if not eligible(store,row) or row['check_status'] in {'pending','running'} or busy(store,item):raise AgentError('请等待当前操作结束')
    entry=store.get(item,PRODUCT,ident)
    if not entry:raise AgentError('只能移除手动保存的商品')
    store.db.execute('DELETE FROM records WHERE job=? AND kind IN (?,?) AND key=?',(item,PRODUCT,'saved_shop_confirmation',ident))
    for r in store.records(item,UPLOAD):
        if r.get('product_id')==ident:record(store,item,UPLOAD,r['id'],r|{'status':'removed'})
    return 200,{'status':'removed'}


def read_page(store,row,entry,decision=None):
    from .platforms.saved_pages import parse
    options=options_for(row)|{'saved_group_approvals':store.records(row['id'],'saved_group_approval')};platform=options.get('platform',registry.LEGACY)
    options['manual_shop']=store.get(row['id'],CONTROL,'shop_label',{}).get('name',options.get('manual_shop'))
    root=folder(store,row['id'])
    siblings={r['name']:root/'blobs'/r['sha256'] for r in store.records(row['id'],UPLOAD)
        if r['status']=='done' and r.get('archive')==entry.get('archive') and Path(r['name']).suffix.lower() in IMAGES}
    output=root/'parsed'/entry['id']
    if decision:output=output/digest(decision)
    seed=registry.identify(json.loads(row['data'])['value']) if platform!='manual-page' else None
    args=(root/'blobs'/entry['sha256'],entry['name'],siblings,output,options,seed['canonical_url'] if seed else None)
    if platform=='manual-page':return registry.manual_package().module('saved_product').parse_page(*args,decision=decision)
    if decision:return parse(*args,decision=decision)
    try:return registry.bundled()[platform].module('saved_product').parse_page(*args)
    except AgentError as exc:
        if platform!=registry.LEGACY or not any(msg in str(exc) for msg in ('主图','商品信息')):raise
        return parse(*args)


def process_one(service):
    store=service.store
    for found in store.db.execute("SELECT job,key FROM records WHERE kind=? AND json_extract(data,'$.status') IN ('queued','parsing') ORDER BY rowid",(UPLOAD,)).fetchall():
        item,ident=found
        root=folder(store,item)
        try:
            with single_task_lock(root,reentrant=False):
                row=row_for(store,item);entry=store.get(item,UPLOAD,ident)
                if not entry or not eligible(store,row) or entry['status'] not in {'queued','parsing'}:continue
                with store.transaction():record(store,item,UPLOAD,ident,entry|{'status':'parsing'})
                path=root/'blobs'/entry['sha256']
                try:
                    if path.suffix or file_hash(path)!=entry['sha256']:raise AgentError('保存文件已变化')
                    if Path(entry['name']).suffix.lower()=='.zip':
                        with store.transaction():expand_zip(store,item,entry,path)
                        product=None
                    else:
                        product=read_page(store,row,entry)
                    with store.transaction():
                        row=row_for(store,item)
                        if not eligible(store,row):
                            record(store,item,UPLOAD,ident,entry|{'status':'cancelled'})
                            return {'action':'page_import_cancelled','item':item}
                        if product:
                            current=proof_row(product,'手动保存');pid=current['id']
                            prev=store.get(item,PRODUCT,pid)
                            quality=lambda p:(p['detail']>0,p['main']+p['detail'])
                            if not prev or quality(current)>quality(proof_row(prev['product'],'手动保存')):
                                record(store,item,PRODUCT,pid,{'product':product,'upload_id':ident,'upload_order':[entry.get('upload_order',0),entry.get('member_index',0)]})
                            entry.update(product_id=pid,message='该商品已存在，已保留较完整的一份' if prev else
                                f"已识别：{current['title']}，主图 {current['main']} 张，详情图 {current['detail']} 张" if current['detail'] else '详情图没有加载，请滚到页面底部后重新保存这一个')
                        record(store,item,UPLOAD,ident,entry|{'status':'done'})
                        maybe_finish(service,row)
                except (AgentError,ValueError,KeyError,TypeError,OSError,AttributeError,RuntimeError,zipfile.BadZipFile) as exc:
                    message=str(exc) if isinstance(exc,AgentError) else '没有读出商品信息，请重新打开页面并保存'
                    with store.transaction():
                        record(store,item,UPLOAD,ident,entry|{'status':'error','message':message[:250]})
                        row=row_for(store,item)
                        if eligible(store,row):maybe_finish(service,row)
                return {'action':'page_import','item':item}
        except AgentError as exc:
            if 'Another task is running' not in str(exc):raise
    return None


def maybe_finish(service,row):
    view=state(service.store,row)
    if view['can_finish'] and view['valid']>=view['target']:
        # Preserve parsing results if freezing fails. A crash before the outer commit
        # leaves the file in the durable parsing queue for the next server start.
        try:
            with service.store.transaction():finish(service,row,view['list_hash'])
        except (AgentError,ValueError,KeyError,OSError) as exc:
            record(service.store,row['id'],CONTROL,'manual_handoff',{'error':'采集交接未完成，请核对商品凭据后重试。','detail':str(exc)[:250]})


def copy_product(product,root):
    original=Path(product['asset']);source=original.with_suffix('.source.json')
    proof=json.loads(source.read_bytes());dest=root/proof['product_id']
    dest.mkdir(parents=True,exist_ok=True)
    capture=original.with_suffix('.capture.json')
    if file_hash(capture)!=proof['page_sha256']:raise AgentError('商品页面凭据已变化')
    shutil.copyfile(capture,dest/capture.name)
    for image in proof['gallery']:
        for field,sha in [('path','sha256'),('original_path','original_sha256')]:
            old=Path(image[field])
            if old.resolve().parent!=source.resolve().parent or file_hash(old)!=image[sha]:raise AgentError('商品图片凭据已变化')
            shutil.copyfile(old,dest/old.name);image[field]=str(dest/old.name)
    write_json(dest/source.name,proof)
    return product|{'asset':str(dest/original.name)}


def finish(service,row,list_hash):
    from .collection_design import freeze_collection
    from .collection_recovery import release_hold, store_reference_set
    from .intake import Intake
    from .pipeline_collection import collect_handoff
    from .pipeline_workers import configuration_file, configured, finish as finish_pipeline
    store=service.store;item=row['id'];view=state(store,row)
    if view['list_hash']!=list_hash:raise AgentError('清单已更新，请刷新后重试')
    if not view['can_finish'] or row['check_status'] in {'pending','running'}:raise AgentError('请先补齐种子和最低商品数，并等待上传完成')
    entries,_=inventory(store,row);selected=[p['product'] for p in entries if p['status'] in {'有效','缺详情图'}]
    platform=options_for(row).get('platform',registry.LEGACY)
    entries_by_url={p['url']:p['id'] for p in entries}
    selected=[p|{'id':'seed' if i==0 else entries_by_url[p['source_url']]} for i,p in enumerate(selected)]
    if not row['run_id']:
        first=selected[0];data=json.loads(row['data']);submission=json.loads(row['request'])
        data.update(value=first['source_url'],product_id=platform+':'+entries[0]['id'],category=first['category'],brand={'namespace':platform,'name':first['brand']})
        Intake(store).group(item,row['batch_id'],data,json.loads(row['evidence'] or '[]'),submission)
        row=row_for(store,item)
    run=service.scheduler.run(row['run_id']);rid=run['id'];root=store.root/'jobs'/rid
    snap=run.get('snapshot') or service.scheduler.snapshot(run)
    if not store.db.execute('SELECT 1 FROM jobs WHERE id=?',(rid,)).fetchone():
        store.db.execute('INSERT INTO jobs VALUES(?,?,?,?,?)',(rid,canonical(run['config']),canonical({'queue_run':rid,'seed':selected[0]['source_url'],'target':None,'learning_scope':snap['scope'],'batch_inputs':snap['items']}),'waiting_input','platform_restricted'))
    directory=root/'manual-collection'/list_hash
    products=[copy_product(p,directory) for p in selected]
    for p in products:freeze_collection(p)
    stamp=registry.pinned(options_for(row)).stamp
    manifest=directory/'reference-set.json'
    archives=[Path(p['asset']).with_suffix('.source.json') for p in products]
    write_json(manifest,stamp|{'status':'collected','media_scope':'full','products':products,'target_products':view['target'],
        'canonical_ids':[platform+':'+p.stem.split('.')[0] for p in archives],'insufficient_products':len(products)<view['target'],
        'product_archives':[{'manifest':str(p),'sha256':file_hash(p),'product_id':platform+':'+p.stem.split('.')[0]} for p in archives],
        'model_calls':0,'image_generation_calls':0})
    receipt=store_reference_set(store,rid,products,manifest)
    collection=collect_handoff(receipt,root/'pipeline',require_complete=True)
    store.db.execute("UPDATE runs SET snapshot=?,status='completed',reason=NULL WHERE id=?",(canonical(snap),rid))
    store.db.execute("UPDATE jobs SET status='completed',reason=NULL WHERE id=?",(rid,))
    seed=entries[0]
    verdict={'status':'valid','reason':'saved_product_evidence','final_url':seed['url'],
        'shop_name':seed.get('shop'),'shop_url':seed.get('shop_url'),
        'identity':{'product_id':seed['id'],'category':selected[0]['category'],'brand':{'namespace':platform,'name':selected[0]['brand']}}}
    store.db.execute("UPDATE link_checks SET status='valid',result=? WHERE item_id=?",(canonical(verdict),item))
    release_hold(store,rid)
    run=service.scheduler.run(rid)
    if run.get('stage_owner')=='collection' and configuration_file(store.root).is_file():
        finish_pipeline(store,run,{'status':'completed','pipeline_state':'collected','collection':collection,
            'next_config':configured(store.root,learning=True)},'completed',None)
    from .workbench_collection import operation
    operation(store,item,'internal','completed')
    record(store,item,CONTROL,'manual_complete',{'run':rid,'count':len(products)})
    return {'status':'completed','run_id':rid,'count':len(products)}
