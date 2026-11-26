"""Deterministic local image selection. Nothing in this module accesses the network."""
from io import BytesIO
import json
from pathlib import Path

from PIL import Image

from .domain import AgentError, NeedsInput, ReferenceSelection
from .storage import atomic_write, digest, file_hash


def resource_fields(row):
    return ('source','preview','full_preview') if 'full_preview' in row else ('source','preview')


def preview_bytes(source: bytes, crop: list[int]) -> bytes:
    with Image.open(BytesIO(source)) as image:
        if len(crop)!=4 or not (0<=crop[0]<crop[2]<=image.width and 0<=crop[1]<crop[3]<=image.height):
            raise AgentError('Visual evidence crop is outside its source')
        image=image.convert('RGB').crop(tuple(crop));image.thumbnail((1024,1024))
        output=BytesIO();image.save(output,format='JPEG',quality=85)
        return output.getvalue()


def mostly_white_page(row,root):
    """A cheap candidate filter, not semantic proof that an image is relevant."""
    path=Path(row['path']).resolve()
    if not path.is_relative_to(root) or not path.is_file() or file_hash(path)!=row['sha256']:
        raise AgentError('Candidate collection image changed or escaped its dataset')
    with Image.open(path) as image:
        image=image.convert('RGB')
        height=min(image.height,int(image.width*1.5));top=(image.height-height)//2
        image=image.crop((0,top,image.width,top+height));image.thumbnail((64,64))
        pixels=list(image.get_flattened_data())
    return sum(min(p)>235 and max(p)-min(p)<12 for p in pixels)/len(pixels)>.85


def validate_inputs(receipt: dict, read):
    """The same validation is used for local cache hits and independent archive loading."""
    reviewed=receipt.get('version')==2
    gallery_primary=receipt.get('version')==3
    carousel=receipt.get('version')==4
    if reviewed:
        try:review=ReferenceSelection.model_validate(receipt.get('selection_review')).model_dump()
        except ValueError as error:raise AgentError('Invalid reviewed selection evidence') from error
        images=receipt.get('images',[])
        if (receipt.get('selection_policy')!='reviewed' or receipt.get('selection_version')!=4 or receipt.get('view_version')!=2 or
            any(receipt.get(k)!=review[k] for k in ('product_id','source_url','primary_sha256','collection_sha256')) or
            [(r.get('source_order'),r.get('source_sha256')) for r in images]!=[(r['source_order'],r['source_sha256']) for r in review['images']]):
            raise AgentError('Reviewed selection differs from frozen source evidence')
    elif receipt.get('version') not in {1,3,4} or len(receipt.get('images',[]))!=4:
        raise AgentError('Visual evidence requires four selected images per product')
    elif receipt.get('selection_policy')=='reviewed' or receipt.get('selection_review') is not None:
        raise AgentError('Reviewed selection requires version 2 evidence')
    if gallery_primary and (receipt.get('selection_version')!=5 or receipt.get('primary_basis')!='first_gallery_without_dom_main'
        or receipt['images'][0].get('source_order')!=1):raise AgentError('Invalid primary-gallery fallback provenance')
    if carousel and (receipt.get('primary_basis')!='ordered_vip_carousel' or receipt.get('selection_version')!=6
            or receipt['images'][0].get('source_order')!=1 or receipt['images'][1].get('source_order',0)<=1):
        raise AgentError('Invalid ordered carousel provenance')
    ids=set();hashes=set()
    for number,row in enumerate(receipt['images'],1):
        if row['product_id']!=receipt['product_id'] or row['asset_id']!=f"{receipt['product_id']}:{number}" or row['asset_id'] in ids or row['source_sha256'] in hashes or row['role'] not in {'main','gallery','detail'}:
            raise AgentError('Visual evidence identity or uniqueness mismatch')
        ids.add(row['asset_id']);hashes.add(row['source_sha256'])
        source=read(row['source']);preview=read(row['preview'])
        import hashlib
        if hashlib.sha256(source).hexdigest()!=row['source_sha256'] or hashlib.sha256(preview).hexdigest()!=row['preview_sha256']:
            raise AgentError('Visual evidence bytes changed')
        if preview_bytes(source,row['crop'])!=preview:
            raise AgentError('Visual evidence crop does not reproduce its preview')
        if receipt.get('view_version')==2:
            with Image.open(BytesIO(source)) as image:size=list(image.size)
            if row.get('source_size')!=size:raise AgentError('Full-frame dimensions differ from frozen source')
            full=read(row['full_preview'])
            if hashlib.sha256(full).hexdigest()!=row['full_preview_sha256'] or preview_bytes(source,[0,0,*size])!=full:
                raise AgentError('Full-frame preview cannot be reproduced from source')
    if receipt.get('view_version') not in {None,2}:raise AgentError('Unsupported frozen image views')
    expected_roles=['gallery','gallery','detail','detail'] if gallery_primary else ['main','gallery','detail','detail']
    if carousel:expected_roles=['main','main','detail','detail']
    if (reviewed and (receipt['images'][0]['role']!='main' or any(r['role']=='main' for r in receipt['images'][1:]))) or (not reviewed and [r['role'] for r in receipt['images']]!=expected_roles):
        raise AgentError('Visual evidence role coverage mismatch')
    if receipt['images'][0]['source_sha256']!=receipt['primary_sha256']:raise AgentError('Visual evidence main image differs from the product')
    coverage=receipt.get('coverage')
    if reviewed and (not coverage or coverage.get('collected_images')!=review['collected_images']):raise AgentError('Reviewed coverage differs from collection')
    if coverage and (coverage.get('selected_images')!=len(receipt['images']) or
        type(coverage.get('eligible_images')) is not int or coverage['eligible_images']<len(receipt['images']) or
        type(coverage.get('collected_images')) is not int or coverage['collected_images']<coverage['eligible_images'] or
        coverage.get('unselected_images')!=coverage['eligible_images']-len(receipt['images'])):
        raise AgentError('Visual coverage inventory is inconsistent')


