"""Build an independently loadable brand Skill from frozen measurements."""
from collections import Counter, defaultdict
import json
import os
from pathlib import Path
import sys
import subprocess
import time


from .codex_skill import store_entry, store_skill_name
from .domain import AgentError, CaseCard, Layout, NeedsInput, TASK_SCHEMAS, VisualRules, VisualAuthor, VisualCards
from .pipeline_collection import album_sequence, collection_sources, freeze_file, load_collection, read_receipt
from .skill_standard import validate_skill
from .source_copy import CopyCheck, policy as copy_policy
from .store_skill_render import render_store_skill
from .visual_conditions import require_measured_groups
from .visual_skill_standard import VERSION, check_standard, compile_rules, execution_rule, plan_albums
from .storage import atomic_write, canonical, digest, file_hash

SECTIONS = ('怎么用这个 Skill','品牌设计语言概要','设计原则与启发式','主图位清单','叠加元素','跨品类使用','参考图使用','出图步骤','缺项处理','边界')
PRIOR = '通用服装电商图通常采用浅色背景、居中构图和正面展示。把品牌特有的裁切、留白、光线、人物和卡片安排与这些先验逐项对照。'
SPEC = Path(__file__).with_name('visual_distillation.md')
CREATOR = Path(os.environ.get('VSA_SKILL_CREATOR') or Path.home()/'.codex/skills/.system/skill-creator')


def task_instruction(task):
    blocks=SPEC.read_text().split('## ')
    return next(block.split('\n',1)[1].strip() for block in blocks if block.startswith(task+'\n'))


def creator_validate(root):
    script = CREATOR/'scripts/quick_validate.py'
    if not script.is_file():
        raise AgentError('找不到 skill-creator 校验脚本，请配置 VSA_SKILL_CREATOR')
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


def partition(data, target=3, maximum=5, *, sealed=None):
    """Choose distinct non-seed products while preserving three training images per donor."""
    products = data['products']
    rows = defaultdict(list)
    owners = defaultdict(set)
    for row in data['occurrences']:
        owners[row['sha256']].add(row['product_id'])
        if row['region'] in ('main','detail'):
            rows[row['product_id']].append(row)
    protected = {r['sha256'] for r in data['occurrences'] if r['product_id']==products[0]['id']}
    available = {p['id']:{r['sha256'] for r in rows[p['id']]} for p in products}
    groups = defaultdict(list)
    for product in products[1:]:
        groups[product['category']].append(product['id'])
    result = {}
    for sha in sealed or ():
        row=next((r for r in data['occurrences'] if r['sha256']==sha and r['sha256'] not in protected
                  and r['region'] in ('main','detail') and r['product_id'] not in result),None)
        if not row:raise AgentError('谱系留出集与采集不一致')
        result[row['product_id']]=row
        protected.add(sha)
        for owner in owners[sha]:available[owner].discard(sha)
    if sealed is not None:return result
    for i in range(max(map(len,groups.values()),default=0)):
        for group in groups.values():
            if i>=len(group):continue
            ident = group[i]
            if ident in result:continue
            candidates = [(n,r) for n,r in enumerate(rows[ident]) if r['sha256'] not in protected and
                          all(len(available[k])>3 for k in owners[r['sha256']])]
            if not candidates:continue
            k = len(result)
            region = ('main','detail')[k%2]
            position = (0,0.5,1)[k%3] * (len(rows[ident])-1)
            _,row = min(candidates,key=lambda pair:(pair[1]['region']!=region,abs(pair[0]-position)))
            result[ident] = row
            protected.add(row['sha256'])
            for owner in owners[row['sha256']]:available[owner].discard(row['sha256'])
            if len(result)>=min(maximum,max(target,len(groups))):return result
    return result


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
        raise AgentError(f'principles 有 {len(principles)} 条通过跨商品验证，须为 3–7 条')
    return principles


def workbench_entry(standard_body, guidance):
    sections = dict(guidance)
    sections['参考图使用'] += ' 需要对照实例时查阅 references/casebook.md。'
    sections['品牌设计语言概要'] += ' 品牌研究摘要见 references/brand-style.md。'
    sections['跨品类使用'] += ' 品类适配和叠加位置按需查阅 references/categories.json 和 references/overlays.json。'
    body = []
    skip = False
    for line in standard_body.splitlines():
        heading = line.removeprefix('## ') if line.startswith('## ') else None
        title = {'怎么用':SECTIONS[0],'图位清单':'主图位清单'}.get(heading,heading)
        if heading:skip = title in sections or heading=='图位清单'
        elif skip:continue
        if title in sections:
            body.extend(['## '+title,'',sections.pop(title)])
        else:
            body.append(line)
    for heading in SECTIONS:
        if heading in sections:body.extend(['','## '+heading,'',sections[heading]])
    return '\n'.join(body)+'\n'


def inference_section(inferred):
    return ('\n## 推测品类\n\n'+'\n'.join('- '+c+'（推测，无采集样本）：'+(v.get('description') or '需要补充适用依据。') for c,v in sorted(inferred.items()))+'\n').encode()


def field_error(error):
    details=getattr(error,'errors',lambda:[])()
    return '；'.join('.'.join(map(str,e['loc']))+' '+e['msg'] for e in details) or str(error)


