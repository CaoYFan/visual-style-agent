"""Build an independently loadable brand Skill from frozen measurements."""
from collections import Counter, defaultdict
from io import BytesIO
import json
import os
from pathlib import Path
import sys
import subprocess
import time

from PIL import Image

from .codex_skill import store_entry, store_skill_name
from .domain import AgentError, Layout, VisualRules, VisualAuthor
from .pipeline_collection import album_sequence, freeze_file, load_collection, read_receipt
from .skill_standard import validate_skill
from .storage import atomic_write, canonical, digest, file_hash

SECTIONS = ('怎么用这个 Skill','品牌设计语言概要','设计原则与启发式','主图位清单','叠加元素','跨品类使用','参考图使用','出图步骤','缺项处理','边界')
PRIOR = '通用服装电商图通常采用浅色背景、居中构图和正面展示。把品牌特有的裁切、留白、光线、人物和卡片安排与这些先验逐项对照。'
SPEC = Path(__file__).with_name('visual_distillation.md')
CREATOR = Path(os.environ.get('VSA_SKILL_CREATOR') or Path.home()/'.codex/skills/.system/skill-creator')
# 仓库自带的 Skill 编写指引。本机装有 skill-creator 时优先用它，没有时用这份，蒸馏与验收不再依赖仓库外的文件。
BUNDLED_GUIDE = Path(__file__).with_name('skill_authoring_guide.md')


def creator_guide():
    external = CREATOR/'SKILL.md'
    return (external if external.is_file() else BUNDLED_GUIDE).read_text()


def creator_validate(root):
    script = CREATOR/'scripts/quick_validate.py'
    if not script.is_file():
        # 内置校验与 skill-creator 的 quick_validate 规则一致（skill_standard.validate_skill）。
        validate_skill(package_files(root),Path(root).name)
        return
    result = subprocess.run([sys.executable,str(script),str(root)],capture_output=True,text=True,timeout=30)
    if result.returncode:
        raise AgentError('skill-creator 校验失败 '+result.stdout.strip()[:300])


def package_files(root):
    files = {}
    for path in sorted(root.rglob('*')):
        if path.is_symlink():
            raise AgentError('Skill 中存在外部链接')
        if path.is_file():
            files[path.relative_to(root).as_posix()] = path.read_bytes()
    return files


def inventory(files):
    from hashlib import sha256
    return {k:sha256(v).hexdigest() for k,v in files.items() if k!='FIDELITY.md'}


def skill_version(files):
    """The version field and the subsequent evaluation report cannot hash themselves."""
    import re
    entry, changed = re.subn(rb'(?m)^  skill_version: [^\n]+$',b'  skill_version: pending',files['SKILL.md'],count=1)
    if changed!=1:raise AgentError('Skill 版本字段缺失')
    return digest(inventory(files | {'SKILL.md':entry}))


def partition(data):
    products = {p['id']:p for p in data['products']}
    seed = data['products'][0]['id']
    protected = {r['sha256'] for r in data['occurrences'] if r['product_id']==seed}
    holdout, used = {}, set()
    for row in data['occurrences']:
        category = products[row['product_id']]['category']
        if row['region'] not in ('main','detail'):continue
        if category in holdout or row['sha256'] in protected | used or data['category_coverage'][category]<=1:
            continue
        holdout[category] = row
        used.add(row['sha256'])
    return holdout


def qualify_principles(rules, support):
    principles = []
    for rule in rules['principles']:
        if not set(rule['evidence'])<=support.keys():
            raise AgentError('设计原则引用了未知观察')
        if (len(set(rule['evidence']))>=2 and len(set().union(*(support[i] for i in rule['evidence'])))>=2
                and rule['transfer'] and rule['distinctive']):
            principles.append(rule)
        elif len(rules['heuristics'])<10:
            rules['heuristics'].append(rule['rule'])
    if not 3<=len(principles)<=7:
        raise AgentError('跨商品三重验证原则数量不足')
    return principles


