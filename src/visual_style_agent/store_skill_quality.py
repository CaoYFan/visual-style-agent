"""Content checks shared by compilation and the portable store Skill exporter."""
import json
import posixpath
import re
from collections import defaultdict
from difflib import SequenceMatcher
from itertools import combinations
from pathlib import PurePosixPath

import yaml

from .domain import AgentError, NeedsInput
from .storage import digest

DIMENSIONS = ('detail', 'layout', 'lighting', 'outfit', 'product')
CAMERA = re.compile(r'反光板|曝光档位?|柔光箱|微距镜头|拍摄时段|快门速度|光圈值|ISO\s*\d+', re.I)
RANGE = re.compile(r'(\d+(?:\.\d+)?)\s*[–—~～至到-]\s*(\d+(?:\.\d+)?)')
FONT_RANGE = re.compile(r'(?:主文案|主标题|主卖点|primary卖点)[^。；]{0,16}?(?:字高|字号|字体高度)(?:比[例值]?)?[\s约为占:：]*' + RANGE.pattern)


def context(rule):
    scope = rule.get('scope')
    evidence = tuple(sorted(rule['evidence'])) if scope == 'product_specific' else ()
    return (rule.get('slot_role'), (rule.get('condition') or '').strip(), json.dumps(rule.get('conditions') or {},sort_keys=True), scope, evidence)


def intervals(rule):
    params = dict(rule.get('params') or {})
    match = FONT_RANGE.search(rule['instruction'])
    if match:
        params.setdefault('primary_font_ratio', [float(v) for v in match.groups()])
    return params


def parameter_choices(group):
    """Choose the most-supported interval, intersect ties, flag disjoint ties."""
    by_name = defaultdict(lambda: defaultdict(set))
    for rule in group:
        for name, bounds in intervals(rule).items():
            by_name[name][tuple(bounds)].update(rule['evidence'])
    chosen, unresolved = {}, []
    for name, candidates in by_name.items():
        votes = max(map(len, candidates.values()))
        best = [bounds for bounds, refs in candidates.items() if len(refs) == votes]
        low, high = max(b[0] for b in best), min(b[1] for b in best)
        if low <= high:
            chosen[name] = [low, high]
        else:
            unresolved.append(name)
    return chosen, unresolved


def legacy_topic(rule):
    # Historical IDs were authored as semantic labels. Unknown IDs retain the
    # conservative same-dimension text fallback.
    ident = rule['id'].lower().replace('-', '_')
    for topic, words in (
        ('typography', r'typography_hierarch|label_hierarch'),
        ('label_stack', r'left_?(?:label|stack)|label_stack'),
        ('front_back_pair', r'front_?back(?:_pair|$)'),
        ('spec_card', r'spec_?card|specbadge'),
        ('icon_row', r'icon_?row'),
    ):
        if re.search(words, ident):
            return topic
    return None


def rule_groups(rules, *, similar=False):
    groups = []
    for rule in rules:
        for group in groups:
            first = group[0]
            if (similar and first.get('topic') and first.get('topic')==rule.get('topic')
                    and first.get('slot_role')==rule.get('slot_role') and
                    SequenceMatcher(None,first['instruction'],rule['instruction'],autojunk=False).ratio()>=.75):
                break
            if context(first) != context(rule):
                continue
            topic = rule.get('topic') or legacy_topic(rule)
            if topic and (first.get('topic') or legacy_topic(first)) == topic:
                break
            if first.get('topic') or rule.get('topic'):
                continue
            if first['dimension'] == rule['dimension'] and SequenceMatcher(
                    None, first['instruction'], rule['instruction'], autojunk=False).ratio() >= 0.6:
                break
        else:
            groups.append([rule])
            continue
        group.append(rule)
    return [group for group in groups if len(group) > 1]


def evidence_sources(products, captures, visual, designs):
    sources = {}
    for p in products:
        ident = p['id']
        receipt = visual.get(ident) or {}
        metadata = receipt.get('source_text', {}) if receipt.get('primary_sha256') == p['sha256'] else {}
        capture = captures.get(ident) or {}
        row = metadata | capture
        row['properties'] = (metadata.get('properties') or {}) | (capture.get('properties') or {})
        row['colors'] = (designs.get(ident) or {}).get('variants', [])
        sources[ident] = row
    return sources