def prepare_inputs(store,job,product):
    receipt_path=Path(product['asset']).resolve().with_suffix('.source.json')
    existing=store.get(job,'visual_inputs',product['id'])
    job_row=store.db.execute('SELECT config FROM jobs WHERE id=?',(job,)).fetchone()
    config=json.loads(job_row['config']) if job_row else {}
    strategy=config.get('learning_selection','ordered')
    requested=config.get('learning_selections',{}).get(product['id'],[])
    review=config.get('learning_selection_reviews',{}).get(product['id']) if strategy=='reviewed' else None
    if strategy=='reviewed':
        try:review=ReferenceSelection.model_validate(review).model_dump()
        except ValueError as error:raise NeedsInput('reference_selection','Review the collected style references for this product before learning') from error
        if requested:raise AgentError('Reviewed evidence cannot be mixed with explicit overrides')
        requested=[r['source_sha256'] for r in review['images']]
    if not receipt_path.is_file() and not (existing and store.get(job,'load_receipts','reused')):
        raise AgentError('Multi-image learning requires a complete collection receipt')
    original_sha=file_hash(receipt_path) if receipt_path.is_file() else existing['collection_sha256']
    root=store.root/'jobs'/job/'learning-inputs'/product['id']
    def read(name):
        path=(root/name).resolve()
        if not path.is_relative_to(root.resolve()):raise AgentError('Visual evidence escaped its input directory')
        return path.read_bytes()
    if existing:
        if strategy=='reviewed' and existing.get('selection_review')!=review:raise AgentError('Frozen reference review changed; create a new version instead')
        if 'selection_policy' in existing and (existing['selection_policy']!=strategy or existing.get('requested_hashes',[])!=requested):
            raise AgentError('Frozen learning selection changed; create a new version instead')
        if existing['collection_sha256']!=original_sha or existing['primary_sha256']!=product['sha256'] or existing['source_url']!=product['source_url']:
            raise AgentError('Frozen visual input selection changed')
        validate_inputs(existing,read)
        other={row['source_sha256'] for r in store.records(job,'visual_inputs') if r['product_id']!=product['id'] for row in r['images']}
        if other & {row['source_sha256'] for row in existing['images']}:raise AgentError('Visual inputs repeat images across products')
        return existing,root
    source=json.loads(receipt_path.read_text())
    if source.get('collection_status')!='complete' or source.get('brand')!=product['brand'] or source.get('category')!=product['category'] or source.get('source_url')!=product['source_url']:
        raise AgentError('Visual collection receipt is incomplete or outside product scope')
    if review:
        if any(review[k]!=value for k,value in [('product_id',product['id']),('source_url',product['source_url']),('primary_sha256',product['sha256']),('collection_sha256',original_sha),('collected_images',len(source['gallery']))]):
            raise AgentError('Reference review does not match the collected product')
        matches=[]
        for row in review['images']:
            candidate=source['gallery'][row['source_order']-1]
            if candidate['sha256']!=row['source_sha256'] or candidate['role'] not in {'main','gallery','detail'}:raise AgentError('Reviewed source order/hash/role differs from collection')
            matches.append(candidate)
        if any(r['sha256'] in {i['source_sha256'] for receipt in store.records(job,'visual_inputs') if receipt['product_id']!=product['id'] for i in receipt['images']} for r in matches):
            raise NeedsInput('reference_selection','Reviewed references repeat another product; choose independent evidence')
    elif requested:
        rows={row['sha256']:row for row in source['gallery']}
        if len(requested)!=4 or len(set(requested))!=4 or any(sha not in rows for sha in requested) or sorted(rows[sha]['role'] for sha in requested)!=['detail','detail','gallery','main']:
            raise AgentError('Explicit selection requires four distinct collected sources: main, gallery and two details')
    selected=[]
    gallery_primary=(not review and not requested and config.get('platform_options',{}).get('discovery_scope')=='same_store'
        and not any(r['role']=='main' for r in source['gallery']))
    if gallery_primary and (not source['gallery'] or source['gallery'][0]['role']!='gallery' or source['gallery'][0]['sha256']!=product['sha256']):
        raise NeedsInput('needs_evidence','First gallery does not match the frozen primary product image')
    seen={row['source_sha256'] for receipt in store.records(job,'visual_inputs') if receipt['product_id']!=product['id'] for row in receipt['images']}
    carousel=(not requested and not review and source.get('platform')=='vip'
        and config.get('platform_options',{}).get('platform_package_sha256')==source.get('platform_package_sha256')
        and bool(source.get('platform_package_sha256')) and not any(r['role']=='gallery' for r in source['gallery']))
    groups=[(None,len(matches),matches)] if review else [(role,count,None) for role,count in [('primary' if gallery_primary else 'main',1),('gallery',1),('detail',2)]]
    for role,count,reviewed_matches in groups:
        start=len(selected)
        matches=reviewed_matches if review else [r for r in source['gallery'] if r['sha256'] not in seen and
            ((r['sha256']==product['sha256'] and r['role']=='gallery') if role=='primary' else r['role']==role)]
        if carousel and role in ('main','gallery'):
            matches=[r for r in source['gallery'] if r['role']=='main' and r['sha256'] not in seen
                     and (r['sha256']==product['sha256'])==(role=='main')]
        if requested and not review:matches=[r for r in matches if r['sha256'] in requested]
        elif strategy=='spread' and len(matches)>count:
            if role=='detail':
                visual=[r for r in matches if not mostly_white_page(r,receipt_path.parent)]
                if len({r['sha256'] for r in visual})>=count:matches=visual
            # Detail headers/footers often contain series navigation and store
            # publicity. Spread inside the body instead of selecting both ends.
            indices=[len(matches)//2] if count==1 and role!='main' else [len(matches)//3,2*len(matches)//3] if count==2 else [0]
            matches=[matches[index] for index in indices]+[r for index,r in enumerate(matches) if index not in indices]
        for row in matches:
            if not review and len(selected)-start>=count:break
            actual_role=row['role']
            path=Path(row['path']).resolve()
            if not path.is_relative_to(receipt_path.parent) or not path.is_file() or file_hash(path)!=row['sha256']:
                raise AgentError('Selected collection image changed or escaped its dataset')
            if actual_role=='main' and row['sha256']!=product['sha256'] and not (carousel and role=='gallery'):raise AgentError('Selected main image differs from product')
            if row['sha256'] in seen:continue
            seen.add(row['sha256']);data=path.read_bytes()
            with Image.open(BytesIO(data)) as image:
                height=min(image.height,int(image.width*1.5)) if actual_role=='detail' else image.height
                top=(image.height-height)//2 if actual_role=='detail' else 0
                crop=[0,top,image.width,top+height]
            preview=preview_bytes(data,crop)
            number=len(selected)+1;source_name=f'{number}-source.png';preview_name=f'{number}-preview.jpg'
            atomic_write(root/source_name,data);atomic_write(root/preview_name,preview)
            import hashlib
            selected.append({'asset_id':f"{product['id']}:{number}",'product_id':product['id'],'role':actual_role,
                'source_order':next(r['source_order'] for r in review['images'] if r['source_sha256']==row['sha256']) if review else source['gallery'].index(row)+1,
                'source_url':row['source_url'],'source_sha256':row['sha256'],'source':source_name,'preview':preview_name,
                'preview_sha256':hashlib.sha256(preview).hexdigest(),'crop':crop})
            if config.get('presentation_learning_version')==2:
                with Image.open(BytesIO(data)) as image:size=list(image.size)
                full=preview_bytes(data,[0,0,*size]);name=f'{number}-full.jpg'
                atomic_write(root/name,full)
                selected[-1].update(source_size=size,full_preview=name,full_preview_sha256=hashlib.sha256(full).hexdigest())
    receipt={'version':1,'product_id':product['id'],'source_url':product['source_url'],'primary_sha256':product['sha256'],
             'collection_sha256':original_sha,'images':selected,
             'selection_policy':strategy,'selection_version':3,'requested_hashes':requested,
             'coverage':{'collected_images':len(source['gallery']),
                         'eligible_images':len({row['sha256'] for row in source['gallery'] if row['role'] in {'main','gallery','detail'}}),
                         'selected_images':len(selected),
                         'unselected_images':len({row['sha256'] for row in source['gallery'] if row['role'] in {'main','gallery','detail'}})-len(selected)},
             'source_text':{'title':source.get('title',''),'properties':source.get('properties',{}),
                            'provenance':'Collected page metadata; seller claims are not independently verified'}}
    if config.get('presentation_learning_version')==2:receipt['view_version']=2
    if review:receipt.update(version=2,selection_version=4,selection_review=review)
    if carousel:receipt.update(version=4,selection_version=6,primary_basis='ordered_vip_carousel')
    if gallery_primary:receipt.update(version=3,selection_version=5,primary_basis='first_gallery_without_dom_main')
    if len(selected)!=(len(review['images']) if review else 4):raise NeedsInput('needs_evidence','Not enough distinct reviewed/main/gallery/detail images for visual learning')
    validate_inputs(receipt,read)
    store.put(job,'visual_inputs',product['id'],receipt)
    store.event(job,'visual-inputs','visual_inputs_selected',{'product_id':product['id'],'selection_hash':digest(receipt),'resources':len(selected)})
    return receipt,root
