"""Evidence coverage, deterministic skill rendering and feedback-bound patches."""
from collections import Counter
from copy import deepcopy
from difflib import SequenceMatcher
import re

from .domain import AgentError,StylePatch
from .storage import digest


def narrow_single_product_scopes(style,product_ids):
    """Conservatively narrow claims; never add support or change rule content."""
    result=deepcopy(style);known=set(product_ids);changes=[]
    for rule in result['rules']:
        refs=set(rule['evidence'])
        if rule.get('scope')=='general' and len(refs)==1 and refs<=known:
            rule['scope']='product_specific'
            changes.append({'rule_id':rule['id'],'field':'scope','before':'general','after':'product_specific','evidence':list(rule['evidence']),
                'reason':'Only one collected product supports this rule; cross-product generality is unproven.'})
    return result,changes


def quality_report(style,product_ids,*,dimensions=('layout','lighting','outfit','product','detail'),minimum=2,max_share=0.5):
    products=set(product_ids);issues=[];rows=[];visual=[]
    for rule in style['rules']:
        ident=rule['id'];refs=set(rule['evidence']);kind=rule.get('type');scope=rule.get('scope')
        if kind not in {'visual_style','process_constraint'} or scope not in {'general','product_specific'}:issues.append({'rule_id':ident,'error':'missing_type_or_scope'})
        if not refs or not refs<=products:issues.append({'rule_id':ident,'error':'missing_or_unknown_evidence','evidence':sorted(refs-products)})
        if scope=='general' and len(refs)<2:issues.append({'rule_id':ident,'error':'single_product_general'})
        if kind!='process_constraint':visual.append(rule)
        rows.append({'rule_id':ident,'dimension':rule['dimension'],'type':kind,'scope':scope,'products':{p:int(p in refs) for p in sorted(products)}})
    counts=Counter(r['dimension'] for r in visual);total=len(visual)
    for dim in dimensions:
        if counts[dim]<minimum:issues.append({'dimension':dim,'error':'insufficient_rules','count':counts[dim],'minimum':minimum})
        if total and counts[dim]/total>max_share:issues.append({'dimension':dim,'error':'dimension_share','share':counts[dim]/total,'maximum':max_share})
    return {'passed':not issues,'issues':issues,'matrix':rows,'dimensions':dict(counts),
        'policy':{'dimensions':list(dimensions),'minimum':minimum,'max_share':max_share},
        'max_dimension_share':max(counts.values(),default=0)/total if total else 0}


def feedback_items(text,revision):
    return [{'feedback_id':f'F{revision}-{i}','text':t.strip()} for i,t in enumerate(
        [p for p in re.split(r'(?<=[。；;\n])',text) if p.strip()],1)]


def apply_patch(parent,patch,products,feedback):
    from .skills import validate_style
    value=StylePatch.model_validate(patch).model_dump();rules={r['id']:deepcopy(r) for r in parent['rules']}
    if value['is_mock']!=parent['is_mock']:raise AgentError('Patch provenance differs')
    known={f['feedback_id']:f['text'] for f in feedback};covered=set();outcomes=[];targets=set()
    for op in value['operations']:
        fid=op['feedback_id']
        if fid not in known:raise AgentError('Unknown feedback_id: '+fid)
        covered.add(fid);kind=op['op'];ident=op['rule_id'];old=None
        if kind in {'modify','delete'} and ident not in rules:
            raise AgentError('L2 unknown rule_id; legal rule IDs: '+', '.join(rules))
        if kind=='modify':
            target=(ident,op['field'])
            if target in targets:raise AgentError('Patch modifies a field more than once')
            targets.add(target);old=deepcopy(rules[ident]);rules[ident][op['field']]=op['value']
        elif kind=='delete':old=rules.pop(ident)
        elif kind=='add':
            ident=op['rule']['id']
            if ident in rules:raise AgentError('Patch adds an existing rule_id')
            rules[ident]=op['rule']
        suspicious=False
        if kind=='modify' and op['field']=='instruction':
            old_text=old['instruction'];new_text=rules[ident]['instruction'];suffix=new_text[len(old_text):].strip() if new_text.startswith(old_text) else ''
            suspicious=bool(suffix) and SequenceMatcher(None,suffix,known[fid]).ratio()>=0.8
        outcomes.append({'feedback_id':fid,'op':kind,'rule_id':ident,'reason':op['reason'],'suspected_unimplemented':suspicious})
    if covered!=set(known):raise AgentError('Missing feedback_id: '+', '.join(sorted(set(known)-covered)))
    result=deepcopy(parent);result['rules']=list(rules.values())
    result['missing_dimensions']=sorted({'layout','lighting','outfit','product','detail'}-{r['dimension'] for r in result['rules']})
    result['missing_layers']=sorted({'brand_visual','category','task_recipe'}-{r['layer'] for r in result['rules']})
    result=validate_style(result,products)
    before={r['id']:r for r in parent['rules']};after={r['id']:r for r in result['rules']}
    diff=[{'rule_id':ident,'field':field,'before':before.get(ident,{}).get(field),'after':after.get(ident,{}).get(field)}
        for ident in sorted(set(before)|set(after)) for field in sorted(set(before.get(ident,{}))|set(after.get(ident,{})))
        if before.get(ident,{}).get(field)!=after.get(ident,{}).get(field)]
    return result,{'patch_sha256':digest(value),'parent_sha256':digest(parent),'output_sha256':digest(result),'diff':diff,'feedback':outcomes}