def infer_categories(model, requested, rules, rounds, exhausted, feedback, *, key_prefix='inference-v1'):
    from .visual_writing import inference_errors, render_inference, rule_summaries
    from .store_skill_quality import issue
    summaries=rule_summaries(rules)
    pending=list(requested)
    result={}
    errors={}
    for attempt in range(min(2,rounds)+1):
        if not pending:break
        payload={'rule_summaries':summaries,'categories':pending,'instruction':task_instruction('visual_inference')}
        if attempt:payload['field_errors']=errors
        elif feedback:payload['feedback_items']=feedback
        try:raw=model(f'{key_prefix}-{attempt}','visual_inference',payload)
        except (ValueError,NeedsInput) as error:
            if isinstance(error,NeedsInput) and error.reason!='model_output_invalid':raise
            errors={c:field_error(error) for c in pending}
            continue
        # Validate each requested category separately so valid siblings survive a retry.
        rows=raw.get('inferred',{})
        if isinstance(rows,dict) and set(rows)-set(pending):
            errors={c:'类目键只能从本轮清单选择：'+'、'.join(pending) for c in pending}
            continue
        errors={}
        for category in pending:
            value=rows.get(category) if isinstance(rows,dict) else None
            reasons=inference_errors(category,value,summaries)
            if reasons:
                errors[category]='；'.join(reasons)
            else:
                result[category]=value | {'description':render_inference(value,summaries)}
        pending=list(errors)
    for category in pending:
        result[category]={'manual_fields':errors[category]}
        exhausted.append(issue('inference_specific','需人工补充 '+category+' '+errors[category]) | {'target':'inferred/'+category})
    return result


def write_cards(model, references, selected, previous, copy_check, rounds, exhausted, feedback):
    from .visual_writing import CARD_FIELDS, card_facts, card_issues
    layouts={r['reference']:r['layout'] for r in references}
    result={c['reference']:c.copy() for c in previous}
    pending={r['reference']:list(CARD_FIELDS) for r in selected}
    errors=[]
    for attempt in range(min(2,rounds)+1):
        if not pending:break
        payload={'instruction':task_instruction('visual_cards'),'fields':pending,
                 'references':[{'reference':ref,'layout':layouts[ref]} for ref in pending]}
        if errors:payload['field_errors']=errors
        elif feedback:payload['feedback_items']=feedback
        try:raw=VisualCards.model_validate(model(f'case-cards-v1-{attempt}','visual_cards',payload)).cards
        except (ValueError,NeedsInput) as error:
            if isinstance(error,NeedsInput) and error.reason!='model_output_invalid':raise
            raw={}
        for ref in pending:
            stem=Path(ref).stem
            if ref not in raw and stem in raw and sum(Path(r).stem==stem for r in pending)==1:
                raw[ref]=raw[stem]
        errors=[]
        retry={}
        for ref,fields in pending.items():
            card=result.setdefault(ref,{'reference':ref})
            for field in fields:card[field]=raw.get(ref,{}).get(field,'')
            for problem in card_issues([card],copy_check):
                field=problem['field']
                if field in fields:
                    retry.setdefault(ref,[]).append(field)
                    errors.append(problem)
        pending=retry
    for problem in errors:
        ref=problem['target'].removeprefix('cards/')
        result[ref][problem['field']]='需人工补充'
        exhausted.append(problem | {'message':'需人工补充：'+problem['message']})
    edited={r['reference'] for r in selected}
    return [CaseCard.model_validate(result[r['reference']] | card_facts(r['layout'])).model_dump()
            if r['reference'] in edited else result[r['reference']] for r in references]