def distill(collection, directory, model, *, revision=0, previous=None, feedback=None):
    data = load_collection(collection, verify_images=False)
    seed = data['products'][0]
    name = store_skill_name(seed['brand'])
    root = directory/name
    research = root/'references/research'
    prior = research/'00-prior.md'
    if not prior.exists():
        atomic_write(prior, PRIOR.encode())
    if prior.read_text()!=PRIOR:raise AgentError('先验快照已变化')
    if not (directory/'measurement-start.json').exists():
        freeze_file(directory/'measurement-start.json',{'prior_sha256':file_hash(prior),
                    'prior_written_ns':prior.stat().st_mtime_ns,'before_image_read_ns':time.time_ns()})
    data = load_collection(collection)
    held = partition(data)
    held_hashes = {row['sha256'] for row in held.values()}
    products = {p['id']:p for p in data['products']}
    sequence = album_sequence(data)
    training = [r for r in data['occurrences'] if r['sha256'] not in held_hashes]
    previous_obs = {}
    if previous:
        old = read_receipt(previous)
        oldfiles = package_files(Path(old['root']))
        if old['collection_sha256']!=data['collection_sha256'] or inventory(oldfiles)!=old['files']:
            raise AgentError('补蒸馏来源快照或 Skill 哈希不匹配')
        previous_obs = {sha:{k:v for k,v in observation.items() if k!='categories'}
                        for sha,observation in json.loads(oldfiles['references/research/observations.json']).items()}
    repair_slots = {n for n in (feedback or {}).get('slots',[]) if 1<=n<=len(sequence)}
    remeasure = {sequence[n-1]['sha256'] for n in repair_slots}
    spec = SPEC.read_text()
    def measure(hashes):
        result = {}
        for start in range(0,len(hashes),4):
            batch = hashes[start:start+4]
            assets = [data['assets'][sha] | {'image_id':f'image-{i+1}'} for i,sha in enumerate(batch)]
            try:
                response = model('measure-'+digest(batch),'visual_measure',{'sources':assets,'instruction':spec})
            except ValueError as exc:
                errors = getattr(exc,'errors',lambda:[])()
                loc = errors[0]['loc'] if errors else ()
                idx = loc[1] if len(loc)>1 and isinstance(loc[1],int) and loc[1]<len(batch) else 0
                positions = [str(i) for i,r in enumerate(sequence,1) if r['sha256']==batch[idx]]
                raise AgentError('第 '+ '、'.join(positions)+' 位规则缺项 '+'.'.join(map(str,loc[2:]))) from exc
            frames = response['frames']
            if [f['image_id'] for f in frames]!=[a['image_id'] for a in assets]:
                raise AgentError('视觉观察与图片顺序不一致')
            for sha,frame in zip(batch,frames,strict=True):
                result[sha] = (Layout.model_validate(frame['layout']).model_dump(),frame['source_copy'])
        return result
    hashes = list(dict.fromkeys(r['sha256'] for r in training))
    measured = measure([s for s in hashes if s not in previous_obs or s in remeasure])
    observations = {s:measured[s][0] if s in measured else previous_obs[s] for s in hashes}
    banned = {v.strip() for _,phrases in measured.values() for v in phrases if v.strip()}
    if previous:
        banned.update(old.get('excluded_copy',[]))
    ground = []
    held_measurements = {} if previous else measure([r['sha256'] for r in held.values()])
    banned.update(v.strip() for _,phrases in held_measurements.values() for v in phrases if v.strip())
    for category, row in held.items():
        measurement = held_measurements[row['sha256']][0] if not previous else next(
            r['layout'] for r in json.loads(oldfiles['references/research/holdout.json']) if r['sha256']==row['sha256'])
        ground.append({'category':category,'purpose':measurement['purpose'],'sha256':row['sha256'],'layout':measurement})
    idmap = {sha:f'obs-{i:03}' for i,sha in enumerate(observations,1)}
    support = defaultdict(set)
    for row in training:
        support[idmap[row['sha256']]].add(row['product_id'])
    # Short evidence rows keep the synthesis input independent of album resolution.
    evidence = [{'id':idmap[sha], 'products':sorted(support[idmap[sha]]),
                 'purpose':layout['purpose'],'observed':layout['observed'],'inferred':layout['inferred']}
                for sha,layout in observations.items()]
    rules = VisualRules.model_validate(model('rules','visual_rules',{'prior':PRIOR,'instruction':spec,
        'evidence':evidence,'categories':list(data['category_coverage']),'feedback':feedback or {}})).model_dump()
    if set(rules['categories'])!=set(data['category_coverage']):
        raise AgentError('品类锚点覆盖不足')
    principles = qualify_principles(rules,support)
    rules['principles'] = principles
    slots, references, uses, reference_sources = [], [], Counter(), {}
    overlays = {}
    if previous and repair_slots:
        for path, category_name in old['reference_categories'].items():
            if not any(path==f'references/images/slot-{n:02}.jpg' for n in repair_slots):
                uses[category_name] += 1
    for n, row in enumerate(sequence,1):
        layout = observations[row['sha256']]
        category = lambda r: products[r['product_id']]['category']
        rule_path = f'references/slots/slot-{n:02}.json'
        if previous and repair_slots and n not in repair_slots:
            slot = json.loads(oldfiles[rule_path])
            atomic_write(root/rule_path,oldfiles[rule_path])
            slots.append({'position':n,'purpose':slot['purpose'],'rule':rule_path})
            overlays[str(n)] = slot['layout']['labels']
            if reference:=slot['reference']:
                atomic_write(root/reference,oldfiles[reference])
                sha = old['reference_sources'][reference]
                reference_sources[reference] = sha
                references.append({'reference':reference,'category':old['reference_categories'][reference],'layout':previous_obs[sha]})
            continue
        reference = None
        if n<=data['main_image_count']:
            candidates = [r for r in training if observations[r['sha256']]['role']==layout['role']]
            chosen = min(candidates,key=lambda r:(uses[category(r)],len(observations[r['sha256']]['labels']),
                                                  -observations[r['sha256']]['subject']['height']))
            uses[category(chosen)] += 1
            reference = f'references/images/slot-{n:02}.jpg'
            with Image.open(data['assets'][chosen['sha256']]['path']) as im:
                im = im.convert('RGB')
                im.thumbnail((1024,1024))
                out = BytesIO()
                im.save(out,format='JPEG',quality=85)
            atomic_write(root/reference,out.getvalue())
            reference_sources[reference] = chosen['sha256']
            references.append({'reference':reference,'category':category(chosen),'layout':observations[chosen['sha256']]})
        width,height = data['assets'][row['sha256']]['size']
        valid_rules = [p['rule'] for p in principles if idmap[row['sha256']] in p['evidence']]
        slot = {'position':n,'purpose':layout['purpose'],'required':n<=data['main_image_count'],
                'observation':idmap[row['sha256']],'canvas_ratio':[width,height],
                'subject_height':layout['subject']['height'],'layout':layout,
                'categories':rules['categories'],'intent':layout['inferred'],
                'design_rules':valid_rules or rules['heuristics'],'reference':reference,'pure_rules':reference is None}
        overlays[str(n)] = layout['labels']
        freeze_file(root/rule_path,slot)
        slots.append({'position':n,'purpose':layout['purpose'],'rule':rule_path})
    blueprint = {'main_image_count':data['main_image_count'],'slots':slots}
    freeze_file(root/'references/blueprint.json',blueprint)
    from .tmall_discovery import apparel_family
    families = {apparel_family(c) or c for c in rules['categories']}
    if '羽绒服' in families:families.add('外套')
    inferred = {c:rules['inference_method'] for c in ('外套','裤子','鞋','帽') if c not in families}
    freeze_file(root/'references/categories.json',{'covered':rules['categories'],'inferred':inferred,'inference_method':rules['inference_method']})
    freeze_file(root/'references/overlays.json',overlays)
    freeze_file(research/'observations.json',{sha:layout | {'categories':sorted({
        products[p]['category'] for p in support[idmap[sha]]})} for sha,layout in observations.items()})
    freeze_file(research/'holdout.json',ground)
    freeze_file(root/'references/principles.json',rules | {'support':{k:sorted(v) for k,v in support.items()}})
    author = VisualAuthor.model_validate(model('skill-author','visual_author',{'creator':creator_guide(),
        'brand':seed['brand'],'rules':rules,'blueprint':blueprint,'references':references,'sections':list(SECTIONS),
        'instruction':'按给定章节写中文 Skill 正文，分别说明目标资料有无、纯规则、主图首批和每批六张、待补蒸馏，案例逐图填写。'}))
    if set(author.sections)!=set(SECTIONS) or sorted(c.reference for c in author.cards)!=sorted(r['reference'] for r in references):
        raise AgentError('Skill 正文章节或参考图案例卡缺失')
    body = []
    for heading in SECTIONS:
        body.extend(['## '+heading,'',author.sections[heading],''])
        if heading==SECTIONS[0]:
            body.append('运行时不要读取 research/。品牌原则见 references/brand-style.md 和 references/principles.json；案例见 references/casebook.md。')
        if heading=='主图位清单':
            body.extend([f"{r['position']}. {r['purpose']} — {r['rule']}" for r in slots[:data['main_image_count']]])
        if heading=='跨品类使用':
            body.append('查阅 references/categories.json、references/overlays.json 和 references/blueprint.json。')
    atomic_write(root/'references/brand-style.md',(author.brand_style+'\n'+'\n'.join(
        [p['prior_delta']+' · '+p['rule']+'。证据 '+', '.join(p['evidence'])+'。'+p['transfer']+' '+p['distinctive']+' '+p['exception'] for p in principles]+rules['heuristics']+rules['misreadings']+rules['boundaries'])).encode())
    case_categories = {r['reference']:r['category'] for r in references}
    atomic_write(root/'references/casebook.md','\n\n'.join(' · '.join([case_categories[c.reference],*c.model_dump().values()]) for c in author.cards).encode())
    meta = {'brand':seed['brand'],'main_image_count':data['main_image_count'],'categories_covered':list(rules['categories']),
            'categories_inferred':list(inferred),'revision':revision,'skill_version':'pending'}
    description = f"{seed['brand']}品牌电商主图设计规范。制作跨品类商品主图时使用，一般性图片问题不触发。"
    atomic_write(root/'SKILL.md',store_entry({'name':name,'description':description,'metadata':meta},'\n'.join(body)+'\n'))
    version = skill_version(package_files(root))
    meta['skill_version'] = version
    atomic_write(root/'SKILL.md',store_entry({'name':name,'description':description,'metadata':meta},'\n'.join(body)+'\n'))
    files = package_files(root)
    text = '\n'.join(value.decode() for path,value in files.items() if path.endswith(('.md','.json')))
    if any(phrase in text for phrase in banned):
        raise AgentError('Skill 文本含来源卖点、价格或促销语，须重新提炼')
    validate_skill(files,name)
    creator_validate(root)
    hashes = inventory(files)
    return freeze_file(directory/'distill-handoff.json',{'root':str(root),'files':hashes,'skill_sha256':version,
        'collection_sha256':data['collection_sha256'],'revision':revision,'slots':slots[:data['main_image_count']],
        'excluded_copy':sorted(banned),'reference_sources':reference_sources,'reference_categories':{r['reference']:r['category'] for r in references},'holdout':[r['sha256'] for r in ground]})