def apply_patch_once(store,job,parent,patch,products,feedback):
    key=digest({'patch':patch,'feedback':feedback});saved=store.get(job,'learning_patch_receipts',key)
    if saved:
        if digest(parent) not in {saved['parent_sha256'],saved['output_sha256']}:raise AgentError('Patch applied to another parent')
        if digest(saved['output'])!=saved['output_sha256']:raise AgentError('Patch receipt changed')
        return saved['output'],saved
    result,receipt=apply_patch(parent,patch,products,feedback)
    receipt['output']=result;store.put(job,'learning_patch_receipts',key,receipt)
    return result,receipt


def render_skill(style,draft,products):
    if not draft.get('recipes') or not draft.get('instructions','').strip():raise AgentError('Empty skill overview or recipes')
    visual=[r for r in style['rules'] if r.get('type')=='visual_style'];process=[r for r in style['rules'] if r.get('type')=='process_constraint']
    sections=[]
    sections.append('## 1. 概述\n\n适用品类：'+ '、'.join(sorted({p['category'] for p in products}))+'\n\n'+draft['instructions'].strip())
    lines=['## 2. 各维度视觉规则']
    for scope,title in [('general','通用规则'),('product_specific','商品专属规则')]:
        lines.append('\n### '+title)
        selected=[r for r in visual if r['scope']==scope]
        lines.extend('\n- '+r['id']+' ['+r['dimension']+'] '+r['instruction']+'（证据：'+', '.join(r['evidence'])+'）' for r in selected)
        if not selected:lines.append('\n当前无此类规则。')
    if not visual:raise AgentError('Empty visual rule section')
    sections.append('\n'.join(lines))
    sections.append('## 3. 流程约束\n\n'+('\n'.join('- '+r['id']+' '+r['instruction'] for r in process) or '使用前核对目标商品事实、批准文案和素材授权；保留未知，按固定规则与配方执行并独立检查输出。'))
    sections.append('## 4. 配方\n\n'+'\n\n'.join('### '+r.get('name',r.get('id','配方'))+'\n\n'+r.get('prompt','').strip() for r in draft['recipes']))
    prompts=[r['prompt'].strip() for r in draft['recipes'] if r.get('prompt','').strip()]
    if not prompts or any(not r.get('prompt','').strip() for r in draft['recipes']):raise AgentError('Empty recipe or example section')
    sections.append('## 5. 示例\n\n以下为待填写目标商品变量的配方示例，不是已验证的生成效果：\n\n'+prompts[0])
    exclusions=list(dict.fromkeys(x for r in style['rules'] for x in r.get('exceptions',[])))
    sections.append('## 6. 适用范围和禁忌\n\n商品专属规则仅适用于所列证据商品。通用规则仍须核对目标适用性；来源品牌、材质、性能和不可读文字不得迁移为目标事实。\n\n'+'\n'.join('- '+x for x in exclusions))
    return '---\nname: visual-style\ndescription: Evidence-bound visual style and reusable recipes\n---\n\n'+'\n\n'.join(sections)+'\n'
