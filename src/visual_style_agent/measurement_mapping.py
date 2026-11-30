"""Propose enum values for frozen measurements without changing the evidence."""
import json
import re
from collections import Counter
from pathlib import Path

from .domain import BACKGROUND_LABELS, CROP_LABELS, LIGHT_LABELS, PURPOSE_LABELS, Layout, NeedsInput

# Only unambiguous matches are candidates. Keep unknown and mixed representations visible.
FIELDS = {'purpose':('purpose',PURPOSE_LABELS), 'background_kind':('background',BACKGROUND_LABELS),
          'light_kind':('light_quality',LIGHT_LABELS), 'crop':('crop',CROP_LABELS)}
# Pixel-verified conflicts in the historical migration, bound to the original asset bytes.
CROP_CONFLICTS = {'ec2bb058a64ad5ebc0fabe4099ddfaa20213f01dafff29e7089fce875955195f':
                 '第 5 位原图下缘截在腿部，双脚未入画。旧测量 full_body 与原图冲突，请核对膝上裁切。'}
PATTERNS = {
    'purpose': {
        'care':r'care|洗涤|洗护|保养', 'spec_table':r'specification|specs|sizing|size (guide|chart)|recommend size|fit (guide chart|recommendation matrix)|temperature guide|选码|参数|尺码|规格|温度分级|选购建议表|模特数据',
        'color_variant':r'color(way| variant| selection| catalog| variations)|full color range|多色|全色系|不同配色|颜色选项',
        'promotion':r'promotion|促销|权益领取', 'section_header':r'section|headline|章节|category entry|text intro|系列概念引入',
        'brand_story':r'brand heritage|品牌历史|品牌介绍|门店|retail space',
        'model_display':r'lifestyle|full body|上身|穿着|穿搭|走秀|试穿',
        'selling_point':r'feature (highlight|split|breakdown|summary)|科技点解析|面料轻盈|卖点|强调|保障承诺|购买保障|销售数据背书',
        'detail':r'detail|texture|closeup|close up|细节|特写|缝线|五金|袖口|内部结构|口袋结构|口袋工艺|缝制工艺|面料质感|功能部件解析|material (structure|breakdown|composition)',
        'other':r'disclaimer|免责说明',
        'product_showcase':r'product (display|showcase)|平铺|商品正面全貌|成衣背面|back view display|display multiple views|正侧版型'},
    'background_kind': {
        'pure_white':r'^(pure white|white( background| clean)?|plain white|solid white( studio)?|纯白(背景|底色|摄影棚)?|白色底板)$',
        'light_solid':r'^(solid (off white|light (gray|grey|blue)|beige)( studio| studio backdrop)?|plain light grey panels|纯?(浅灰白?|浅蓝|浅灰色)(纯色)?(背景|底)?|纯色浅灰背景)$',
        'dark_solid':r'^solid dark$|纯黑色背景', 'gradient':r'gradient|渐变',
        'outdoor_snow':r'snowy|outdoor snow|雪地|雪景|雪山',
        'outdoor_other':r'森林|绿植|山林|nature greenery|mountain lake', 'indoor_scene':r'indoor|零售店室内|木质墙面|metallic elevator',
        'graphic':r'色块拼接|抽象层叠结构图|stylized clouds|分色背景'},
    'crop': {
        'full_body':r'full body|全身(人像|侧身像|照|像|竖构图|景)?$', 'knee_up':r'knee up|mid thigh up|three quarter|七分身|膝上|大腿|膝盖以上',
        'waist_up':r'waist up|腰上|腰部以上', 'garment_only':r'full product|product isolated|平铺|完整包含衣物|完整展示商品',
        'detail_closeup':r'close ?up|macro|特写|局部裁剪|detail view'},
}