def distill(collection, directory, model, *, store, job, rounds, revision=0, previous=None, feedback=None, scope=None, measurements=None, sealed=None, complete_evaluation=False):
    from .visual_wait import completed_wait,copy_fields,preserve_field,repair_copy_fields
    previous_wait=store.get(job,'visual_manual_fields','current')
    choice=store.get(job,'visual_wait_choice','current',{})
    if choice:directory=directory/('repair-'+choice['wait_hash'][:16])
    committed=directory/'distill-handoff.json'
    if committed.is_file():
        receipt={'path':str(committed.resolve()),'sha256':file_hash(committed)}
        prior=read_receipt(receipt)
        if inventory(package_files(Path(prior['root'])))!=prior['files'] or prior['collection_sha256']!=load_collection(collection,verify_images=False)['collection_sha256']:
            raise AgentError('已冻结蒸馏版本发生变化')
        completed_wait(store,job,previous_wait)
        return receipt
    call=model
    repaired_principles=False
    def model(key,task,payload):
        nonlocal repaired_principles
        if task not in ('visual_measure','visual_rules','visual_style_rules','visual_author'):
            return call(key,task,payload)
        original_key=key
        targeted=choice and (choice.get('stage')==key or task=='visual_measure' and key in ' '.join(choice['field_errors']))
        saved=store.get(job,'visual_field_baseline',key,{}) if targeted else {}
        original=saved.get('original')
        flagged=saved.get('flagged',[])
        if saved:
            payload=payload | {'previous_result':original,'field_errors':choice['field_errors'],
                               'repair_choice':choice['choice'],'instruction':payload['instruction']+' 仅改写命中的字段，原有场景和商品编号保持一致。'}
        if targeted:key+='-repair-'+choice['wait_hash'][:12]
        hits={}

        for attempt in range(min(rounds,2)+1):
            stage=key if not attempt else f'{key}-fields-{attempt}'
            try:
                raw=call(stage,task,payload)
                result=TASK_SCHEMAS[task].model_validate(raw).model_dump()
                if task=='visual_measure' and [f['image_id'] for f in result['frames']]!=[a['image_id'] for a in payload['sources']]:
                    raise ValueError('frames.image_id 须与输入图像次序一致')
                if task=='visual_rules' and set(result['categories'])!=set(payload['categories']):
                    raise ValueError('categories 的键须为 '+'、'.join(payload['categories']))
                if task in ('visual_rules','visual_style_rules'):
                    ids={r['id'] for r in payload['evidence']}
                    for index,r in enumerate(result.get('principles',result.get('rules',[]))):
                        if set(r['evidence'])-ids:
                            raise ValueError(f'第 {index+1} 项 evidence 只能选输入 evidence 的 id')
                    if task=='visual_rules':
                        if original is not None:
                            result=repair_copy_fields(original,result,flagged)
                        support={r['id']:set(r['products']) for r in payload['evidence']}
                        try:
                            qualify_principles({'principles':result['principles'],'heuristics':[]},support)
                        except AgentError as error:
                            if len(result['principles'])>7:
                                cited={i for p in result['principles'] for i in p['evidence']}
                                payload=payload | {'evidence':[r for r in payload['evidence'] if r['id'] in cited],
                                                   'previous_principles':result['principles']}
                            raise ValueError(str(error)+'。保留代表性的设计原则，每条须有至少两个不同商品支持。') from None
                        hits=copy_fields(result,copy_check)
                        if hits:
                            if original is None:
                                original=result
                                flagged=list(hits)
                                store.put(job,'visual_field_baseline',key,{'original':original,'flagged':flagged})
                                cited={i for p in original['principles'] for i in p['evidence']}
                                payload=payload | {'previous_result':original,'evidence':[r for r in payload['evidence'] if r['id'] in cited]}
                            raise ValueError('保持原结果的顺序和证据，仅改写以下字段，描述可见设计并移除来源文案：'+
                                             '、'.join('.'.join(map(str,path))+'「'+'/'.join(v)+'」' for path,v in hits.items()))
                        if original is not None:repaired_principles=True
                return result
            except NeedsInput as error:
                if error.reason not in ('stage_retry_exhausted','model_output_invalid'):raise
                if task=='visual_measure':
                    from .visual_measure_review import recover_measured_frames
                    recovered=recover_measured_frames(store,job,stage,payload['sources'])
                    if recovered is not None:return recovered
                field=store.get(job,'model_validation_feedback',stage,{}).get('feedback',{}).get('error',str(error))
                break
            except ValueError as error:
                field=field_error(error)
                payload=payload | {'field_errors':[field]}
        notice={'stage':original_key,'task':task,'field_errors':[field],
                'images':[a['sha256'] for a in payload.get('sources',[])],
                'copy_hits':sorted({v for values in hits.values() for v in values}),'attempt':key}
        store.put(job,'visual_manual_fields','current',notice)
        raise NeedsInput('visual_manual_fields','需人工补充：'+field)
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
    parent = previous or measurements
    sealed = read_receipt(parent)['holdout'] if parent else sealed
    held = partition(data,sealed=sealed)
    held_hashes = {row['sha256'] for row in held.values()}
    products = {p['id']:p for p in data['products']}
    sequence = album_sequence(data)
    training = [r for r in data['occurrences'] if r['sha256'] not in held_hashes]
    from .skill_release import assemble, claims, sample_status, suitable
    from .skill_revision import keep_integrity, notes
    author_sections = [h for h in SECTIONS if h!='主图位清单']
    previous_obs = {}
    oldfiles = {}
    limited = previous is not None and scope is not None
    rerule = not limited or scope['rules']
    plan = (feedback or {}).get('plan',[])
    source = previous or measurements
    if source:
        old = read_receipt(source)
        oldfiles = package_files(Path(old['root']))
        if old['collection_sha256']!=data['collection_sha256'] or inventory(oldfiles)!=old['files']:
            raise AgentError('补蒸馏来源快照或 Skill 哈希不匹配')
        previous_obs = {sha:{k:v for k,v in observation.items() if k!='categories'}
                        for sha,observation in json.loads(oldfiles['references/research/observations.json']).items()}
    if limited and scope['inferred'] and not any(scope[k] for k in ('slots','rules','sections','cards')):
        frozen=json.loads(oldfiles['references/categories.json'])
        private='references/research/inferred.json'
        inferred=json.loads(oldfiles[private]) if private in oldfiles else frozen['inferred']
        if set(scope['inferred'])-set(inferred):raise AgentError('推断范围包含未知品类')
        exhausted=[]
        portable=json.loads(oldfiles['references/rules.json'])['rules']
        from .visual_conditions import verify_receipts
        verify_receipts(portable,old.get('rule_generation'))
        updated=infer_categories(model,scope['inferred'],portable,rounds,exhausted,notes(plan,'inferred/'))
        inferred.update(updated)
        if private in oldfiles:
            uncertainty=oldfiles['references/uncertainty.md'].split('\n## 推测品类\n'.encode())[0]+inference_section(inferred)
            files=oldfiles | {private:canonical(inferred).encode(),'references/uncertainty.md':uncertainty}
        else:files=oldfiles | {'references/categories.json':canonical(frozen).encode()}
        import re
        entry=re.sub(rb'(?m)^  revision: [^\n]+$',f'  revision: {revision}'.encode(),files['SKILL.md'])
        version=skill_version(files | {'SKILL.md':entry})
        files['SKILL.md']=re.sub(rb'(?m)^  skill_version: [^\n]+$',b'  skill_version: '+version.encode(),entry)
        keep_integrity(oldfiles,files,scope)
        for path,blob in files.items():
            if path!='FIDELITY.md':atomic_write(root/path,blob)
        prior_issues=[i for i in old.get('exhausted_issues',[]) if not (i['code']=='inference_specific'
                      and any(c in i['message'] for c in scope['inferred']))]
        return freeze_file(committed,old | {'root':str(root),'files':inventory(files),'skill_sha256':version,
                          'revision':revision,'distill_job':job,'exhausted_issues':prior_issues+exhausted})
    repair_slots = {n for n in (scope or feedback or {}).get('slots',[]) if 1<=n<=len(sequence)}
    previous_sources=old.get('reference_sources',{}) if limited and old.get('content_version')==7 else {}
    def bound_source(n):
        return previous_sources.get(f'references/images/slot-{n:02}.jpg',sequence[n-1]['sha256'])
    remeasure = {bound_source(n) for n in repair_slots}
    old_ground = {r['sha256']:r['layout'] for r in json.loads(oldfiles.get('references/research/holdout.json',b'[]'))}
    historical=source and any('background_kind' not in v for v in previous_obs.values())
    normalized={}
    if historical and (not limited or scope['rules'] or scope['cards']):
        from .measurement_mapping import migrate
        normalized=migrate(previous_obs,old['skill_sha256'],store.root)
        if not limited:previous_obs=normalized
    spec = task_instruction('visual_measure')
    unresolved_batches = []
    def measure(hashes):
        result = {}
        for start in range(0,len(hashes),4):
            batch = hashes[start:start+4]
            assets = [data['assets'][sha] | {'image_id':f'image-{i+1}'} for i,sha in enumerate(batch)]
            batch_id = digest(batch)
            key = 'measure-v4-' + batch_id
            instruction = spec
            # A previously submitted batch keeps its prompt, schema and accounting on resume.
            old_key = 'measure-v3-' + batch_id
            if store.db.execute('SELECT 1 FROM stages WHERE job=? AND key=?', (job,old_key)).fetchone():
                key = old_key
                first = store.db.execute('SELECT id FROM model_calls WHERE job=? AND stage=? ORDER BY rowid LIMIT 1',
                                         (job,key)).fetchone()
                if first:
                    request = store.get(job,'model_request_inputs',first[0],{})
                    instruction = request.get('payload',{}).get('instruction',spec)
            payload={'sources':assets,'instruction':instruction,
                     **({'feedback_items':notes(plan,'slots/')} if repair_slots else {})}
            pending=store.get(job,'visual_unresolved_batches',key)
            if pending and pending['payload_sha256']==digest(payload) and not (choice.get('task')=='visual_measure' and key in ' '.join(choice['field_errors'])):
                receipt=store.db.execute('SELECT status FROM stages WHERE job=? AND key=?',(job,key)).fetchone()
                if not receipt or receipt[0]!='succeeded':
                    unresolved_batches.append(pending)
                    continue
            try:
                response=model(key,'visual_measure',payload)
            except NeedsInput as error:
                if error.reason!='visual_manual_fields':raise
                pending=store.get(job,'visual_manual_fields','current') | {'payload_sha256':digest(payload)}
                frame_paths=tuple(f'frames.{i}.' for i in range(len(batch)))
                if not all(message.startswith(frame_paths) for message in pending['field_errors']):raise
                store.put(job,'visual_unresolved_batches',key,pending)
                unresolved_batches.append(pending)
                continue
            frames=response['frames']
            for sha,frame in zip(batch,frames,strict=True):
                result[sha] = (Layout.model_validate(frame['layout']).model_dump(),frame['source_copy'])
        return result
    hashes = list(dict.fromkeys(r['sha256'] for r in training))
    measured = measure([s for s in hashes if s not in previous_obs or s in remeasure])
    held_measurements = measure([r['sha256'] for r in held.values() if r['sha256'] not in old_ground and r['sha256'] not in previous_obs])
    # A reviewer may have completed an earlier batch while the worker measured the remaining images.
    for pending in unresolved_batches.copy():
        key=pending['stage']
        receipt=store.db.execute('SELECT status FROM stages WHERE job=? AND key=?',(job,key)).fetchone()
        if receipt and receipt[0]=='succeeded':
            target=held_measurements if pending['images'][0] in held_hashes else measured
            target.update(measure(pending['images']))
            unresolved_batches.remove(pending)
    if unresolved_batches:
        notice={'task':'visual_measure','batches':unresolved_batches,
                'field_errors':[f"{b['stage']} {error}" for b in unresolved_batches for error in b['field_errors']],
                'images':[sha for b in unresolved_batches for sha in b['images']]}
        store.put(job,'visual_manual_fields','current',notice)
        raise NeedsInput('visual_manual_fields',f'{len(unresolved_batches)} 个图组需人工补充，其他图组已完成测量')
    if store.get(job,'visual_manual_fields','current',{}).get('task')=='visual_measure':
        with store.transaction():
            store.db.execute("DELETE FROM records WHERE job=? AND kind='visual_manual_fields' AND key='current'",(job,))
    observations = {s:measured[s][0] if s in measured else previous_obs[s] for s in hashes}
    from .studio_measurement import studio_measurement
    corrections={}
    def checked_layout(sha, layout):
        updated,change=studio_measurement(layout,data['assets'][sha])
        if change:corrections[sha]=change
        return updated
    # A full distillation rechecks reused observations. Scoped edits own only newly measured frames.
    for sha in (measured if limited else hashes):
        observations[sha]=checked_layout(sha,observations[sha])
    if previous and repair_slots:
        if any(n not in repair_slots and bound_source(n) in remeasure and observations[bound_source(n)]!=previous_obs.get(bound_source(n)) for n,row in enumerate(sequence,1)):
            raise AgentError('keep_integrity：相同图像绑定了范围外的图位')
    banned = {v.strip() for _,phrases in measured.values() for v in phrases if v.strip()}
    if source:
        banned.update(old.get('excluded_copy',[]))
    ground = []
    copy_check=CopyCheck(copy_policy(banned,(p['brand'] for p in data['products'])))
    observations={sha:copy_check.portable_layout(layout) for sha,layout in observations.items()}
    for ident, row in held.items():
        category = products[ident]['category']
        measurement = old_ground.get(row['sha256']) or previous_obs.get(row['sha256']) or held_measurements[row['sha256']][0]
        if not limited or row['sha256'] in held_measurements:
            measurement=checked_layout(row['sha256'],measurement)
        measurement=copy_check.portable_layout(measurement)
        ground.append({'category':category,'purpose':measurement['purpose'],'sha256':row['sha256'],'layout':measurement})
    store.put(job,'visual_studio_measurements','current',{'version':1,'changes':corrections})
    idmap = {sha:f'obs-{i:03}' for i,sha in enumerate(observations,1)}
    support = defaultdict(set)
    for row in training:
        support[idmap[row['sha256']]].add(row['product_id'])
    numbers = {p:i for i,p in enumerate(products,1)}
    # Short evidence rows keep the synthesis input independent of album resolution.
    evidence = [{'id':idmap[sha], 'products':sorted(numbers[p] for p in support[idmap[sha]]),'role':layout['role'],
                 'subject':layout['subject'],'crop':layout.get('crop'),'light_kind':layout.get('light_kind'),'background_kind':layout.get('background_kind'),'views':layout.get('product_views',[]),
                 'purpose':layout['purpose'],'observed':layout['observed'],'inferred':layout['inferred']}
                for sha,layout in (observations | (normalized if limited else {}) | {s:observations[s] for s in measured}).items()]
    from .platforms.category_rules import apparel_family
    families = {apparel_family(c) or c for c in data['category_coverage']}
    if '羽绒服' in families:families.add('外套')
    missing = [c for c in ('外套','裤子','鞋','帽') if c not in families]
    sources = collection_sources(data,collection)
    exhausted=[]
    if store.get(job,'visual_reviewed_slot_rules','current'):
        raise AgentError('手工规则不能进入蒸馏流程，请从测量结果重新蒸馏')
    if rerule:
        measured_groups=require_measured_groups(store,job,evidence)
        inputs = {'prior':PRIOR,'instruction':task_instruction('visual_rules'),'evidence':evidence,
                  'categories':list(data['category_coverage']),'feedback_items':notes(plan,'rules')}
        rules=VisualRules.model_validate(model('principles-v4','visual_rules',inputs)).model_dump()
        if set(rules['categories'])!=set(data['category_coverage']):raise AgentError('品类锚点覆盖不足')
        principles = qualify_principles(rules,support)
        rules['principles'] = principles
    else:
        rules = json.loads(oldfiles.get('references/research/principles.json',oldfiles['references/principles.json']))
        rules.pop('support')
        principles = rules['principles']
        index = json.loads(oldfiles['references/rules.json'])
        portable,excluded,remaining = index['rules'],range(index['single_product_rules_excluded']),rounds
        receipts=old.get('rule_generation',{})
    modern=not limited or old.get('content_version')==7
    scene_planning=not limited or old.get('scene_planning_version')==1
    from .visual_scenes import correct_adaptation
    from .visual_briefs import (bind_slot, brief_evaluations, brief_materials, scene_brief_materials, observation_names,
                                preview, replace_observations, measured_scenes)
    slots, references, uses, reference_sources = [], [], Counter(), {}
    slot_payloads = {}
    overlays = {}
    used_hashes,product_uses = set(),Counter()
    if limited:
        for path, category_name in old['reference_categories'].items():
            if not any(path==f'references/images/slot-{n:02}.jpg' for n in repair_slots):
                uses[category_name] += 1
                used_hashes.add(old['reference_sources'][path])
    for n, row in enumerate(sequence,1):
        layout = observations[bound_source(n)]
        category = lambda r: products[r['product_id']]['category']
        rule_path = f'references/slots/slot-{n:02}.json'
        if limited and n not in repair_slots:
            slot = json.loads(oldfiles[rule_path])
            slot_payloads[n]=slot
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
            candidates = [r for r in training if r['sha256'] not in used_hashes and suitable(data['assets'][r['sha256']]['size'])
                          and all(observations[r['sha256']][k]==layout[k] for k in ('role','purpose'))]
        else:candidates = []
        if candidates:
            chosen = min(candidates,key=lambda r:(bool(previous_sources) and r['sha256']!=bound_source(n),uses[category(r)],product_uses[r['product_id']],r['sha256']!=row['sha256'],
                                                  -observations[r['sha256']]['subject']['height']))
            uses[category(chosen)] += 1
            used_hashes.add(chosen['sha256'])
            product_uses[chosen['product_id']] += 1
            reference = f'references/images/slot-{n:02}.jpg'
            atomic_write(root/reference,preview(data['assets'][chosen['sha256']]))
            reference_sources[reference] = chosen['sha256']
            references.append({'reference':reference,'category':category(chosen),'layout':observations[chosen['sha256']]})
        slot=bind_slot(n,row,reference,reference_sources,data,observations,idmap,rules['categories'],modern=modern,scene_planning=scene_planning)
        overlays[str(n)] = slot['layout']['labels']
        slot_payloads[n]=slot
        slots.append({'position':n,'purpose':layout['purpose'],'rule':rule_path})
    names=observation_names(data,observations,reference_sources) if modern else {}
    if rerule:
        portable, excluded, remaining, receipts = compile_rules(model,data,evidence,support,store,job,revision,rounds,copy_check,observations,sources,notes(plan,'rules'),exhausted.extend,measured=measured_groups,observation_aliases=names)
    inferred={} if not limited else (json.loads(oldfiles['references/research/inferred.json']) if 'references/research/inferred.json' in oldfiles else json.loads(oldfiles['references/categories.json'])['inferred'])
    requested=missing if rerule else scope['inferred']
    key_prefix='inference-v1'
    inferred.update(infer_categories(model,requested,portable,rounds,exhausted,notes(plan,'inferred/'),key_prefix=key_prefix))
    old_author = json.loads(oldfiles['references/research/author.json']) if limited and 'references/research/author.json' in oldfiles else None
    sections = [s for s in author_sections if not old_author or s in scope['sections']]
    previous_cards=old_author['cards'] if old_author else []
    selected_refs=[r for r in references if not old_author or r['reference'] in scope['cards']
                   or old.get('reference_sources',{}).get(r['reference'])!=reference_sources[r['reference']]
                   or r['reference'] not in {c['reference'] for c in previous_cards}
                   or reference_sources[r['reference']] in measured]
    for ref in selected_refs:
        if 'background_kind' not in ref['layout']:
            from .measurement_mapping import migrate
            if not normalized:normalized=migrate(previous_obs,old['skill_sha256'],store.root)
            ref['layout']=normalized[reference_sources[ref['reference']]]
    reference_measurements={ref:values for ref,values in (old.get('reference_measurements',{}) if limited else {}).items()
                            if ref in reference_sources and old['reference_sources'].get(ref)==reference_sources[ref]}
    if limited and historical:
        for r in selected_refs:
            if 'background_kind' not in observations[reference_sources[r['reference']]]:
                reference_measurements[r['reference']]={k:r['layout'][k] for k in ('purpose','crop','light_kind','background_kind')}
    cards=write_cards(model,references,selected_refs,previous_cards,copy_check,rounds,exhausted,notes(plan,'cards/'))
    covered=rules['categories']
    if modern:
        covered=json.loads(replace_observations(canonical(covered),names))
        for slot in slot_payloads.values():
            slot['observation']=replace_observations(slot['observation'],names)
            slot['categories']=covered
    pending_slots=[] if complete_evaluation else None
    slot_data, recipes = plan_albums(data,observations,portable,pending=pending_slots,slot_sources={n:s['source_sha256'] for n,s in slot_payloads.items()} if modern else None)
    by_position = {n:slot['recipe_ids'][0] for slot in slot_data[0]['slots'] for n in slot['positions']}
    recipe_rules = {r['id']:r['rule_ids'] for r in recipes}
    for row in slots:
        n=row['position']
        recipe_id=by_position[n]
        design_rules=[execution_rule(r,slot_payloads[n]['layout']) for r in portable if r['id'] in recipe_rules[recipe_id]]
        freeze_file(root/row['rule'],slot_payloads[n] | {'recipe_id':recipe_id,'design_rules':design_rules})
    blueprint = {'main_image_count':data['main_image_count'],'slots':slots}
    freeze_file(root/'references/blueprint.json',blueprint)
    freeze_file(root/'references/categories.json',{'covered':covered,'inferred':{} if modern else inferred})
    if modern:freeze_file(research/'inferred.json',inferred)
    freeze_file(root/'references/overlays.json',overlays)
    freeze_file(research/'observations.json',{sha:layout | {'categories':sorted({
        products[p]['category'] for p in support[idmap[sha]]})} for sha,layout in observations.items()})
    freeze_file(research/'holdout.json',ground)
    principles_index=rules | {'support':{k:sorted(numbers[p] for p in v) for k,v in support.items()}}
    if modern:
        freeze_file(research/'principles.json',principles_index)
        principles_index=json.loads(replace_observations(canonical(principles_index),names))
    freeze_file(root/'references/principles.json',principles_index)
    author_input={'brand':seed['brand'],'rules':rules,'portable_rules':portable,'sections':sections,'references':[],
                  'feedback_items':notes(plan,'sections/'),'instruction':task_instruction('visual_author')}
    if scene_planning:
        _,scene_stats,_=measured_scenes(data,observations,sources)
        if not old_author or '出图步骤' in sections:
            author_input['measured_scenes']=scene_stats
            author_input['instruction']+=(' 根据 measured_scenes 为每个实测场景输出可选 scene_adaptation 数组。'
                'scene 为场景名，suitable、unsuitable 为适合和不适合的中文商品特征短词数组，replacement 只选实测场景。'
                '店铺实际使用记录由程序填写。无法推断时省略此表。各位版式固定，背景和光线按商品逐位适配。')
    from .store_skill_quality import issue, rule_issues
    authored={k:v for k,v in (old_author or {}).items() if k!='cards'}
    if not old_author or sections or 'brand-style' in scope['sections']:
        prior_author=store.get(job,'visual_author_baseline','current')
        edit_fields=None
        if repaired_principles and not prior_author:
            baseline_key='skill-author-scenes-v1-0' if scene_planning else 'skill-author-v3-0'
            existing=store.db.execute("SELECT result FROM stages WHERE job=? AND key=? AND task='visual_author' AND status='succeeded'",(job,baseline_key)).fetchone()
            if existing:
                saved=VisualAuthor.model_validate_json(existing[0]).model_dump()
                raw_table=saved.pop('scene_adaptation',None)
                if scene_planning:saved['adaptation']=correct_adaptation(raw_table,scene_stats,copy_check)
                flagged=[k for k,v in [('brand_style',saved['brand_style']),*saved['sections'].items()] if copy_check.matches(v)]
                prior_author={'author':saved,'fields':flagged}
        if prior_author and (choice or repaired_principles):
            authored=prior_author['author']
            edit_fields=prior_author['fields']
        for attempt in range(min(remaining,2)+1):
            if edit_fields==[]:break
            if edit_fields is not None:
                author_input=author_input | {'sections':[k for k in edit_fields if k!='brand_style'],
                    'previous_fields':{k:authored['brand_style'] if k=='brand_style' else authored['sections'][k] for k in edit_fields},
                    'instruction':task_instruction('visual_author')+' 仅定向修正给出的字段，保留场景和商品号。'}
            key=f'skill-author-v3-{attempt}' if not scene_planning else f'skill-author-scenes-v1-{attempt}'
            if choice:key+='-repair-'+choice['wait_hash'][:12]
            if repaired_principles:key+='-principles-'+digest(rules)[:16]
            response=VisualAuthor.model_validate(model(key,'visual_author',author_input))
            proposed={'is_mock':response.is_mock,'sections':(old_author or {}).get('sections',{}) |
                      {k:v for k,v in response.sections.items() if k in sections},
                      'brand_style':response.brand_style if not old_author or 'brand-style' in scope['sections'] else old_author['brand_style']}
            if scene_planning:
                proposed['adaptation']=(correct_adaptation(response.scene_adaptation,scene_stats,copy_check)
                                        if 'measured_scenes' in author_input else old_author['adaptation'])
            preservation=[]
            if edit_fields is None:authored=proposed
            else:
                for key in edit_fields:
                    updated=response.brand_style if key=='brand_style' else response.sections.get(key,'')
                    baseline=prior_author['author'] if prior_author else authored
                    before=baseline['brand_style'] if key=='brand_style' else baseline['sections'][key]
                    try:preserve_field(before,updated)
                    except ValueError as exc:
                        preservation.append(issue('content_retention',key+' '+str(exc)))
                        continue
                    if key=='brand_style':authored[key]=updated
                    else:authored['sections'][key]=updated
            problems=preservation+claims(authored | {'cards':[]})
            if set(authored['sections'])!=set(author_sections):
                problems.append(issue('author_sections','补齐章节 '+'、'.join(set(author_sections)-authored['sections'].keys())))
            prose='\n'.join([authored['brand_style'],*authored['sections'].values()])
            problems+=rule_issues([{'id':'author','instruction':prose}],sources)
            rejected=[]
            for field,value in [('brand_style',authored['brand_style']),*authored['sections'].items()]:
                if hits:=copy_check.matches(value):
                    problems.append(issue('source_copy',field+' 删除命中词「'+'、'.join(hits)+'」，改写为可见效果'))
                    rejected.append(field)
            if sum(len(v.splitlines()) for v in authored['sections'].values())>45 or sum(len(v.encode()) for v in authored['sections'].values())>4000:
                problems.append(issue('entry_length','请将章节压缩为一小段操作说明'))
            if not problems:
                store.put(job,'visual_author_baseline','current',{'author':authored,'fields':[]})
                break
            if rejected or preservation:
                edit_fields=list(dict.fromkeys(rejected+[p['message'].split(' ')[0] for p in preservation]))
                store.put(job,'visual_author_baseline','current',{'author':authored,'fields':edit_fields})
            if attempt==min(remaining,2) and edit_fields is not None:
                notice={'stage':'author','task':'visual_author','field_errors':[p['message'] for p in problems],
                        'copy_hits':sorted({term for k in rejected for term in copy_check.matches(authored.get(k) or authored['sections'].get(k,''))}),
                        'images':[],'attempt':choice.get('wait_hash','')}
                store.put(job,'visual_manual_fields','current',notice)
                raise NeedsInput('visual_manual_fields','写作字段仍需定向修正，请选择处理方式。')
            if attempt==min(remaining,2):
                exhausted.extend(problems)
                for field in rejected:
                    if field=='brand_style':authored[field]='需人工补充'
                    else:authored['sections'][field]='需人工补充'
            else:author_input=author_input | {'feedback_items':problems}
    if scene_planning:
        adaptation=authored.get('adaptation') or correct_adaptation(None,scene_stats,copy_check)
        if limited and repair_slots and adaptation['rows']:
            raw=[row | {'scene':name} for name,row in adaptation['rows'].items()]
            corrected=correct_adaptation(raw,scene_stats,copy_check)
            if corrected['rows']!=adaptation['rows']:
                adaptation=corrected
        authored['adaptation']=adaptation
    author=authored | {'cards':cards}
    freeze_file(research/'author.json',author)
    atomic_write(root/'references/brand-style.md',(author['brand_style']+'\n'+'\n'.join(
        [p['prior_delta']+' · '+p['rule']+'。证据 '+', '.join(p['evidence'])+'。'+p['transfer']+' '+p['distinctive']+' '+p['exception'] for p in principles]+rules['heuristics']+rules['misreadings']+rules['boundaries'])).encode())
    case_categories = {r['reference']:r['category'] for r in references}
    from .visual_writing import render_cases
    atomic_write(root/'references/casebook.md',render_cases(cards,case_categories,slot_payloads))
    meta = {'brand':seed['brand'],'main_image_count':data['main_image_count'],'categories_covered':list(rules['categories']),
            'categories_inferred':list(inferred),'revision':revision,'skill_version':'pending'}
    shop = sources[seed['id']].get('shop') or seed['brand']
    meta.update(blind_sample=sample_status(ground),untested_categories=sorted(set(data['category_coverage'])-{r['category'] for r in ground}))
    meta.update(renderer_version=VERSION,measured_conditions_version=1,display_name=shop+'美工 Skill',source_shop=shop,is_mock=rules['is_mock'])
    if not limited or old.get('studio_measurement_version')==1:meta['studio_measurement_version']=1
    if rerule or any(isinstance(r.get('conditions',{}).get('light'),dict) for r in portable if r.get('conditions')):meta['condition_schema']=2
    fields = {'name':name,'metadata':meta}
    from .codex_skill import naming_evidence
    naming_sources = {ident:s for ident,s in sources.items() if s.get('title')}
    resources,_ = render_store_skill({'reference_index':list(products.values()),'is_mock':rules['is_mock']},
        numbers,portable,recipes,excluded,naming_evidence(naming_sources,numbers),[],fields,slot_data=slot_data)
    draft = {'profile':'visual','rule_generation':receipts,'fields':fields,'files':resources,'author':author,'blueprint':blueprint,
             'slots':{str(row['position']):json.loads((root/row['rule']).read_bytes()) for row in slots}}
    if modern:
        if scene_planning:
            meta['scene_planning_version']=1
            resources.update(scene_brief_materials(data,observations,slot_payloads,sources,reference_sources,author['adaptation']))
            draft['adaptation']=author['adaptation']
        else:
            briefs,table=brief_materials(data,observations,slot_payloads,sources,reference_sources)
            resources.update(briefs)
            draft['scene_table']=table
        resources['evals/evals.json']=brief_evaluations(slot_payloads,scene_planning=scene_planning)
        meta.pop('categories_inferred',None)
        meta['content_version']=7
        resources['references/uncertainty.md']+=inference_section(inferred)
    resources = assemble(draft)
    if modern:
        for path in ['SKILL.md','references/brand-style.md','references/casebook.md']:
            blob=resources.get(path) or (root/path).read_bytes()
            resources[path]=replace_observations(blob.decode(),names).encode()
    if limited and historical:
        # Historical prose and layouts outside the requested scope belong to the parent version.
        import re
        before=oldfiles['SKILL.md'].decode()
        if not repair_slots:
            table=re.search(r'^## 主图位清单\n.*?(?=^## |\Z)',before,re.M|re.S)
            if table:
                updated=re.sub(r'^## 主图位清单\n.*?(?=^## |\Z)',lambda _:table[0],
                               resources['SKILL.md'].decode(),flags=re.M|re.S)
                resources['SKILL.md']=updated.encode()
        if not selected_refs and old_author:
            atomic_write(root/'references/casebook.md',oldfiles['references/casebook.md'])
    for path,blob in resources.items():
        atomic_write(root/path,blob)
    version = skill_version(package_files(root))
    meta['skill_version'] = version
    atomic_write(root/'SKILL.md',store_entry(fields,resources['SKILL.md'].decode().split('---\n',2)[2]))
    files = package_files(root)
    text = '\n'.join(value.decode() for path,value in files.items() if path.endswith(('.md','.json')))
    if matches:=copy_check.matches(text):
        exhausted.append(issue('source_copy','需人工补充：删除命中词「'+'、'.join(matches)+'」，改写为画面可见效果'))
        # Do not publish or expose rejected seller prose as an executable candidate.
        fields={'stage':'handoff','task':'source_copy','field_errors':[exhausted[-1]['message']],'images':[]}
        store.put(job,'visual_manual_fields','current',fields)
        raise NeedsInput('visual_manual_fields',exhausted[-1]['message'])
    if limited:keep_integrity(oldfiles,files,scope)
    fields,_ = validate_skill(files,name)
    try:
        quality = check_standard(files,data,fields,sources,[r['sha256'] for r in ground],pending_slots=pending_slots or (),reference_sources=reference_sources)
    except AgentError as exc:
        quality={'errors':1,'issues':[issue('standard',str(exc))]}
    store.put(job,'store_skill_lint','handoff',quality)
    creator_validate(root)
    if exhausted:store.put(job,'store_skill_lint',str(revision),{'errors':len(exhausted),'issues':exhausted})
    hashes = inventory(files)
    receipt=freeze_file(directory/'distill-handoff.json',{'distill_job':job,'content_version':7 if modern else 0,'root':str(root),'files':hashes,'skill_sha256':version,'rule_generation':receipts,
        **({'scene_planning_version':1} if scene_planning else {}),
        **({'studio_measurement_version':1} if meta.get('studio_measurement_version') else {}),
        'generation_job':job if rerule else old.get('generation_job'),
        **({'pending_slots':pending_slots} if pending_slots else {}),
        'collection_sha256':data['collection_sha256'],'layout_version':1 if limited and historical else 2,'standard':quality,'exhausted_issues':exhausted,'blind_sample':sample_status(ground),'revision':revision,'slots':slots[:data['main_image_count']],
        **({'reference_measurements':reference_measurements} if reference_measurements else {}),
        'excluded_copy':sorted(banned),'copy_policy':copy_check.definition,'reference_sources':reference_sources,'reference_categories':{r['reference']:r['category'] for r in references},'holdout':[r['sha256'] for r in ground]})
    completed_wait(store,job,previous_wait)
    return receipt
