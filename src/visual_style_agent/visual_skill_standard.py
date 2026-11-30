"""Compile the portable workbench Skill from cross-product rules and measured albums."""
from collections import Counter, defaultdict
import json
from statistics import median

from .domain import AgentError, NeedsInput, ObservedRule, VisualStyleRules
from .storage import digest
from .visual_conditions import apply_conditions, generation_receipts, require_measured_groups
from .pipeline_collection import album_sequence
from .skills import validate_style
from .store_skill_quality import DIMENSIONS, issue, lint_store_skill, prepare_style, rule_issues
from .store_skill_slots import ROLE_LABELS, wireframe, wireframe_path

VERSION = 3
RULE_INSTRUCTION = (
    '从训练观察中提炼15–25条可复用视觉规则，每个维度至少两条。每条指定 topic、'
    '适用图位slot_role（通用时留空）、必要条件、type=visual_style和scope；仅引用提供的观察ID作为evidence。'
    '同一主题与条件跨维度合并。区间写入具名params并在正文写同值。'
    '为每条可迁移规则引用至少两件商品的实际图像证据。单款特征明确限定，证据不足请标明。'
    '输出前按不同商品号去重计数：layout、lighting、product、detail、outfit 各需两条有两件商品支持的规则。'
    'outfit 核对上身图中人物与服装的搭配、姿态或配饰关系；两条分别描述独立且可观察的做法。'
    '逐个核对本批真实图位的适用规则。跨图位通用的构图或光影规则将 slot_role 设为 null。'
    '同图位、同条件、同主题只保留一个 ID，不另写同义版本。'
    '仅描述成片效果，排除拍摄操作、来源商品标识、货号、标题、卖点和具体SKU颜色组合。'
)


def project_rules(rules, products):
    exported, excluded = [], []
    index = {p['id']:(i,p['category']) for i,p in enumerate(products,1)}
    for rule in rules:
        refs = sorted({index[ident] for ident in rule['evidence']})
        if len(refs)<2 or rule.get('type')!='visual_style':
            excluded.append(rule['id'])
            continue
        counts = Counter(category for _,category in refs)
        general = rule['layer']=='brand_visual' and len(counts)>1 and rule.get('scope')=='general'
        categories = sorted(counts if general else (k for k,n in counts.items() if n>=2))
        layer = 'general' if general else 'shared' if len(categories)>1 else 'category'
        exported.append(rule | {'layer':layer,'categories':categories,'evidence':[i for i,_ in refs],
                                'certainty':'确定' if categories else '不确定'})
    return exported, excluded


def coverage_issues(rules, evidence=()):
    counts = Counter(r['dimension'] for r in rules if r['certainty']=='确定')
    problems = []
    if sum(counts.values())<15:
        problems.append(issue('rule_count',f'当前 {sum(counts.values())} 条确定规则，按跨商品证据补足至 15 条'))
    if len(rules)>25:
        groups=defaultdict(list)
        for rule in rules:groups[rule.get('topic'),rule.get('slot_role')].append(rule['id'])
        candidates=[ids for ids in groups.values() if len(ids)>1]
        problems.append(issue('rule_count',f'当前 {len(rules)} 条，上限 25；按主题和图位核对合并候选组 '
                              +json.dumps(candidates,ensure_ascii=False)+'。每组合并兼容条件，保留证据并集。'))
    for dim in DIMENSIONS:
        if counts[dim]<2:
            problems.append(issue('dimension_coverage',dim+' 至少需要两条多商品视觉规则'))
    conditions = defaultdict(lambda:defaultdict(set))
    for row in evidence:
        for field in ('light_kind','background_kind'):
            if row.get(field):conditions[row['role'],field][row[field]].update(row['products'])
    repairs=defaultdict(list)
    for (role,field),values in sorted(conditions.items()):
        supported = {v for v,products in values.items() if len(products)>=2}
        if len(supported)<2:continue
        applicable = [r for r in rules if r['certainty']=='确定' and r.get('slot_role') in (None,role)]
        selected = [r for r in applicable if r.get('measured_role')==role or (r['dimension']=='lighting' if field=='light_kind' else r.get('topic')=='background')]
        dim='light' if field=='light_kind' else 'background'
        def keys(rule):
            branches=rule.get('conditions') or {}
            return branches.get(dim,{}) if {'light','background'} & branches.keys() else branches
        best=max(selected,key=lambda r:(len(supported.intersection(keys(r))),r.get('slot_role') is None),default=None)
        missing=sorted(supported-set(keys(best or {})))
        if missing:
            fallback=[r for r in applicable if r['dimension'] in ('lighting','layout','product')]
            candidate=best or max(fallback,key=lambda r:('背景' in r.get('instruction',''),r.get('slot_role') is None),default=None)
            ident=candidate['id'] if candidate else None
            repairs[(ident,field,bool(best))].append(role+' 缺少 '+'、'.join(missing))
    by_rule=defaultdict(list)
    for (ident,field,matched),rows in repairs.items():
        classify='' if matched else ('，设置 topic=background' if field=='background_kind' else '，设置 dimension=lighting')
        by_rule[ident].append(field+'（'+'；'.join(rows)+'）'+classify)
    for ident,requirements in by_rule.items():
        target='规则 '+ident if ident else '可适用于该角色的主规则'
        problems.append(issue('conditional_dimension','在'+target+'的 conditions 一次补齐 '+'；'.join(requirements)
                              +'。保留已有分支，不新增规则。',[ident] if ident else []))
    return problems