def proposal(field, row):
    source, labels = FIELDS[field]
    text = re.sub(r'[-_]+',' ',row[source].strip().lower())
    if row[source] in labels:return row[source]
    if field=='purpose':
        if text.startswith('care instruction'):return 'care'
        if text.startswith('brand heritage'):return 'brand_story'
        if text.startswith(('color variant','colorway')):return 'color_variant'
        if row.get('role') in ('hero','worn') and re.match(r'展示.*?(上身|穿着)效果|模特上身展示|lifestyle product showcase|fit and style display',text):
            return 'model_display'
    if field=='background_kind' and re.search(r'outdoor snow|虚化森林雪景|雪地场景|雪地与.*天空|天空与雪地|虚化雪景',text):
        return 'outdoor_snow'
    if field=='background_kind' and text in ('solid','solid studio','studio seamless','纯色背景','纯色摄影棚背景','solid studio grey','solid blue','纯灰背景'):
        color=row.get('background_color','').strip()
        if re.fullmatch(r'#[0-9a-fA-F]{6}',color):
            rgb=[int(color[i:i+2],16) for i in (1,3,5)]
            if min(rgb)==255:return 'pure_white'
            brightness=sum(v*w for v,w in zip(rgb,(.2126,.7152,.0722)))
            if brightness>=170:return 'light_solid'
            if brightness<=85:return 'dark_solid'
    if field=='light_kind':
        if re.search(r'平面|印刷|^flat$|neutral flat',text):return 'flat_graphic'
        bg=proposal('background_kind',row)
        outside=bg in ('outdoor_snow','outdoor_other') or re.search(r'户外|natural|daylight|outdoor|overcast|自然',text)
        if re.search(r'studio|影棚|棚拍',text):outside=False
        if re.search(r'soft|diffus|柔|漫射|overcast|无影',text):return 'natural_soft' if outside else 'studio_soft'
        if re.search(r'hard|硬光|硬阴影',text):return 'natural_bright' if outside else 'studio_hard'
        direction=row.get('light_direction','').lower()
        if outside and re.search(r'bright|明亮|日照|sunlight',text+' '+direction):return 'natural_bright'
        if re.search(r'柔光|柔和|soft key|softbox',direction):return 'natural_soft' if outside else 'studio_soft'
        if direction in ('none','无','无光源') and row['role'] in ('navigation','information','care') and not row['people']:return 'flat_graphic'
        return None
    if field=='crop' and re.search(r'全身人像[，,]|至脚部',text) and not re.search(r'拼接|组合|/',text):return 'full_body'
    if field=='crop' and text in ('局部特写拼接','multi panel detail','cross section view','cross section','剖面示意图'):return 'detail_closeup'
    if field=='crop' and text in ('竖构图膝上特写','坐姿半身至膝盖'):return 'knee_up'
    if field=='crop' and text in ('竖构图半身像','竖构图半身背影','半身悬浮') and row['people']:return 'waist_up'
    if field=='crop' and re.search(r'及膝|/|组合|拼接|膝上特写|至小腿',text):return None
    if field=='crop':
        if text in ('full','full view','full frame','全图') and row['role']=='flatlay' and not row['people']:return 'garment_only'
        if row['people'] and text in ('full','full view','vertical portrait','medium shot','vertical medium shot'):
            observed=row.get('observed','').lower()
            if re.search(r'head.to.toe|full.body|全身',observed):return 'full_body'
            if re.search(r'waist.up|腰部以上|腰上',observed):return 'waist_up'
            if re.search(r'knee.up|膝盖以上|膝上',observed):return 'knee_up'
    candidates=[v for v,pattern in PATTERNS[field].items() if re.search(pattern,text)]
    return candidates[0] if len(candidates)==1 else None


def mapping(rows, version):
    items=[]
    for sha,row in rows.items():
        if 'background_kind' in row:continue
        values={field:proposal(field,row) for field in FIELDS}
        conflict=CROP_CONFLICTS.get(sha) if row['crop']=='full_body' else None
        if conflict:values['crop']=None
        items.append({**({'review_note':conflict} if conflict else {}),'sha256':sha,'original':{field:row[source] for field,(source,_) in FIELDS.items()},
                      'values':values,'unresolved':[k for k,v in values.items() if v is None]})
    return {'skill_sha256':version,'confirmed':False,'options':{k:v[1] for k,v in FIELDS.items()},
            'counts':{k:dict(Counter(i['values'][k] for i in items if i['values'][k])) for k in FIELDS},
            'rows':items}


def migrate(rows, version, directory):
    report=mapping(rows,version)
    if not report['rows']:return rows
    from .storage import atomic_write, canonical
    path=Path(directory)/'measurement-mappings'/(version+'.json')
    if not path.exists():atomic_write(path,canonical(report).encode())
    approved=json.loads(path.read_bytes())
    indexed={r['sha256']:r for r in approved['rows']}
    if (approved.get('confirmed') is not True or approved.get('skill_sha256')!=version
            or len(indexed)!=len(approved['rows']) or set(indexed)!={r['sha256'] for r in report['rows']}):
        raise NeedsInput('measurement_mapping','请核对归并表、补齐未归并字段并确认 '+str(path))
    result=dict(rows)
    for item in report['rows']:
        sha=item['sha256']
        review=indexed[sha]
        if (review['original']!=item['original'] or set(review['values'])!=set(FIELDS)
                or any(review['values'][k] not in labels for k,(_,labels) in FIELDS.items())):
            raise NeedsInput('measurement_mapping','请核对原值及枚举 '+sha+' '+str(path))
        row=result[sha].copy()
        row.update(background_note=row.pop('background'),light_note=row.pop('light_quality'))
        result[sha]=Layout.model_validate(row | review['values']).model_dump()
    return result