def source_terms(sources):
    terms, palettes = set(), []
    for ident, row in sources.items():
        if not ident.isdecimal() or len(ident)>=6:
            terms.add(ident)
        for value in [row.get('product_id'), *row.get('sku_ids',[])]:
            if value and (not str(value).isdecimal() or len(str(value))>=6):
                terms.add(str(value))
        attrs = row.get('properties') or {}
        for key in ('货号', '款号', '商品编号'):
            value = attrs.get(key) or row.get(key)
            if isinstance(value, (str, int)) and str(value).strip():
                terms.add(str(value).strip())
        title = row.get('title') or ''
        terms.update(t for t in re.split(r'[\s【】（）()\[\]|/，,]+', title) if len(t) >= 6)
        for key in ('颜色分类', '颜色', 'colors'):
            colors = attrs.get(key) or row.get(key) or []
            if not isinstance(colors, (str,list,tuple,set)):
                continue
            if isinstance(colors, str):
                colors = re.split(r'[\s、,，/;；|]+', colors)
            names = {v.strip() for v in colors if isinstance(v, str) and v.strip()}
            if len(names) >= 2:
                palettes.append(names)
    return sorted(terms), palettes


def issue(code, message, rule_ids=(), level='error'):
    return {'code': code, 'level': level, 'message': message, 'rule_ids': list(rule_ids)}


def rule_issues(rules, sources, *, require_topics=False):
    issues = []
    terms, palettes = source_terms(sources)
    for rule in rules:
        from .store_skill_render import branch_items
        fields = [rule['instruction'], rule.get('condition') or '', *(v for _,v in branch_items(rule)), *rule.get('exceptions', [])]
        prose = '\n'.join(fields)
        ids = [rule['id']]
        if require_topics and not rule.get('topic'):
            issues.append(issue('missing_topic', '补充规则的视觉主题', ids))
        if CAMERA.search(prose):
            issues.append(issue('camera_operation', '请将拍摄操作改写成成片的可见效果', ids))
        leaked = [t for t in terms if re.search(r'(?<![A-Za-z0-9])' + re.escape(t) + r'(?![A-Za-z0-9])', prose, re.I)]
        palette_list = False
        for colors in palettes:
            matched = sorted((c for c in colors if c in prose),key=len,reverse=True)
            if len(matched) < 2:
                continue
            part = '(?:' + '|'.join(map(re.escape,matched)) + ')'
            if re.search(part+r'(?:[、/，,或和及与\s]+)'+part,prose):
                palette_list = True
                break
        explicit_id = re.search(r'(?:来源[款号]*|商品编号|商品\s*ID|SKU\s*ID)\s*[:：#]?\s*(\d+)\b',prose,re.I)
        if leaked or explicit_id and explicit_id[1] in sources or re.search(r'(?:货号|款号)\s*[:：]?\s*[A-Z0-9][A-Z0-9_-]{3,}|(?<![0-9])[0-9]{6,}(?:款|系列|为)', prose) or palette_list:
            issues.append(issue('source_fact', '移除来源商品标识、标题或具体配色组合', ids))
        params = rule.get('params') or {}
        mentioned = {tuple(map(float,m.groups())) for m in RANGE.finditer(rule['instruction'])}
        if require_topics and mentioned - {tuple(v) for v in params.values()}:
            issues.append(issue('missing_parameter', '为正文中的数值区间添加具名 params 字段', ids))
        for name, bounds in params.items():
            if require_topics and tuple(bounds) not in mentioned and not (bounds[0]==bounds[1] and
                    re.search(r'(?<![.0-9])'+re.escape(f'{bounds[0]:g}')+r'(?![.0-9])',rule['instruction'])):
                issues.append(issue('parameter_text', name+' 的区间或定值需要同步到正文', ids))
        bounds = params.get('primary_font_ratio')
        match = FONT_RANGE.search(prose)
        if bounds and match and list(map(float, match.groups())) != list(bounds):
            issues.append(issue('parameter_text', '正文主文案字号与结构化参数不一致', ids))
    for left,right in combinations(rules,2):
        if (context(left)==context(right) and left.get('topic') and right.get('topic') and
                left['topic']!=right['topic'] and SequenceMatcher(None,left['instruction'],right['instruction'],autojunk=False).ratio()>=0.6):
            issues.append(issue('similar_text','不同主题使用了相似表述，请核对图位、条件及主题',[left['id'],right['id']]))
    for group in rule_groups(rules):
        ids = [r['id'] for r in group]
        issues.append(issue('duplicate', '合并同一图位、条件和主题下的重复规则', ids))
        names = defaultdict(set)
        for r in group:
            for name, bounds in intervals(r).items():
                names[name].add(tuple(bounds))
        for name, values in names.items():
            if len(values) > 1:
                issues.append(issue('parameter_conflict', f'{name} 存在多个不同区间', ids))
    return issues


