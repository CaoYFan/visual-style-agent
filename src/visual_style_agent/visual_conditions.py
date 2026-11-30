"""Derive role-specific execution conditions only from measured training frames."""
from collections import Counter, defaultdict
from math import isfinite
from statistics import median

from .domain import BACKGROUND_LABELS, CROP_LABELS, LIGHT_LABELS, ROLE_LABELS, AgentError, NeedsInput
from .storage import digest
from .store_skill_quality import issue


def measured_facts(rows, *, describe_scene=True):
    groups=Counter()
    heights,centers=[],[]
    for row in rows:
        try:
            groups[(BACKGROUND_LABELS[row['background_kind']],LIGHT_LABELS[row['light_kind']],CROP_LABELS[row['crop']])]+=1
            box=row['subject']
            x,w,h=(box[k] for k in ('x','width','height'))
            if not all(isinstance(v,(float,int)) and isfinite(v) for v in (x,w,h)) or not (0<=x<1 and 0<w<=1 and 0<h<=1 and x+w<=1.000001):
                return None
            heights.append(h)
            centers.append(x+w/2)
        except (KeyError,TypeError):
            return None
    center=median(centers)
    side='居左' if center<1/3 else '居右' if center>2/3 else '居中'
    frequent=min(groups,key=lambda group:(-groups[group],group))
    products=sorted({n for row in rows for n in row['products']})
    scene=('实测常见组合为' if groups[frequent]>1 else '实测组合示例为')+'、'.join(frequent)+'。'
    return ((scene if describe_scene else '')+f'主体高中位数 {median(heights):.2f}，水平中心中位数 {center:.2f}（{side}）。'
            +'依据商品 '+'、'.join(map(str,products))+'。')


def condition_groups(evidence, *, legacy=False):
    measured=[]
    missing=[]
    by_role=defaultdict(list)
    for row in evidence:by_role[row['role']].append(row)
    for role,rows in sorted(by_role.items()):
        numbers=sorted({n for row in rows for n in row['products']})
        if len(numbers)<2:continue
        before=len(missing)
        groups=defaultdict(list)
        for row in rows:
            for field,labels in (('light_kind',LIGHT_LABELS),('background_kind',BACKGROUND_LABELS)):
                value=row.get(field)
                if value in labels:groups[field,value].append(row)
                else:
                    missing.append(issue('manual_condition',f"需人工补充：{ROLE_LABELS[role]} {row['id']} 缺少 {field}"))
        conditions={}
        for (field,value),subset in sorted(groups.items()):
            if len({n for r in subset for n in r['products']})<2:continue
            facts=measured_facts(subset,describe_scene=legacy)
            if facts is None:
                missing.append(issue('manual_condition',f'需人工补充：{ROLE_LABELS[role]} {value} 的测量字段不完整'))
            elif legacy:conditions[value]=facts
            else:
                dim='light' if field=='light_kind' else 'background'
                labels=LIGHT_LABELS if dim=='light' else BACKGROUND_LABELS
                conditions.setdefault(dim,{})[value]=labels[value]+'样本：'+facts
        geometry=measured_facts(rows,describe_scene=False) if not conditions else None
        if not conditions and geometry is None and len(missing)==before:
            missing.append(issue('manual_condition','需人工补充：'+ROLE_LABELS[role]+'的主体或版式测量不完整'))
        if conditions and not legacy:conditions={k:conditions.get(k,{}) for k in ('light','background')}
        measured.append((role,numbers,conditions,geometry))
    return measured,missing


def require_measured_groups(store,job,evidence):
    measured,missing=condition_groups(evidence)
    if missing:
        store.put(job,'visual_manual_fields','current',{'task':'measured_conditions','field_errors':[i['message'] for i in missing],'images':[]})
        raise NeedsInput('visual_manual_fields','光线与背景分支需人工补充')
    return measured


