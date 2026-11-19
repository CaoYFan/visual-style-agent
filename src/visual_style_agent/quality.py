"""Image identities and reproducible views for target-versus-output QA."""
import hashlib
import json
import re
from copy import deepcopy
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageDraw

from .domain import AgentError
from .storage import file_hash,digest


ASPECTS=('identity','color','structure','markings','presentation','text')


def planned_layout_scope(plan,quality_contract):
    """A frozen output layout is plan evidence, never a target-image fact."""
    presentation=plan.get('presentation') or {}
    requirements={r['id']:r['instruction'] for r in quality_contract.get('requirements',[])}
    aspects=[]
    for kind in ('garments','models','labels'):
        instruction=requirements.get('layout:'+kind,'');prefix='Compare actual output with frozen planned '+kind+': '
        if kind not in presentation or not instruction.startswith(prefix):continue
        try:bound=json.loads(instruction[len(prefix):])
        except ValueError:continue
        if bound==presentation[kind]:aspects.append('layout:'+kind)
    if not aspects:return None
    return {'version':2,'aspects':aspects,'plan_sha256':digest(plan),
        'basis':'The exact frozen plan declares output geometry; actual output pixels, measurements and observations remain required.'}


def product_evaluation_context(value,approved_labels):
    """Scope product QA without modifying the archived learned rules."""
    result=deepcopy(value)
    result['target_product_policy']={'version':1,'approved_labels':list(approved_labels),
        'identity_scope':'Compare the target garment only. Model face, gender and identity, unrelated clothing and accessories are not target-product identity unless explicitly required in preserve. Never infer unseen target facial features.',
        'presentation_scope':'Observe actual pixels independently and compare with the frozen output layout, pose and crop. The original target photograph is product evidence, not the required output framing or background.',
        'text_scope':'Only approved labels are authorized. If this list and planned labels are empty, absence of text is required; reference captions and source label rules do not authorize new text.'}
    if not approved_labels:
        for rule in result['loaded']['style']['rules']:
            rule['exceptions']=list(rule.get('exceptions',[]))+['For this task no text is authorized: any caption or typography clause is inapplicable; retain this rule’s other visual constraints.']
    return result


def planned_crop_scope(plan,quality_contract,brief=''):
    """Only a predeclared local crop can exclude off-frame garment features."""
    poses=' '.join(m.get('pose','') for m in (plan.get('presentation') or {}).get('models',[]))
    local=brief.split('本图位：')[-1].split('明确适配：')[0] or plan.get('prompt','').split('明确适配：')[0]
    text=' '.join(filter(None,(poses,local))).casefold()
    if re.search(r'全身|从头到脚|full[- ]body|head[- ]to[- ]toe',text):return None
    if re.search(r'小腿至裤脚|膝盖以下|膝下|小腿.*局部|裤脚局部|单腿局部|calf.?to.?hem|lower.?leg.*(?:crop|close|detail)',text):
        region='lower_leg';excluded=r'waist|belt.?loops?|腰头|腰部|腰线|腰带|带袢|裤袢'
    elif re.search(r'仅.{0,8}腰|腰头.*局部|局部.*腰头|腰部特写|waist[- ]only|waistband.*close|close.*waistband',text):
        region='waist_detail';excluded=r'wide.?leg|full.?length|leg.?length|hem|panel.?seams?|裤脚|裤长|阔腿|全长|竖向拼缝'
    else:return None
    requirements=[r for r in quality_contract.get('requirements',[]) if r['id'].startswith('preserve:') and re.search(excluded,r['instruction'].casefold())]
    if region=='waist_detail':requirements=[r for r in requirements if not re.search(r'waist|belt.?loops?|腰|带袢|裤袢',r['instruction'].casefold())]
    if not requirements:return None
    return {'version':1,'region':region,'declared_crop':text,'excluded_preserve_ids':[r['id'] for r in requirements],
        'excluded_requirements':requirements,'plan_sha256':digest(plan),'basis':'Frozen planned crop, never the output or reviewer verdict; occlusion is not a crop exclusion.'}