def reviewed_slot_rules(review, style, evidence, support, products):
    """Reconstruct a historical review for audit only; the compiler rejects this input."""
    if review['style_sha256']!=digest(style) or review['evidence_sha256']!=digest(evidence):
        raise NeedsInput('store_skill_quality','补充规则的训练观察或父规则已变化')
    roles = {r['id']:r['role'] for r in evidence}
    projected,_ = project_rules(style['rules'],products)
    covered = {r.get('slot_role') for r in projected if r['certainty']=='确定'}
    additions = []
    for raw in review['rules']:
        rule = ObservedRule.model_validate(raw).model_dump()
        role = rule.get('slot_role')
        if (not role or role in covered or None in covered or rule.get('type')!='visual_style'
                or any(roles.get(ref)!=role for ref in rule['evidence'])):
            raise NeedsInput('store_skill_quality','补充规则与缺失图位或训练证据不符')
        rule['evidence'] = sorted(set().union(*(support[ref] for ref in rule['evidence'])))
        used = {r['id'] for r in style['rules']+additions}
        number = len(used)+1
        while f'r{number:02d}' in used:number+=1
        rule['id'] = f'r{number:02d}'
        selected,_ = project_rules([rule],products)
        if not selected or selected[0]['certainty']!='确定':
            raise NeedsInput('store_skill_quality','补充规则缺少同品类跨商品的证据')
        additions.append(rule)
        covered.add(role)
    return style['rules']+additions


