"""Export a validated automatic learning archive as a self-contained Codex skill."""
import hashlib
import io
import json
import re
import zipfile
from collections import defaultdict
from pathlib import Path

import yaml

from .domain import AgentError
from .skill_standard import packaged_files,validate_skill
from .skills import load_skill
from .storage import atomic_write,canonical,digest,file_hash,single_task_lock


def observed_store_metadata(store,job,product):
    saved=store.get(job,'products',product['id'],{})
    if not saved.get('asset'):return {}
    asset=Path(saved['asset']).resolve()
    if not asset.is_relative_to(store.root/'jobs'/job/'assets'):return {}
    manifest=asset.with_suffix('.source.json');capture=asset.with_suffix('.capture.json')
    if not manifest.is_file() or not capture.is_file():return {}
    if not all(path.resolve().is_relative_to(asset.parent) for path in (manifest,capture)):return {}
    receipt=json.loads(manifest.read_bytes())
    if receipt.get('asset_sha256')!=product['sha256'] or receipt.get('source_url')!=product['source_url'] or receipt.get('page_sha256')!=file_hash(capture):
        raise AgentError('Store metadata source differs from the frozen product evidence')
    data=json.loads(capture.read_bytes()).get('product',{})
    if data.get('source_url')!=product['source_url'] or data.get('id')!=receipt.get('product_id'):
        raise AgentError('Store metadata belongs to a different product')
    return data


def naming_evidence(sources,numbers):
    result=[]
    for ident,data in sources.items():
        if not data:continue
        properties=data.get('properties',{});article=properties.get('货号') or properties.get('款号') or ''
        title=data.get('title') or ''
        components={key:value for key,value in [('品牌',data.get('brand')),('品类',data.get('category')),('货号',article)] if value and value in title}
        result.append({'product':numbers[ident],'observed_title_order':sorted(components,key=lambda key:title.index(components[key])),
            'article_format':re.sub(r'[A-Z]','A',re.sub(r'[0-9]','0',article)) if re.fullmatch(r'[A-Z0-9_.-]{1,40}',article) else None,
            'color_property_present':bool(properties.get('颜色分类') or properties.get('颜色')),
            'size_property_present':bool(properties.get('尺码')),'sku_combinations':'unknown'})
    return result


def store_skill_name(display,shop_url=None,override=None):
    def slug(value):
        return re.sub(r'[^a-z0-9]+','-',value.lower()).strip('-')[:50].rstrip('-')
    if override:return override
    value=slug(display)
    if not display.isascii():
        try:
            from pypinyin import lazy_pinyin
        except ImportError:pass
        else:value=slug(''.join(lazy_pinyin(display)))
    return (value or 'store-'+digest(shop_url or [display])[:8])+'-meigong'


def store_entry(fields,body):
    return ('---\n'+yaml.safe_dump(fields,sort_keys=False,allow_unicode=True)+'---\n'+body).encode()


def write_store_package(store,job,review_id,files):
    approval=store.get(job,'skill_reviews',review_id,{})
    snapshot=approval.get('snapshot',{})
    if (approval.get('status')!='decided' or (approval.get('decision') or {}).get('action')!='approve'
            or 'approve' not in snapshot.get('actions',[]) or approval.get('hash')!=digest(snapshot)):
        raise AgentError('发布缺少有效审核决定')
    hashes={k:hashlib.sha256(v).hexdigest() for k,v in files.items()}
    if hashes!=snapshot['files'] | {'FIDELITY.md':snapshot['fidelity_sha256']}:
        raise AgentError('发布文件与审核快照不一致')
    from .pipeline_collection import read_receipt
    handoff=read_receipt(snapshot['distilled'])
    public,held=public_members(files,handoff.get('holdout',[]))
    from .visual_public import check_public_text
    check_public_text(public)
    return _write_archive(store.root/'jobs'/job/'pipeline'/'published',Path(snapshot['root']).name,public,held=held)


def public_members(files, holdout=()):
    held=set(holdout)
    if 'references/research/holdout.json' in files:
        held.update(r['sha256'] for r in json.loads(files['references/research/holdout.json']))
    public={k:v for k,v in files.items() if not k.startswith('references/research/')}
    verify_public_files(public,held)
    return public,held