def contract(target,outputs,preserve=None,presentation=None):
    sources=([('target',None,target)] if target else [])+[
        ('output',index,asset) for index,asset in enumerate(outputs)]
    views=[]
    for role,index,asset in sources:
        path=Path(asset['path'])
        if file_hash(path)!=asset['sha256']:raise AgentError('Quality source image changed')
        with Image.open(path) as image:
            width,height=image.size
        # These names describe image coordinates, never inferred garment parts.
        for name,box in [('full',[0,0,width,height]),('upper',[0,0,width,max(1,height//2)]),
                         ('lower',[0,height//2,width,height])]:
            ident=f"{role}:{index if index is not None else 0}:{asset['sha256']}:{name}"
            views.append({'asset_id':ident,'role':role,'output_index':index,
                          'source_sha256':asset['sha256'],'view':name,'crop':box})
    requirements=[{'id':f'preserve:{index}','instruction':text} for index,text in enumerate(preserve or [])]
    # Require the distinctions that the real apparel regression missed. These
    # are acceptance questions, never inferred facts about the source product.
    wording=' '.join(preserve or []).casefold()
    extra=[]
    if any(word in wording for word in ('纽扣','button')):
        extra.append('分别核对完整可见的纽扣、领口边缘或遮挡处的纽扣；遮挡时不能把可见数量写成总数，不能笼统确认数量完全相同。')
    if any(word in wording for word in ('翻领','门襟','collar','placket','closure')):
        extra.append('独立核对领口与门襟的开合状态和开口形状；不能把敞开与扣合仅归为同一种翻领结构。')
    if any(word in wording for word in ('标识','logo','mark')):
        extra.append('逐字或逐图形核对已有小标识的内容；仅位置和存在相同不足以确认原样保留，无法清晰读出内容必须标 uncertain。')
    requirements.extend({'id':f'detail:{index}','instruction':text} for index,text in enumerate(extra))
    if presentation:
        import json
        requirements.extend({'id':'layout:'+key,'instruction':'Compare actual output with frozen planned '+key+': '+json.dumps(presentation[key],ensure_ascii=False)} for key in ('garments','models','labels'))
    return {'version':5 if presentation else 4,'aspects':list(ASPECTS)+[r['id'] for r in requirements],
            'requirements':requirements,'views':views,'has_target':bool(target),
            'output_count':len(outputs)}


def view_bytes(asset,view):
    path=Path(asset['path'])
    if file_hash(path)!=view['source_sha256']:raise AgentError('Quality source hash mismatch')
    with Image.open(path) as image:
        box=view['crop']
        if not (0<=box[0]<box[2]<=image.width and 0<=box[1]<box[3]<=image.height):
            raise AgentError('Quality crop is outside source')
        image=image.convert('RGB').crop(tuple(box))
        image.thumbnail((768,768))
        out=BytesIO();image.save(out,'JPEG',quality=90)
    data=out.getvalue()
    return data,hashlib.sha256(data).hexdigest()


def comparison_bytes(target,output,left,right):
    left_data,_=view_bytes(target,left);right_data,_=view_bytes(output,right)
    with Image.open(BytesIO(left_data)) as a,Image.open(BytesIO(right_data)) as b:
        canvas=Image.new('RGB',(1536,max(a.height,b.height)+40),'white')
        canvas.paste(a,((768-a.width)//2,40));canvas.paste(b,(768+(768-b.width)//2,40))
    draw=ImageDraw.Draw(canvas)
    draw.rectangle((0,0,767,35),fill='#244a65');draw.rectangle((768,0,1535,35),fill='#6c431c')
    draw.text((15,10),'LEFT: TARGET ORIGINAL',fill='white')
    draw.text((783,10),f"RIGHT: GENERATED OUTPUT {right['output_index']+1}",fill='white')
    out=BytesIO();canvas.save(out,'JPEG',quality=90)
    data=out.getvalue()
    return data,hashlib.sha256(data).hexdigest()