def compile_rules(model, data, evidence, support, store, job, revision, rounds, copy_check, observations, sources, feedback=(), on_exhausted=None, *, measured=None, observation_aliases=None):
    from .visual_distill import task_instruction
    if measured is None:measured=require_measured_groups(store,job,evidence)
    inputs={
        'instruction':task_instruction('visual_style_rules')+' '+RULE_INSTRUCTION,'evidence':evidence,'feedback_items':feedback,
        'observed_roles':sorted({r['role'] for r in evidence}),
        'products':[{'number':i,'category':p['category']} for i,p in enumerate(data['products'],1)]}
    rework=store.get(job,'visual_rule_revision','current',{})
    if rework:inputs['previous_quality_feedback']=rework['rule_feedback']
    response = VisualStyleRules.model_validate(model('portable-rules-v3','visual_style_rules',inputs)).model_dump()
    model_hash=digest(response)
    products = data['products']
    for n,rule in enumerate(response['rules'],1):
        rule.pop('conditions',None)
        rule['id']=f'r{n:02d}'
        if not set(rule['evidence'])<=support.keys():
            raise NeedsInput('store_skill_quality','规则引用未知观察 '+rule['id'])
        rule['evidence'] = sorted(set().union(*(support[i] for i in rule['evidence'])))
    rules = response['rules']
    style = validate_style(response | {
        'support_products':[p['id'] for p in products],
        'missing_dimensions':sorted(set(DIMENSIONS)-{r['dimension'] for r in rules}),
        'missing_layers':sorted({'brand_visual','category','task_recipe'}-{r['layer'] for r in rules}),
        'validation_status':'mock_only' if response['is_mock'] else 'unvalidated'},products)
    def inspect(candidate):
        projected,_ = project_rules(candidate,products)
        projected,_=apply_conditions(projected,evidence,products,measured=measured)
        result = coverage_issues(projected)
        if not result and all(r.get('topic') for r in projected):
            try:
                plan_albums(data,observations,projected)
            except NeedsInput as exc:
                result.append(issue('slot_binding',str(exc)))
        for rule in candidate:
            if not rule.get('scope') or not rule.get('type'):
                result.append(issue('missing_scope','明确规则的适用范围和类型',[rule['id']]))
            text = ' '.join([rule['instruction'],rule.get('condition') or '',*(rule.get('conditions') or {}).values(),*rule['exceptions']])
            if matches:=copy_check.matches(text):
                result.append(issue('source_copy','删除命中词，改写为画面可见效果 '+json.dumps(matches,ensure_ascii=False),[rule['id']]))
        return result
    def patch(key, task, payload):
        payload=payload | {'instruction':task_instruction('patch_style')}
        if any(f.get('code') in ('dimension_coverage','slot_binding') or '补足至 15 条' in f['text'] for f in payload['feedback_items']):
            payload=payload | {'training_observations':[{'id':r['id'],'products':sorted(support[r['id']]),
                'role':r['role'],'observed':r['observed']} for r in evidence],
                'evidence_instruction':'仅用已有训练证据；补足缺少的维度和图位。新增规则的 evidence 使用支持它的不同商品 ID。'
                    '若多图位共享一条实测规律，保留一个规则并按证据扩展适用条件。不可虚构证据。'}
        return model('visual-standard-'+key,task,payload)
    style, records = prepare_style(store,job,style,products,patch,revision,rounds,
                             sources=sources,inspect_export=inspect,on_exhausted=on_exhausted,merge_similar=True)
    exported,excluded = project_rules(style['rules'],products)
    if observation_aliases:
        from .storage import canonical
        from .visual_briefs import replace_observations
        exported=json.loads(replace_observations(canonical(exported),observation_aliases))
    exported,_=apply_conditions(exported,evidence,products,measured=measured)
    source_key='portable-rules-v3'
    for key,raw in store.db.execute("SELECT key,result FROM stages WHERE job=? AND task='visual_style_rules' AND status='succeeded' ORDER BY rowid DESC",(job,)):
        if digest(json.loads(raw))==model_hash:
            source_key=key
            break
    step=f'visual_style_rules/{job}/{source_key}/{model_hash}'
    receipts=generation_receipts(exported,step)
    measured_hash=digest(evidence)
    for rule in exported:
        if rule.get('measured_role'):
            receipts[rule['id']].update(condition_generator='measured_conditions_v1',training_sha256=measured_hash)
    if records:
        for r in receipts.values():r['patches']=[rec['receipt']['output_sha256'] for rec in records if 'receipt' in rec]
    store.put(job,'visual_rule_generation',digest(receipts),receipts)
    remaining = rounds - sum(r['stage'].startswith('autofix-') for r in records)
    return exported,excluded,remaining,receipts


