"""Local, evidence-bound reference curation. No browser, OCR or model calls."""
from copy import deepcopy
import json
from pathlib import Path

from pydantic import Field

from .domain import AgentError,ReferenceSelection,ReferenceSelectionImage,StrictModel
from .frozen_platform import FrozenPlatform
from .learning_inputs import preview_bytes
from .storage import atomic_write,canonical,digest,file_hash,write_json

USES={'selected':'用于学习','reserve':'备用','exclude':'排除','uncertain':'待核对'}
ROLES={'hero':'主视觉','worn':'模特上身','flatlay':'商品陈列','detail':'细节展示','information':'信息排版','graphic':'图形说明','promotion':'活动版式','navigation':'导航','care':'洗护','brand_story':'品牌介绍','store':'店铺介绍','separator':'分隔条','platform_notice':'平台说明','unknown':'待判断'}
DIMENSIONS={'composition':'构图与占比','palette':'背景与配色','lighting':'光影与质感','model':'人物与姿态','typography':'文字与层级','graphics':'图形与标签','detail_layout':'细节组织'}
BOUNDARY='提炼图片设计与制作关系；原商品结构、品牌标识、人物身份、价格及性能文案都是来源内容，不自动迁移。筛选记录是待复核证据，不代替后续实际图片观察、学习包审核或效果验收。'


class Annotation(StrictModel):
    source_order: int = Field(ge=1)
    source_sha256: str = Field(pattern=r'^[a-f0-9]{64}$')
    use: str
    design_role: str
    substyle: str = Field(max_length=100)
    dimensions: list[str] = Field(max_length=7)
    reason: str = Field(max_length=1000)


def collected_catalog(manifest):
    """Validate every source before making thumbnails or accepting annotations."""
    manifest=Path(manifest).resolve();platform=FrozenPlatform({'reference_manifest':str(manifest)})
    products=[]
    for p in platform.products:
        product=platform.collect(p['id']);source_path=Path(product['asset']).resolve().with_suffix('.source.json')
        source=json.loads(source_path.read_text())
        if source.get('collection_status')!='complete' or any(source.get(k)!=product[k] for k in ('brand','category','source_url')):
            raise AgentError('Reference collection is incomplete or has different identity')
        rows=[]
        for number,row in enumerate(source['gallery'],1):
            path=Path(row['path']).resolve()
            if not path.is_relative_to(source_path.parent) or not path.is_file() or file_hash(path)!=row['sha256']:
                raise AgentError('Reference candidate changed or escaped its collection')
            rows.append({'source_order':number,'source_sha256':row['sha256'],'source_role':row['role'],'path':str(path)})
        if not rows or rows[0]['source_role']!='main' or rows[0]['source_sha256']!=product['sha256']:
            raise AgentError('Reference collection main image differs')
        products.append({'product_id':product['id'],'source_url':product['source_url'],'primary_sha256':product['sha256'],
            'collection_sha256':file_hash(source_path),'title':source.get('title',''),'images':rows})
    return {'version':1,'manifest_sha256':file_hash(manifest),'products':products}


def draft_review(catalog):
    return {'version':1,'manifest_sha256':catalog['manifest_sha256'],'products':[
        {k:p[k] for k in ('product_id','collection_sha256')} | {'images':[
            {k:r[k] for k in ('source_order','source_sha256')} | {'use':'uncertain','design_role':'unknown','substyle':'','dimensions':[],'reason':''}
            for r in p['images']]} for p in catalog['products']]}