def lint_store_skill(files, rules, sources, *, require_topics=False):
    issues = rule_issues(rules, sources, require_topics=require_topics)
    if not 15<=len(rules)<=25:
        issues.append(issue('rule_count',f'当前可导出规则 {len(rules)} 条，验收目标为 15–25 条',level='warning'))
    required = ('SKILL.md','references/slots.json','references/slots.md','references/rules.json')
    missing = [name for name in required if not files.get(name,b'').strip()]
    if missing:
        return issues + [issue('broken_link','缺少入口引用的文件 '+name) for name in missing]
    try:
        fields = yaml.safe_load(files['SKILL.md'].decode().split('---\n', 2)[1])
        metadata = fields['metadata']
        blueprint = json.loads(files['references/slots.json'])
        recipes = {r['id'] for r in json.loads(files['references/rules.json'])['recipes']}
    except (ValueError,TypeError,KeyError,IndexError,yaml.YAMLError) as error:
        return issues + [issue('metadata','入口或机器索引格式有误：'+str(error))]

    categories = sorted({r['categories'][0] for r in rules if r['layer'] == 'category' and r['certainty'] == '确定'})
    uncertain = sorted(set(DIMENSIONS) - {r['dimension'] for r in rules if r['certainty'] == '确定'})
    for key, expected in [('categories', categories), ('uncertain_dimensions', uncertain)]:
        if metadata.get(key) != expected:
            issues.append(issue('metadata', key + ' 与规则内容不一致'))
    for name, data in files.items():
        if len(data) > 15 * 1024 or name == 'SKILL.md' and len(data.splitlines()) > 150:
            issues.append(issue('file_size', name + ' 超出建议阅读长度', level='warning'))
        if not name.endswith('.md'):
            continue
        for link in re.findall(r'\]\(([^)]+)\)', data.decode()):
            link = link.partition('#')[0]
            if link and not files.get(posixpath.normpath(posixpath.join(posixpath.dirname(name), link)), b'').strip():
                issues.append(issue('broken_link', f'{name} 引用了空文件或缺失文件 {link}'))
    entry = files['SKILL.md'].decode()
    for i, category in enumerate(categories,1):
        path = f'references/category-{i:02d}.md'
        if f'[{category}]({path})' not in entry or not files.get(path,b'').strip():
            issues.append(issue('category_file', category + ' 缺少专属规则或入口链接'))
    if any(name.startswith('references/category-') for name in files if
           name not in {f'references/category-{i:02d}.md' for i in range(1,len(categories)+1)}):
        issues.append(issue('category_file', '存在没有专属规则的品类文件'))
    for script in re.findall(r'python3 (scripts/[a-z_]+\.py)',entry):
        if not files.get(script,b'').strip():
            issues.append(issue('broken_link','缺少使用说明引用的脚本 '+script))
    core = ['SKILL.md','references/slots.md','references/design-language.md']
    largest_category = max((len(data) for name,data in files.items() if name.startswith('references/category-')),default=0)
    if sum(len(files.get(name,b'')) for name in core)+largest_category > 15*1024:
        issues.append(issue('reading_size','入口、图位和适用品类规则合计超过 15 KB',level='warning'))
    used = set()
    for slot in blueprint['slots']:
        frame = slot['wireframe']
        if frame:
            used.add(frame)
        if not files.get(frame) or not slot['recipe_ids'] or not set(slot['recipe_ids']) <= recipes:
            issues.append(issue('slot_binding', slot['id'] + ' 缺少已验证的线框或配方', level='warning'))
    for path in files:
        if PurePosixPath(path).suffix == '.svg' and path not in used:
            issues.append(issue('unused_wireframe', path, level='warning'))
    return issues