def plan_albums(data, observations, rules, *, pending=None, slot_sources=None):
    """Summarize ordered training occurrences. Held-out images are absent from observations."""
    samples = defaultdict(lambda: defaultdict(list))
    examples, albums, positions = {}, [], defaultdict(list)
    for number, product in enumerate(data['products'],1):
        rows = [r for r in data['occurrences'] if r['product_id']==product['id'] and r['region'] in ('main','detail')]
        roles, sections, withheld = [], [], []
        last = None
        for pos,row in enumerate(rows,1):
            layout = observations.get(row['sha256'])
            if layout is None:
                roles.append('withheld')
                withheld.append(pos)
                last = None
                continue
            key = (row['region'],layout['role'],tuple(sorted(set(layout.get('product_views',[])))))
            samples[key][number].append(pos/len(rows))
            if key not in examples:
                examples[key] = layout
            if number==1:
                bound=observations[slot_sources[pos]] if slot_sources else layout
                slot_key=(row['region'],bound['role'],tuple(sorted(set(bound.get('product_views',[])))))
                positions[slot_key].append(pos)
                if slot_key!=key:
                    examples.setdefault(slot_key,bound)
                    samples[slot_key]
            roles.append(layout['role'])
            if key!=last:
                sections.append([])
            sections[-1].append(layout['role'])
            last = key
        albums.append({'product':number,'roles':roles,'sections':sections,'withheld_positions':withheld})
    slots, recipes, files, missing = [], [], {}, []
    def order(key):
        return key[0]!='main',median([values[0] for values in samples[key].values()] or [1]),key
    for i,key in enumerate(sorted(samples,key=order),1):
        region,role,views = key
        ident = '-'.join((region,role,*views))
        layout = examples[key]
        frame = wireframe_path(ident)
        files[frame] = wireframe({'garments':[layout['subject']],'models':layout['people'],'labels':layout['labels']})
        supported = sorted(samples[key])
        categories = {data['products'][n-1]['category'] for n in supported}
        applicable = [r for r in rules if r['certainty']=='确定' and
                      r.get('slot_role') in (role,None) and categories.intersection(r['categories'])]
        if not applicable:
            if pending is None or positions.get(key):
                missing.append(ident)
                continue
            pending.append(ident)
        recipe = {'id':'recipe-'+ident,'rule_ids':[r['id'] for r in applicable],'wireframe':frame,
                  'layout':{k:v for k,v in layout.items() if k not in ('observed','inferred','categories')},
                  'intent':layout['inferred']}
        if slot_sources:
            from .visual_briefs import visible_layout
            recipe['layout']=visible_layout(layout)
            del recipe['intent']
        recipes.append(recipe)
        counts = [len(samples[key].get(n,[])) for n in range(1,len(albums)+1)]
        slots.append({'id':ident,'role':role,'title':ROLE_LABELS[role],'section':'主图' if region=='main' else '详情',
                      'order':i,'count_range':[min(counts),max(counts)],'required_views':list(views),
                      'confirm_view':not views and role!='information','wireframe':frame,'recipe_ids':[recipe['id']],
                      'rule_topics':sorted({r['topic'] for r in applicable}),'support':supported,
                      'certainty':'确定' if applicable and len(supported)>=2 else '不确定','positions':positions[key],
                      **({'requires_rule_review':True} if not applicable else {})})
    if missing:raise NeedsInput('store_skill_quality','、'.join(missing)+' 图位缺少有证据且适用的规则')
    return ({'slots':slots,'count_basis':'已核实的训练图位，留出位置仅记录于图册索引'}, albums, files), recipes


def execution_rule(rule, layout=None):
    parts = [rule['instruction']]
    if rule['layer']!='general':parts.append('适用品类：'+'、'.join(rule['categories']))
    if rule.get('condition'):parts.append('条件：'+rule['condition'])
    from .store_skill_render import branch_items, condition_lines
    if layout is not None and rule.get('measured_role'):
        active={layout.get('background_kind'),layout.get('light_kind')}
        branches={k:v for k,v in branch_items(rule) if k in active}
        if branches:parts.append('本图位以实测分支为准')
        parts.extend(condition_lines(rule | {'conditions':branches}))
    else:parts.extend(condition_lines(rule))
    if rule['exceptions']:parts.append('例外：'+'、'.join(rule['exceptions']))
    return '；'.join(parts)