def selection_patch(catalog,review):
    """Only reviewed, distinct sources enter the model's frozen learning inputs."""
    if not isinstance(review,dict) or set(review)!={'version','manifest_sha256','products'} or review['version']!=1 or review['manifest_sha256']!=catalog['manifest_sha256']:
        raise AgentError('Reference review manifest differs')
    if not isinstance(review['products'],list) or [p.get('product_id') for p in review['products']]!=[p['product_id'] for p in catalog['products']]:
        raise AgentError('Reference review must cover each collected product in order')
    selections={};problems=[];seen=set();summaries=[]
    for product,reviewed in zip(catalog['products'],review['products']):
        if set(reviewed)!={'product_id','collection_sha256','images'} or reviewed['collection_sha256']!=product['collection_sha256']:
            raise AgentError('Reference review collection differs')
        try:rows=[Annotation.model_validate(r).model_dump() for r in reviewed['images']]
        except (ValueError,TypeError) as error:raise AgentError('Invalid reference annotation fields') from error
        if [(r['source_order'],r['source_sha256']) for r in rows]!=[(r['source_order'],r['source_sha256']) for r in product['images']]:
            raise AgentError('Reference annotations must match every collected source exactly once')
        chosen=[]
        for row,source in zip(rows,product['images']):
            if (row['use'] not in USES or row['design_role'] not in ROLES or len(row['dimensions'])!=len(set(row['dimensions'])) or
                not set(row['dimensions'])<=set(DIMENSIONS)):
                raise AgentError('Unknown reference annotation category')
            if row['use']!='uncertain' and (not row['reason'].strip() or row['design_role']=='unknown'):
                raise AgentError('A reviewed source requires a visible reason and image role')
            if row['use']!='selected':continue
            if source['source_role'] not in {'main','gallery','detail'}:raise AgentError('Platform notices cannot be learning references')
            try:selected=ReferenceSelectionImage.model_validate({k:v for k,v in row.items() if k!='use'}).model_dump()
            except ValueError as error:raise AgentError('Selected source needs a transferable design role, substyle, dimensions and reason') from error
            if not row['substyle'].strip() or not row['reason'].strip():raise AgentError('Selected design evidence cannot be blank')
            if row['source_sha256'] in seen:raise AgentError('Selected references repeat image bytes across products')
            seen.add(row['source_sha256']);chosen.append(selected)
        reviewed_count=sum(r['use']!='uncertain' for r in rows)
        summary={'product_id':product['product_id'],'collected':len(rows),'reviewed':reviewed_count,'selected':len(chosen),
            'uses':{use:sum(r['use']==use for r in rows) for use in USES},
            'dimensions':sorted({d for r in chosen for d in r['dimensions']}),'substyles':sorted({r['substyle'] for r in chosen})}
        summaries.append(summary)
        if not 4<=len(chosen)<=8 or not chosen or chosen[0]['source_sha256']!=product['primary_sha256']:
            problems.append({'product_id':product['product_id'],'reason':'每商品选择4～8张，包含原主图；按设计用途覆盖，不按相册位置凑数'})
            continue
        selections[product['product_id']]=ReferenceSelection.model_validate({k:product[k] for k in ('product_id','source_url','primary_sha256','collection_sha256')} | {
            'review_sha256':digest(review),'reviewed_images':reviewed_count,'collected_images':len(rows),'images':chosen}).model_dump()
    patch={'learning_images':True,'presentation_learning_version':2,'learning_selection':'reviewed','learning_selection_version':4,
        'learning_selections':{},'learning_selection_reviews':selections} if not problems else None
    return patch,{'ready':not problems,'problems':problems,'products':summaries,
        'selected_images':sum(p['selected'] for p in summaries),'collected_images':sum(p['collected'] for p in summaries),
        'reviewed_images':sum(p['reviewed'] for p in summaries),'effectiveness_validated':False,'boundary':BOUNDARY}


def export_review(manifest,output,review_path=None):
    catalog=collected_catalog(manifest)
    review=json.loads(Path(review_path).read_text()) if review_path else draft_review(catalog)
    patch,summary=selection_patch(catalog,review)
    output=Path(output).resolve()
    if output.exists() and any(output.iterdir()):raise AgentError('Reference review output exists; create a new revision directory')
    output.mkdir(parents=True,exist_ok=True)
    previews=output/'previews';previews.mkdir(exist_ok=True)
    display=deepcopy(catalog)
    for product in display['products']:
        for row in product['images']:
            path=Path(row.pop('path'));data=path.read_bytes()
            # Verify again at the actual read boundary, before presenting pixels.
            import hashlib
            if hashlib.sha256(data).hexdigest()!=row['source_sha256']:raise AgentError('Reference pixels changed before review')
            from PIL import Image
            with Image.open(path) as image:size=image.size
            name=f"previews/{row['source_sha256']}.jpg"
            atomic_write(output/name,preview_bytes(data,[0,0,*size]));row['preview']=name
    write_json(output/'review.json',review);write_json(output/'summary.json',summary)
    if patch:write_json(output/'selection.config.json',patch)
    template=Path(__file__).with_name('workbench')/'reference-review.html'
    payload=canonical({'catalog':display,'review':review,'summary':summary,'uses':USES,'roles':ROLES,'dimensions':DIMENSIONS}).replace('<','\\u003c')
    atomic_write(output/'index.html',template.read_text().replace('__REFERENCE_DATA__',payload).encode())
    return summary | {'page':str(output/'index.html'),'review':str(output/'review.json'),
        'config_patch':str(output/'selection.config.json') if patch else None,'platform_requests':0,'model_requests':0}