# Alternate measured labels commonly used in Chinese rule prose.
CONDITION_WORDS={
    'pure_white':('白底','白背景','纯白','白色背景'), 'light_solid':('灰底','浅灰','浅色底'),
    'dark_solid':('深色底','深色背景'), 'gradient':('渐变',), 'outdoor_snow':('雪地','雪景'),
    'outdoor_other':('其他户外',), 'indoor_scene':('室内',), 'graphic':('平面底',),
    'studio_soft':('棚拍柔光','影棚柔光','棚拍软光'), 'studio_hard':('硬光',),
    'natural_bright':('明亮自然光',), 'natural_soft':('柔和自然光',), 'flat_graphic':('平面图形',),
}


def compatible(rule, conditions):
    text=rule['instruction']+' '+(rule.get('condition') or '')
    for dim,labels in [('light',LIGHT_LABELS),('background',BACKGROUND_LABELS)]:
        named={key for key,label in labels.items() if any(word in text for word in (label,*CONDITION_WORDS[key]))}
        if named and set(conditions.get(dim,{}))-named:return False
    return True


def apply_conditions(rules, evidence, products, *, measured=None, legacy=False):
    # Model-authored branches never take precedence over measurements.
    output=[{k:v for k,v in rule.items() if k!='conditions'} for rule in rules]
    measured,missing=condition_groups(evidence,legacy=legacy) if measured is None else (measured,[])
    for role,numbers,conditions,geometry in measured:
        applicable=[r for r in output if r.get('slot_role')==role and r.get('certainty')=='确定']
        carriers=[r for r in applicable if r['dimension']=='lighting' or r.get('topic')=='background']
        if not legacy:carriers=[r for r in carriers if compatible(r,conditions)]
        if legacy and not carriers:
            carriers=[r for r in applicable if any(term in r['instruction'] for term in ('背景','光','白底','浅色底'))]
        if carriers:
            if not conditions:continue
            carrier=max(carriers,key=lambda r:(r.get('topic')=='background',r['dimension']=='lighting'))
        else:
            # A role with no repeated condition can still describe the measured range of examples.
            if not conditions and (applicable or any(r.get('slot_role') is None and r['certainty']=='确定' for r in output)):continue
            if not conditions and geometry is None:continue
            counts=Counter(products[n-1]['category'] for n in numbers)
            cats=sorted(c for c,n in counts.items() if n>=2)
            shared_across_categories=not cats
            if shared_across_categories:cats=sorted(counts)
            carrier={'id':'measured-'+role,'instruction':ROLE_LABELS[role]+'光线与背景。'
                     +('按目标场景选用下列实测分支。' if conditions else '现有样本没有跨商品重复的光线或背景取值，按具体图位核对。'+geometry),
                     'layer':'general' if shared_across_categories else 'category' if len(cats)==1 else 'shared','dimension':'lighting','topic':'background',
                     'slot_role':role,'evidence':numbers,'categories':cats,'certainty':'确定','type':'visual_style',
                     'scope':'general' if shared_across_categories else 'product_specific','exceptions':[]}
            if any(r['id']==carrier['id'] for r in output):raise AgentError('程序条件规则 ID 冲突')
            output.append(carrier)
        carrier['measured_role']=role
        if conditions:carrier['conditions']=conditions
    return output,missing


def generation_receipts(rules, model_step):
    return {r['id']:{'sha256':digest(r),'step':('measured_conditions_v1' if r['id'].startswith('measured-') else model_step)}
            for r in rules}


def verify_receipts(rules, receipts, *, profile='visual'):
    if not isinstance(receipts,dict) or len(receipts)!=len(rules) or set(receipts)!={r['id'] for r in rules}:
        raise AgentError('规则缺少生成步骤回执，请重新蒸馏')
    for rule in rules:
        rec=receipts[rule['id']]
        expected='learning_artifact/' if profile=='learning' else 'visual_style_rules/'
        step=rec.get('step') if isinstance(rec,dict) else None
        if (not isinstance(step,str) or rec.get('sha256')!=digest(rule) or
                not (step=='measured_conditions_v1' if rule['id'].startswith('measured-') and profile=='visual'
                     else step.startswith(expected) and len(step)>len(expected))):
            raise AgentError('规则与生成步骤回执不符 '+rule['id'])