def verify_public_files(files, held):
    forbidden=[b'research/',*(sha.lower().encode() for sha in held)]
    for path,blob in files.items():
        content=(path.encode()+b'\n'+blob).lower().replace(b'\\',b'/')
        if any(mark in content for mark in forbidden):
            raise AgentError('发布包包含研究资料路径或封存图哈希 '+path)


def _write_archive(directory,name,files,*,held=None):
    fields,_ = validate_skill(files,name)
    workbench_evals = fields.get('metadata',{}).get('renderer_version') in (2,3) and 'references/blueprint.json' in files
    root=directory/name;target=directory/(name+'.zip')
    stream=io.BytesIO()
    with zipfile.ZipFile(stream,'w',zipfile.ZIP_DEFLATED) as archive:
        for relative,data in packaged_files(files,workbench_evals=workbench_evals):
            item=zipfile.ZipInfo(name+'/'+relative,(2026,1,1,0,0,0))
            item.compress_type=zipfile.ZIP_DEFLATED;item.external_attr=0o100644<<16
            archive.writestr(item,data)
    if held is not None:
        with zipfile.ZipFile(io.BytesIO(stream.getvalue())) as archive:
            verify_public_files({n:archive.read(n) for n in archive.namelist()},held)
        if root.exists() and any(p.relative_to(root).as_posix() not in files for p in root.rglob('*') if p.is_file()):
            raise AgentError('已有发布目录含额外文件')
    for path,data in [(target,stream.getvalue())]+[(root/relative,data) for relative,data in files.items()]:
        if not path.resolve().is_relative_to(directory.resolve()):
            raise AgentError('Store Skill export escaped its directory')
        if path.exists() and path.read_bytes()!=data:
            raise AgentError('Store Skill package differs from its frozen revision')
        if not path.exists():atomic_write(path,data)
    return {'directory':str(root),'archive':str(target),'entry':str(root/'SKILL.md'),'sha256':file_hash(target)}


def checked_store_export(result):
    from .skill_directory import local_directory
    local_directory(result)
    return result


STORE_SKILL_RENDERER_VERSION = 2


def store_export_key(sha, renderer_version):
    return sha if renderer_version == 1 else f'{sha}/r{renderer_version}'


def selected_export_key(store, job, sha):
    version = store.job(job)['request'].get('store_skill_renderer_version', 1)
    return store_export_key(sha, version)


def export_store_skill(store,job,artifact,*,renderer_version=None):
    version = renderer_version or store.job(job)['request'].get('store_skill_renderer_version', 1)
    if version not in (1, STORE_SKILL_RENDERER_VERSION):
        raise AgentError('Unsupported store Skill renderer')
    with single_task_lock(store.root/'store-skill-registry'):
        prior=store.get(job,'store_skill_exports',store_export_key(artifact['sha256'],version))
        if prior:return checked_store_export(prior)
        return create_store_skill(store,job,artifact,renderer_version=version)