def check_standard(files, data, fields, sources, sealed=None, *, pending_slots=(), reading_findings=None, reference_sources=None):
    """Recompute slot bindings, sample counts and geometry from packaged observations."""
    if fields['metadata'].get('renderer_version')!=VERSION:
        raise AgentError('蒸馏 Skill 需按当前工作台标准重新生成')
    try:
        index = json.loads(files['references/rules.json'])
        rules = index['rules']
        if len({r['id'] for r in rules})!=len(rules):
            raise AgentError('蒸馏规则 ID 重复')
        # Revalidate typed topics, intervals and product evidence after deserialization.
        from .domain import Rule
        for r in rules:
            numbers = r['evidence']
            if (len(set(numbers))<2 or len(numbers)!=len(set(numbers)) or any(type(n)!=int or
                    not 1<=n<=len(data['products']) for n in numbers)):
                raise AgentError('规则缺少有效的跨商品证据')
            categories = Counter(data['products'][n-1]['category'] for n in numbers)
            applicable = sorted(categories if r['layer']=='general' else (c for c,n in categories.items() if n>=2))
            if (r['type']!='visual_style' or r['scope'] not in ('general','product_specific')
                    or r['layer'] not in ('general','shared','category') or applicable!=r['categories']
                    or r['layer']=='shared' and len(applicable)<2 or r['layer']=='category' and len(applicable)>1
                    or r['layer']=='general' and (len(applicable)<2 or r['scope']!='general')
                    or r['certainty']!=('确定' if applicable else '不确定')):
                raise AgentError('规则适用品类或确定程度与证据不一致')
            from .store_skill_render import branch_items
            Rule.model_validate({k:v for k,v in r.items() if k not in ('categories','certainty','measured_role')} |
                                {'conditions':dict(branch_items(r)),'layer':'brand_visual','evidence':[str(n) for n in numbers]})
        from .store_skill_quality import rule_groups
        if rule_groups(rules,similar=True):raise AgentError('同图位同主题仍有重复规则，请重新合并。')
        issues = lint_store_skill(files,rules,sources,require_topics=True) + coverage_issues(rules)
        warnings = [e for e in issues if e['level']=='warning']
        issues = [e for e in issues if e['level']=='error' or e['code'] in
                  ('slot_binding','unused_wireframe','reading_size','rule_count')]
        if len(files['SKILL.md'].splitlines())>150:
            issues.append(issue('entry_length','SKILL.md 超过 150 行'))
        if any(not blob.strip() for blob in files.values()):
            issues.append(issue('empty_file','Skill 存在空文件'))
        # Inspect human-facing strings, avoiding machine coordinates, hashes and sample aliases.
        prose = []
        def visit(value):
            if isinstance(value,str):
                prose.append(value)
            elif isinstance(value,list):
                for child in value:visit(child)
            elif isinstance(value,dict):
                for child in value.values():visit(child)
        for path,blob in files.items():
            if path.endswith('.md') and path!='FIDELITY.md':
                prose.append(blob.decode())
            elif path.endswith('.json'):
                visit(json.loads(blob))
        issues.extend(rule_issues([{'id':'Skill','instruction':'\n'.join(prose)}],sources))
        if reading_findings is not None:
            reading_findings.extend(i for i in issues if i['code']=='reading_size')
            issues=[i for i in issues if i['code']!='reading_size']
        if issues:
            raise AgentError('；'.join(e['message'] for e in issues))
        observations = json.loads(files['references/research/observations.json'])
        from .visual_distill import partition
        held = set(sealed) if sealed is not None else {row['sha256'] for row in partition(data).values()}
        if set(observations)!={r['sha256'] for r in data['occurrences']}-held:
            raise AgentError('训练观察与冻结图册或留出集不符')
        if fields['metadata'].get('studio_measurement_version')==1:
            from .studio_measurement import studio_measurement
            for sha,layout in observations.items():
                _,change=studio_measurement(layout,data['assets'][sha])
                if change:raise AgentError('棚拍背景或人物裁切与原图像素不符 '+sha)
        if fields['metadata'].get('measured_conditions_version')==1:
            support=defaultdict(set)
            for occurrence in data['occurrences']:
                support[occurrence['sha256']].add(occurrence['product_id'])
            nums={p['id']:i for i,p in enumerate(data['products'],1)}
            measured=[layout | {'id':sha,'products':sorted(nums[p] for p in support[sha])}
                      for sha,layout in observations.items()]
            base=[{k:v for k,v in r.items() if k not in ('conditions','measured_role')} for r in rules
                  if not r['id'].startswith('measured-')]
            expected_rules,manual=apply_conditions(base,measured,data['products'],legacy=fields['metadata'].get('condition_schema')!=2 and not fields['metadata'].get('content_version'))
            if manual or expected_rules!=rules:
                raise AgentError('规则条件与训练测量重新计算的结果不符')
        pending=[] if pending_slots else None
        rows = json.loads(files['references/blueprint.json'])['slots']
        payloads={r['position']:json.loads(files[r['rule']]) for r in rows}
        modern=fields['metadata'].get('content_version')==7
        sequence=album_sequence(data)
        ref_map=reference_sources if reference_sources is not None else {s['reference']:s.get('source_sha256') for s in payloads.values() if s['reference']}
        slot_sources={n:ref_map[s['reference']] if s['reference'] else sequence[n-1]['sha256'] for n,s in payloads.items()} if modern else None
        (expected, albums, frames), recipes = plan_albums(data,observations,rules,pending=pending,slot_sources=slot_sources)
        if sorted(pending or [])!=sorted(pending_slots):
            raise AgentError('待补规则图位与训练证据不一致')
        if (expected!=json.loads(files['references/slots.json']) or recipes!=index['recipes'] or
                albums!=json.loads(files['references/evidence/albums.json']) or any(files.get(k)!=v for k,v in frames.items())):
            raise AgentError('图位、配方或线框与采集图序和实测证据不一致')
        # The human instructions must represent the same rules and positions as the machine indexes.
        from .codex_skill import naming_evidence
        from .store_skill_render import render_store_skill
        numbers = {p['id']:i for i,p in enumerate(data['products'],1)}
        naming = naming_evidence({i:s for i,s in sources.items() if s.get('title')},numbers)
        expected_docs,_ = render_store_skill({'reference_index':data['products'],'is_mock':index['is_mock']},
            numbers,rules,recipes,range(index['single_product_rules_excluded']),naming,[],{'name':fields['name'],
            'metadata':dict(fields['metadata'])},slot_data=(expected,albums,frames.copy()))
        if modern:
            from .visual_briefs import brief_evaluations,brief_materials,scene_brief_materials,preview,visible_layout,observation_names
            from .visual_distill import inference_section
            categories=json.loads(files['references/categories.json'])
            covered=fields['metadata']['categories_covered']
            boundary='已采集品类：'+'、'.join(covered)+'。推测品类见 references/uncertainty.md，出图前需人工确认。'
            if (categories['inferred']!={} or set(categories['covered'])!=set(covered)
                    or set(covered)!=set(data['category_coverage']) or boundary not in files['SKILL.md'].decode()):
                raise AgentError('采集品类与边界不一致，推测品类应只列入不确定项。')
            planning=fields['metadata'].get('scene_planning_version')==1
            expected_docs['evals/evals.json']=brief_evaluations(payloads,scene_planning=planning)
            expected_docs['references/uncertainty.md']+=inference_section(json.loads(files['references/research/inferred.json']))
            entry=files['SKILL.md'].decode()
            if planning:
                from .visual_scenes import drawing_steps, SCENE_REFERENCE
                adaptation=json.loads(files['references/research/author.json'])['adaptation']
                expected_briefs=scene_brief_materials(data,observations,payloads,sources,ref_map,adaptation)
                expected_docs[SCENE_REFERENCE]=expected_briefs.pop(SCENE_REFERENCE)
                steps=drawing_steps(payloads,adaptation)
            else:
                expected_briefs,steps=brief_materials(data,observations,payloads,sources,ref_map)
            if ({p:v for p,v in files.items() if p.startswith('references/briefs/')}!=expected_briefs or
                    '## 出图步骤\n\n'+steps not in entry):
                raise AgentError('出图单或场景选择表与实测图位不一致')
            if any(files.get(path)!=preview(data['assets'][sha]) for path,sha in ref_map.items()):
                raise AgentError('图位参考图像与来源不一致')
            aliases=observation_names(data,observations,ref_map)
            ordered=dict.fromkeys(r['sha256'] for r in data['occurrences'] if r['sha256'] in observations)
            aliases={sha:aliases[f'obs-{i:03}'] for i,sha in enumerate(ordered,1)}
        if any(files.get(k)!=v for k,v in expected_docs.items() if k!='SKILL.md'):
            raise AgentError('可读规则文档与图位或规则索引不一致')
        rows = json.loads(files['references/blueprint.json'])['slots']
        bound = sorted(n for s in expected['slots'] for n in s['positions'])
        if bound!=list(range(1,len(rows)+1)):
            raise AgentError('实测图位未全部绑定配方')
        sequence = album_sequence(data)
        indexed = {r['id']:r for r in rules}
        for slot,recipe in zip(expected['slots'],recipes,strict=True):
            for n in slot['positions']:
                step = json.loads(files[rows[n-1]['rule']])
                sha = slot_sources[n] if modern else sequence[n-1]['sha256']
                if modern and (step['source_sha256']!=sha or step['observation']!=aliases[sha]):
                    raise AgentError(f'第 {n} 位描述与参考图来源不符')
                measured = {k:v for k,v in observations[sha].items() if k!='categories'}
                if modern:measured=visible_layout(measured)
                if step['layout']!=measured or step['canvas_ratio']!=data['assets'][sha]['size']:
                    raise AgentError(f'第 {n} 位布局与对应的采集观察不一致')
                if step.get('recipe_id')!=recipe['id'] or step['design_rules']!=[execution_rule(indexed[i],measured) for i in recipe['rule_ids']]:
                    raise AgentError(f'第 {n} 位执行规则与配方不一致')
        return {'renderer_version':VERSION,'rule_count':len(rules),'dimensions':dict(Counter(r['dimension'] for r in rules)),
                'slot_groups':len(frames),'bound_positions':len(bound),'errors':0,'warnings':warnings}
    except (TypeError,KeyError,IndexError,ValueError,NeedsInput) as exc:
        raise AgentError('蒸馏 Skill 标准索引不完整 '+str(exc)) from exc