def quality_gate(store, job, key, issues):
    report = {'errors': sum(i['level'] == 'error' for i in issues), 'issues': issues}
    store.put(job, 'store_skill_lint', key, report)
    if report['errors']:
        details = '；'.join(i['message'] + ' ' + ','.join(i['rule_ids']) for i in issues if i['level'] == 'error')
        raise NeedsInput('store_skill_quality', details)
    return report


class RejectedAutofix(AgentError):
    def __init__(self,receipt):
        super().__init__(receipt['error'])
        self.receipt=receipt


class InvalidConsolidation(AgentError):
    pass


def validate_group_patch(patch, feedback, groups):
    targets = {f['feedback_id']:set(g['rule_ids']) for f,g in zip(feedback,groups,strict=True)}
    for op in patch['operations']:
        if op['op']=='reject':
            continue
        if op['op'] not in {'modify','delete'} or op.get('rule_id') not in targets.get(op['feedback_id'],set()):
            raise InvalidConsolidation('Consolidation touched a rule outside its group')
        if op['op']=='modify' and op['field'] not in {'instruction','exceptions','evidence','params'}:
            raise InvalidConsolidation('Consolidation changed the scope or identity of a group')


def prepare_style(store, job, style, products, model, revision, rounds, policy=None, *, sources=None, inspect_export=None, on_exhausted=None, merge_similar=False):
    """Resolve cross-dimension groups before recipes bind their rule IDs."""
    from .codex_skill import observed_store_metadata
    from .learning_quality import apply_patch_once
    if sources is None:
        captures = {p['id']: observed_store_metadata(store, job, p) for p in products}
        visual = {r['product_id']:r for r in store.records(job,'visual_inputs')}
        inherited=store.get(job,'inherited_collections','current') or {}
        designs={r['product_id']:r['design'] for r in inherited.get('bundle',{}).get('products',[])}
        designs.update({r['product']['id']:r for r in store.records(job,'collection_designs')})
        sources = evidence_sources(products,captures,visual,designs)
    records = []
    groups = rule_groups(style['rules'],similar=merge_similar)
    requests = []
    for group in groups:
        ids = [r['id'] for r in group]
        params, unresolved = parameter_choices(group)
        if unresolved:
            quality_gate(store, job, str(revision), [issue('parameter_tie',
                         '同等证据的区间无交集，需确认 ' + ', '.join(unresolved), ids)])
        requests.append({'rule_ids': ids, 'params': params,
                         'evidence': sorted({e for rule in group for e in rule['evidence']}),
                         **({'preserve_conditions':sorted({r['condition'] for r in group if r.get('condition')})}
                            if merge_similar and len({r.get('condition') for r in group})>1 else {})})
    def apply(stage, feedback, constraints=None):
        nonlocal style
        payload = {'style': style, 'feedback_items': feedback}
        if rejected_patch and not constraints:
            payload['prior_patch_error']=rejected_patch['error']
            payload['patch_instruction']='整份上次补丁已退回。逐项覆盖 feedback_id，同一 (rule_id, field) 只能修改一次。'
        if constraints:
            payload['consolidation_groups'] = constraints
        patch = model(f'store-{stage}-{revision}-{digest(payload)[:16]}', 'patch_style', payload)
        if constraints:
            validate_group_patch(patch,feedback,constraints)
        updated, receipt = apply_patch_once(store, job, style, patch, products, feedback)
        record = {'revision':revision, 'stage': stage, 'patch': patch, 'feedback_items': feedback,
                  'receipt': {k: v for k, v in receipt.items() if k != 'output'}}
        if constraints:
            record['groups']=constraints
        records.append(record)
        store.put(job, 'consolidation_receipt' if constraints else 'auto_revisions', digest(record), record)
        style = updated

    rejected_patch=None
    used_rounds=0
    if requests:
        feedback = [{'feedback_id': f'G{revision}-{i}', 'text': '合并为一条规则，保留适用条件和证据。使用给定参数并同步正文：' +
                     json.dumps(row, ensure_ascii=False)} for i, row in enumerate(requests, 1)]
        while True:
            try:
                apply('consolidate' if not used_rounds else f'autofix-{used_rounds}', feedback, requests)
                break
            except InvalidConsolidation as error:
                rejected={'revision':revision,'stage':f'autofix-{used_rounds}' if used_rounds else 'consolidate',
                          'applied':False,'error':str(error),'groups':requests}
                records.append(rejected)
                store.put(job,'rejected_store_patches',digest(rejected),rejected)
                if used_rounds>=rounds:
                    quality_gate(store,job,str(revision),[issue('consolidation',str(error),[r['id'] for g in groups for r in g])])
                used_rounds+=1
                feedback=[f | {'text':f['text']+'。上次补丁未应用：'+str(error)+
                    '。仅可修改本组保留 ID 的 instruction、evidence、exceptions、params 并删除重复 ID。'
                    '不要修改 condition、topic、slot_role、scope、dimension 或 layer。每次 modify 只填一个 field 和 value。'} for f in feedback]
    def inspect():
        errors = rule_issues(style['rules'], sources, require_topics=True)
        if inspect_export:
            errors.extend(inspect_export(style['rules']))
        if requests:
            by_id = {r['id']: r for r in style['rules']}
            for group in requests:
                survivors = [by_id[i] for i in group['rule_ids'] if i in by_id]
                if group.get('preserve_conditions') and len(survivors)==1:
                    survivor=survivors[0]
                    text=' '.join([survivor['instruction'],survivor.get('condition') or '',*survivor.get('exceptions',[])])
                    if any(v not in text for v in group['preserve_conditions']):
                        errors.append(issue('consolidation','合并规则后须在正文或例外中保留原有适用条件',group['rule_ids']))
                if len(survivors) != 1 or set(survivors[0]['evidence']) != set(group['evidence']) or any((survivors[0].get('params') or {}).get(k) != v for k,v in group['params'].items()):
                    errors.append(issue('consolidation', '保留一个原规则 ID 并使用已裁定的参数 ' +
                                      json.dumps(group['params']), group['rule_ids']))
        if policy:
            if set(policy.dimensions)==set(DIMENSIONS) and not 15<=len(style['rules'])<=25:
                errors.append(issue('rule_count','按证据提炼 15–25 条适用条件明确的规则'))
            from .learning_quality import quality_report
            report = quality_report(style, style['support_products'], dimensions=policy.dimensions,
                                    minimum=policy.min_rules_per_dimension, max_share=policy.max_dimension_share)
            for problem in report['issues']:
                if problem['error'] in {'insufficient_rules', 'dimension_share'}:
                    errors.append(issue('dimension_coverage', '按已有证据调整视觉维度覆盖 ' + json.dumps(problem)))
        return errors
    errors = inspect()
    for number in range(used_rounds+1, rounds+1):
        if not errors:
            break
        feedback = [{'feedback_id': f'L{revision}-{number}-{i}', 'text': row['message'] + ' ' + ','.join(row['rule_ids'])}
                    for i, row in enumerate(errors, 1)]
        if inspect_export:
            feedback=[f | {'code':e['code'],'rule_ids':e['rule_ids']} for f,e in zip(feedback,errors,strict=True)]
        try:
            apply(f'autofix-{number}', feedback)
        except RejectedAutofix as exc:
            rejected_patch=exc.receipt
            rejected={'revision':revision,'stage':f'autofix-{number}','applied':False,'rejection':rejected_patch}
            store.put(job,'rejected_visual_autofixes',rejected_patch['key'],rejected)
            records.append(rejected)
            continue
        rejected_patch=None
        errors = inspect()
    if errors and on_exhausted is not None:
        on_exhausted(errors)
    else:quality_gate(store, job, str(revision), errors)
    return style, records