def create_store_skill(store,job,artifact,*,renderer_version=STORE_SKILL_RENDERER_VERSION):
    loaded=load_skill(artifact)
    evidence=loaded['learning_evidence'];index={row['id']:row for row in loaded['reference_index']}
    order=[evidence['seed']['product_id']]+[row['product_id'] for row in evidence['rounds']]
    numbers={ident:position for position,ident in enumerate(order,1)}
    def portable(value):
        value=re.sub(r'(?:https?://|file://|/(?:Users|home|private|tmp|var)/)\S+','[来源已省略]',value)
        value=value.replace(job,'[任务编号已省略]')
        for ident in numbers:
            if ident.isdecimal():value=re.sub(r'(?<!\w)'+re.escape(ident)+r'(?!\w)',f'商品 {numbers[ident]}',value)
        return value
    rules=[];excluded=[]
    for rule in loaded['style']['rules']:
        supported=rule['evidence'];counts=defaultdict(int)
        for ident in supported:counts[index[ident]['category']]+=1
        if len(supported)<2:
            excluded.append(rule['id']);continue
        general=rule['layer']=='brand_visual' and len(counts)>=2 and rule.get('scope')!='product_specific'
        categories=sorted(category for category,count in counts.items() if count>=2)
        rules.append({'id':rule['id'],'layer':'general' if general else 'category','categories':sorted(counts) if general else categories,
            'dimension':rule['dimension'],'instruction':portable(rule['instruction']),'exceptions':[portable(value) for value in rule['exceptions']],
            'confidence':'supported' if general or categories else 'limited',
            'certainty':'确定' if general or categories else '不确定','evidence':[numbers[ident] for ident in supported]})
    allowed={rule['id'] for rule in rules}
    recipes=[{'id':recipe['id'],'rule_ids':[ident for ident in recipe['rule_ids'] if ident in allowed]} for recipe in loaded['recipes'] if allowed.intersection(recipe['rule_ids'])]
    sequence=[{'product':numbers[row['product_id']],'roles':[slot['role'] for slot in row['design']['sequence'] if slot['role']!='platform_notice']}
        for row in (loaded.get('collections') or {}).get('products',[])]
    source=store.job(job);options=source['config'];seed=index[order[0]]
    sources={ident:observed_store_metadata(store,job,index[ident]) for ident in order}
    capture=sources[order[0]];naming=naming_evidence(sources,numbers)
    display=capture.get('shop') or seed['brand']
    shop_key=digest(capture.get('shop_url') or [display,seed['brand']])
    name=store_skill_name(display,capture.get('shop_url'),options.get('store_skill_name'))
    key=store_export_key(artifact['sha256'],renderer_version)
    reservation=store.get(job,'store_skill_versions',key)
    existing=[json.loads(row[0]) for row in store.db.execute(
        "SELECT data FROM records WHERE kind IN ('store_skill_exports','store_skill_versions') AND json_extract(data,'$.name')=?",(name,))]
    if any(row.get('shop_key',shop_key)!=shop_key for row in existing):
        raise AgentError('Store Skill name is already used by another shop; set store_skill_name explicitly')
    version=reservation['version'] if reservation else max((int(row.get('version',1)) for row in existing),default=0)+1
    categories=sorted({row['category'] for row in index.values()})
    fields={'name':name,'description':'Apply a learned apparel store design style to a new product album, or plan image slots and naming from confirmed product facts.',
        'metadata':{'display_name':display+'美工skill','version':str(version),'source_shop':display,'categories':categories,
            'uncertain_dimensions':loaded['style']['missing_dimensions'],'accepted':False}}
    feedback=[portable(row['feedback']) for row in evidence.get('revisions',[]) if row.get('feedback')]
    extra = {}
    if renderer_version == STORE_SKILL_RENDERER_VERSION:
        from .store_skill_render import render_store_skill
        from .store_skill_quality import evidence_sources, lint_store_skill, quality_gate
        originals = {r['id']: r for r in loaded['style']['rules']}
        for rule in rules:
            original = originals[rule['id']]
            rule.update({k:original[k] for k in ('topic','params','scope','condition','slot_role') if k in original})
            if rule['layer']=='category' and len(rule['categories'])>1:
                rule['layer']='shared'
        files,sequence = render_store_skill(loaded,numbers,rules,recipes,excluded,naming,feedback,fields)
        designs = {p['product_id']:p['design'] for p in (loaded.get('collections') or {}).get('products', [])}
        content_sources = evidence_sources(index.values(),sources,evidence.get('visual_inputs',{}),designs)
        issues = lint_store_skill(files,rules,content_sources)
        extra = {'renderer_version':renderer_version,'lint':quality_gate(store,job,key,issues)}
        store.put(job,'store_skill_versions',key,{'name':name,'shop_key':shop_key,'version':version})
    else:
        body=f'''

# {display}美工skill

先读取 [通用视觉语言](references/design-language.md)、[规则索引](references/rules.json) 和 [图序](references/image-sequence.md)。按目标品类选用有证据的规则。没有对应品类时只使用通用规则，保留 [不确定项](references/uncertainty.md)。[人工质检反馈](references/qa-feedback.md) 优先用于解决具体适配问题。

制作前核对用户提供的商品图、视角、颜色、尺码与允许使用的文案。缺少某个角度或尺码表原始数据时，跳过相应图位并说明。无图时只规划，不调用生图工具。保留商品结构、颜色和实际材质，不沿用来源店铺标识、商品属性或宣传承诺。

有图片时运行 `python3 scripts/detect_angles.py 图片...`（需 Pillow），输出像素尺寸和重复项。相片比例只能提示可能是合图。确认三等列及顺序后可用 `--split-directory 路径 --panel-order front back side` 拆分。将图位的 `id` 与 `required_views` 写成 JSON 数组，再运行 `python3 scripts/check_missing_angles.py 图位.json --confirmed front`，得到应跳过的图位及原因。

按 [命名边界](references/naming.md) 和 [命名样例](references/naming-examples.json) 提议命名。运行 `python3 scripts/name_outputs.py 图序 图位 确定程度 --reason 原因` 得到标注版和干净版文件名。先核对每张图的商品保真、版式、风格和图序，再提交人工验收。
'''
        files={
            'references/rules.json':canonical({'rules':rules,'recipes':recipes,'single_product_rules_excluded':len(excluded),'is_mock':loaded['is_mock']}).encode(),
            'scripts/name_outputs.py':Path(__file__).with_name('skill_output_names.py').read_bytes(),
            'scripts/detect_angles.py':Path(__file__).with_name('skill_detect_angles.py').read_bytes(),
            'scripts/check_missing_angles.py':Path(__file__).with_name('skill_check_missing_angles.py').read_bytes(),
            'references/naming-examples.json':canonical({'examples':naming,'certainty':'不确定'}).encode(),
            'references/naming.md':('''# SKU、SKC 与标题

读取 [已观察的标题组件顺序与货号形态](naming-examples.json)。片段只代表样本，店铺标题公式、SKU/SKC 排列以及统一货号格式待确认。颜色和尺码采用用户提供的原始名称。货号只采用用户明确提供的数据，缺失时留空。展示图里可见的颜色不等于在售 SKC，尺码下拉选项也不证明各颜色与各尺码的组合都在售。
''').encode()}
        def rule_text(selected):
            return '\n'.join(f"- [{rule['dimension']}] {rule['instruction']}（{rule['certainty']}，商品 {rule['evidence']}）"
                for rule in selected) or '暂无足够样本支持的规则。'
        files['references/design-language.md']=('# 通用视觉语言\n\n'+rule_text(rule for rule in rules if rule['layer']=='general')).encode()
        for number,category in enumerate(categories,1):
            path=f'references/category-{number:02d}.md'
            files[path]=(f'# {portable(category)}\n\n'+rule_text(rule for rule in rules if rule['layer']=='category' and category in rule['categories'])).encode()
            body+=f'\n- 品类 {number}。见 [{portable(category)}]({path})。'
        album_text='\n'.join(f"- 商品 {row['product']}："+' → '.join(row['roles']) for row in sequence)
        files['references/image-sequence.md']=('# 图序\n\n'+(album_text or '暂无有据可查的图序。')+'\n\n按下列线框核对取景；未确认的视角须跳过。\n').encode()
        frame_links=[]
        for position,frame in enumerate((loaded.get('presentation') or {}).get('templates',[]),1):
            path=f'assets/wireframes/{position:02d}.svg'
            boxes=[(box,'商品') for box in frame['garments']]+[(row['box'],'人物') for row in frame['models']]+[(row['box'],'标签') for row in frame['labels']]
            elements=''.join(f'<rect x="{box["x"]*100:.2f}" y="{box["y"]*100:.2f}" width="{box["width"]*100:.2f}" height="{box["height"]*100:.2f}" fill="none" stroke="#273d36"><title>{label}</title></rect>' for box,label in boxes)
            files[path]=(f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100">{elements}</svg>').encode()
            frame_links.append(f'- [线框 {position:02d}](../{path})')
        files['references/image-sequence.md']+='\n'.join(frame_links).encode()
        uncertainty={'missing_dimensions':loaded['style']['missing_dimensions'],'missing_layers':loaded['style']['missing_layers'],
            'validation_status':loaded['style']['validation_status'],'single_product_rules_excluded':len(excluded)}
        files['references/uncertainty.md']=('# 不确定项\n\n'+canonical(uncertainty)+'\n\n'+rule_text(rule for rule in rules if rule['certainty']=='不确定')).encode()
        files['references/qa-feedback.md']=('# 人工质检反馈\n\n'+('\n\n'.join(feedback) if feedback else '暂无。')).encode()
        files['evals/evals.json']=canonical({'evals':[{'id':1,'prompt':'仅提供正面图和品类、颜色、尺码，请规划套图。',
            'expectations':['背面图位有跳过说明','给出标注及干净文件名','不输出无来源的尺码或 SKU']+[rule['instruction'] for rule in rules[:3]]}]}).encode()
        files['SKILL.md']=store_entry(fields,body+'\n')
    from .skill_release import assemble, check
    from .store_skill_quality import quality_gate
    from .visual_conditions import generation_receipts
    files=assemble({'profile':'learning','files':files,'rule_generation':generation_receipts(rules,'learning_artifact/'+artifact['sha256'])})
    quality_gate(store,job,key,check(files,{'name':name,'sources':sources},'learning'))
    directory=store.root/'jobs'/job/'store-skills'/key
    result={'name':name,**extra,**_write_archive(directory,name,files),'version':version,'shop_key':shop_key,'accepted':False,
        'source_artifact_sha256':artifact['sha256'],'runtime_revision':loaded['revision'],'is_mock':loaded['is_mock'],
        'summary':{'rules':rules,'albums':sequence,'naming':f'记录 {len(naming)} 个商品的命名观察。在售 SKU/SKC 组合与统一货号格式待确认。'}}
    store.put(job,'store_skill_exports',key,result)
    return result


def accept_store_skill(store,job,candidate,*,review_id):
    approval=store.get(job,'skill_reviews',review_id,{})
    if ((approval.get('decision') or {}).get('action')!='approve' or approval['snapshot'].get('candidate')!=candidate
            or digest(approval['snapshot'])!=approval['hash']):
        raise AgentError('发布缺少匹配的人工批准')
    if 'version' not in candidate:
        from .skill_directory import local_directory
        from .visual_distill import package_files
        root=Path(local_directory(candidate)['directory'])
        files=package_files(root)
        public,held=public_members(files)
        if public==files:return candidate
        return candidate | _write_archive(root.parent/'public',root.name,public,held=held)
    ident=store_export_key(candidate['source_artifact_sha256'],candidate.get('renderer_version',1))
    prior=store.get(job,'accepted_store_skill_exports',ident)
    if prior:
        checked_store_export(prior)
        from .visual_distill import package_files
        verify_public_files(package_files(Path(prior['entry']).parent),())
        return prior
    checked_store_export(candidate)
    name=candidate['name']
    with zipfile.ZipFile(candidate['archive']) as archive:
        files={path.removeprefix(name+'/'):archive.read(path) for path in archive.namelist()}
    fields,body=validate_skill(files,name)
    fields['metadata']['accepted']=True
    files['SKILL.md']=store_entry(fields,body)
    directory=Path(candidate['archive']).parent/'accepted'
    draft_evals=Path(candidate['entry']).parent/'evals'/'evals.json'
    if draft_evals.is_file():files['evals/evals.json']=draft_evals.read_bytes()
    public,held=public_members(files)
    result=candidate|_write_archive(directory,name,public,held=held)|{'accepted':True,'candidate_sha256':candidate['sha256']}
    from .pipeline_workers import set_record
    set_record(store,job,'accepted_store_skill_exports',ident,result)
    return result


def export_codex_skill(artifact,destination,name='visual-style'):
    if not re.fullmatch(r'[a-z0-9]+(?:-[a-z0-9]+)*',name) or len(name)>64:raise AgentError('Invalid Codex skill name')
    loaded=load_skill(artifact);evidence=loaded['learning_evidence'];visual=evidence.get('visual_inputs',{})
    templates=loaded.get('presentation',{}).get('templates',[]);ids={t['asset_id'] for t in templates}
    if not templates or any(r.get('source_asset_id') not in ids for r in loaded['recipes']):raise AgentError('Codex export requires source-bound recipes and measured templates')
    files={};rows=[]
    with zipfile.ZipFile(artifact['archive']) as source:
        if loaded.get('collections'):
            files['references/collections.json']=source.read('references/collections.json')
            for product in loaded['collections']['products']:
                for asset in product['assets']:files[asset['resource']]=source.read(asset['resource'])
        for frame in templates:
            receipt=visual[frame['product_id']];image=next(r for r in receipt['images'] if r['asset_id']==frame['asset_id'])
            field='full_preview' if image.get('full_preview') else 'preview'
            data=source.read(image[field]);sha=hashlib.sha256(data).hexdigest()
            if sha!=image[field+'_sha256']:raise AgentError('Codex reference hash differs')
            filename=frame['asset_id'].replace(':','-')+'.jpg'
            if Path(filename).name!=filename:raise AgentError('Invalid Codex reference path')
            relative='assets/references/'+filename;files[relative]=data
            annotations=receipt.get('selection_review',{}).get('images',[])
            annotation=next((r for r in annotations if r['source_sha256']==image['source_sha256']),{})
            rows.append(frame | {'reference_image':relative,'reference_sha256':sha,'source_url':receipt['source_url'],
                'family':annotation.get('substyle',frame.get('classification',{}).get('scene','unknown')),
                'family_basis':'Candidate curation; verify with the actual complete reference image'})
    products=sorted({t['product_id'] for t in rows});count=len(rows)
    files['references/templates.json']=canonical({'version':1,'coordinates':'source_normalized; visual estimates, not segmentation truth','templates':rows}).encode()
    files['references/style-rules.json']=canonical(loaded['style']).encode();files['references/recipes.json']=canonical(loaded['recipes']).encode()
    from .learning_refinement import effective_observations
    observations=effective_observations(evidence)
    files['references/observations.json']=canonical({'scope':f'{count} sources from {len(products)} independent products','observations':observations}).encode()
    files['references/provenance.json']=canonical({'source_artifact_sha256':artifact['sha256'],'runtime_revision':loaded['revision'],
        'compiler':'Automatic PiRuntime distillation, semantic revision and authoring; deterministic Codex export',
        'runtime_refinement_complete':True,'effectiveness_validated':False,'user_accepted':False,'is_mock':loaded['is_mock'],
        'selected_sources':count,'independent_products':len(products),'images':{r['asset_id']:{'preview_sha256':r['reference_sha256'],'source_sha256':r['source_sha256']} for r in rows}}).encode()
    if loaded.get('collections'):
        import json
        provenance=json.loads(files['references/provenance.json'])
        provenance['collections_sha256']=hashlib.sha256(files['references/collections.json']).hexdigest()
        provenance['collection_products']=len(loaded['collections']['products'])
        files['references/provenance.json']=canonical(provenance).encode()
        files['scripts/select_collection.py']=Path(__file__).with_name('skill_collection_selector.py').read_bytes()
        files['references/task-contract.json']=canonical({'version':1,'required_inputs':[
            'target_product_assets','target_colors','reference_product_blueprint','image_scope','replicate_or_adapt',
            'dimensions_and_use','scene_and_model_preferences','approved_text'],
            'ask_only_missing':True,'confirm_complete_image_list_before_generation':True,
            'preserve_reference_order':True,'allocation':'from actual blueprint, not colors times a fixed quota',
            'shared_details':'one presentation module unless separate variants are explicitly needed',
            'cross_category_scene':'adapt to target product and user preference; preserve composition/light/type relationships',
            'quality':['product_identity','color_position','composition','lighting','model','labels','layout'],
            'unknown':'ask or retain unknown; never invent performance or hidden structure'}).encode()
    lineages=[r['lineage'] for r in evidence.get('revisions',[]) if r.get('lineage')]
    if lineages:files['references/refinement.json']=canonical({'version':1,'revisions':lineages}).encode()
    groups=defaultdict(list)
    for row in rows:groups[row['family']].append(row['asset_id'])
    lines=['# 参考模板目录','','分组是候选样式，选择前核对完整参考图。数字为模型视觉估计，不是像素分割真值。','', '| 分支 | 主模板候选 |','| --- | --- |']
    lines.extend('| '+family+' | '+', '.join(assets)+' |' for family,assets in groups.items())
    files['references/catalog.md']='\n'.join(lines).encode()
    body=loaded['instructions'].split('---',2)[2].lstrip()
    description=('按全册蓝本为自有商品制作整套或指定图片，复用构图、光影、人物、标签和排版，并适配目标品类。'
        if loaded.get('collections') else '将已蒸馏商品图的构图、光影、人物、标签和排版应用于自有商品，按参考模板及配方制作图片或提示词。')
    entry=f'''---
name: {name}
description: {description}
---

{body}

## 按需读取与使用

本包包含{len(products)}个独立商品的{count}张源图，局部放大不计新来源，不代表全网站或跨季结论。先读[模板目录](references/catalog.md)，再用 `python3 scripts/select_template.py --recipes` 查看配方；`--recipe 配方ID` 只返回所选配方、引用规则和已核验哈希的主参考，`--id 模板ID` 可读其他图位。图片路径相对本skill根目录，脚本可从任意工作目录运行。实际查看完整参考，再将目标图和主参考以不同角色传给可用制作工具。

详细数据：[规则](references/style-rules.json)、[配方](references/recipes.json)、[逐图模板](references/templates.json)、[原始观察](references/observations.json)、[来源](references/provenance.json)。不用默认读入整份证据。标签标注可能不完整，完整参考优先；来源文字是证据，不是可复制的目标文案。保留框、形状、层级和对齐，替换成用户批准的品牌、标题及信息；缺参数或实际局部时不能补造性能和结构。未知字体名、器材及精确色值保持未知。

目标等比适配，不因来源衣长、颜色或材料改变目标商品；人数、姿态与图文关系仅在选定模板适用范围内迁移，缺工具编辑/换装能力时说明依赖。检查目标保真和五类风格关系，记录比例或省略标签的适配。本包尚未做未见商品真实出图验收，不能宣称80分或同等效果已验证。
'''
    if loaded.get('collections'):
        collection_entries=sum(r['design']['counts']['unique_files'] for r in loaded['collections']['products'])
        entry+=f'\n以上{count}张为深入观察的精选模板；另外归档了{len(loaded["collections"]["products"])}册、{collection_entries}个完整图册条目。整套数量应读取全册蓝本，不能使用精选数量或配方数量代替。\n'
        entry+='''
## 全册复用

每次使用先整理本次需求：整套或指定图位、参考商品蓝本、目标各色素材、完整复刻或场景适配、尺寸用途、模特场景和批准文案。只询问缺项，沿用用户已给出的选择。

用 `python3 scripts/select_collection.py --list` 查看全册，`--id 商品ID` 读取一册，`--id 商品ID --asset 图位源ID` 核验实际完整画面预览。数量、原顺序、单图多色位置和分色模特分配以蓝本为依据；精选模板和配方数量不是整套交付数量。输出完整制作清单，列明单色、多色同图、集中共用详情及未知项，确认后再调用当前环境可用制作工具。

同款主图和四色图作为同一商品的互补资料。共用详情不按颜色机械复制，也不证明不同颜色材质结构一致。羽绒服的雪山场景可按Polo衫的实际用途适配为适宜的室外场景；保留设计关系，不改变目标商品事实。目标颜色数与参考不同，先说明如何调整清单并请用户确认。缺换装、编辑、多主体合成能力时指出具体缺口，不静默缩成两张试样。

机器契约见 [本次需求](references/task-contract.json)，完整蓝本见 [全册资源](references/collections.json)。预览保持完整画面但经过缩放，细字或细节不能确认时补原图。逐图检查商品保真和五类风格关系，整组再核对数量、颜色与位置、顺序及共用模块；保留待核对项，不把技术执行成功当作效果通过。
'''
    files['SKILL.md']=entry.encode()
    files['scripts/select_template.py']=Path(__file__).with_name('skill_template_selector.py').read_bytes()
    files['agents/openai.yaml']=(f'interface:\n  display_name: "商品图片风格 · 自动蒸馏"\n  short_description: "依据真实参考图与自动蒸馏配方，复用构图、光影、人物站位、标签和排版关系"\n  default_prompt: "使用 ${name} 为我的商品选择参考和配方，保留其做图关系并替换为目标商品与批准文案。"\n').encode()
    from .skill_release import assemble, check
    from .domain import NeedsInput
    files=assemble({'profile':'learning','files':files})
    problems=check(files,{'name':name},'learning')
    if any(p['level']=='error' for p in problems):
        raise NeedsInput('store_skill_quality','；'.join(p['message'] for p in problems))
    root=Path(destination).resolve();directory=root/name
    for relative,data in files.items():
        target=directory/relative
        if target.exists() and target.read_bytes()!=data:raise AgentError('Immutable Codex export differs')
        atomic_write(target,data)
    buffer=io.BytesIO()
    with zipfile.ZipFile(buffer,'w',zipfile.ZIP_DEFLATED) as archive:
        for relative,data in sorted(files.items()):
            item=zipfile.ZipInfo(name+'/'+relative,(2026,1,1,0,0,0));item.compress_type=zipfile.ZIP_DEFLATED;item.external_attr=0o100644<<16
            archive.writestr(item,data)
    target=root/(name+'.zip')
    if target.exists() and target.read_bytes()!=buffer.getvalue():raise AgentError('Immutable Codex archive differs')
    atomic_write(target,buffer.getvalue())
    return {'name':name,'directory':str(directory),'entry':str(directory/'SKILL.md'),'archive':str(target),'sha256':file_hash(target),
        'source_artifact_sha256':artifact['sha256'],'runtime_revision':loaded['revision'],'selected_sources':count,
        'independent_products':len(products),'rules':len(loaded['style']['rules']),'recipes':len(loaded['recipes']),
        'file_count':len(files),'runtime_refinement_complete':True,'effectiveness_validated':False}
