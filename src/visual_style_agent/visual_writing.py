"""Validate short model-authored explanations and render measured facts."""
import re
from pathlib import Path
from .domain import BACKGROUND_LABELS, CROP_LABELS, LIGHT_LABELS, PURPOSE_LABELS, CategoryInference
from .store_skill_quality import issue

CARD_FIELDS=('intent','transfer','limits')
BANNED=re.compile(r'待补(?:蒸馏)?|需人工补充|TBD|全身|半身|七分身|膝上|腰上|局部特写|单人|双人|多人|无人|[零一二两三四五六七八九十\d]+\s*(?:个|位|名)?(?:人|模特)|第\s*[一二三四五六七八九十\d]+\s*(?:位|张)|位\s*\d+|\b(?:full.body|half.body|knee.up|waist.up)\b',re.I)
REFERENCE_ID=re.compile(r'(?<![a-z0-9])(?:[a-z]+[-_]\d+|r\d+)(?:[_-][a-z0-9]+)*(?![a-z0-9])',re.I|re.ASCII)
OVERLAYS={'brand':'品牌标识','selling_point':'卖点文字','price':'价格','promotion':'促销','specification':'参数',
          'annotation':'注释框','swatch':'色块','other':'叠加元素'}


def card_issues(cards, copy_check=None):
    problems=[]
    for card in cards:
        path=card['reference']
        n=Path(path).stem.removeprefix('slot-').lstrip('0')
        for field in CARD_FIELDS:
            value=card.get(field,'')
            hits=[m[0] for m in BANNED.finditer(value)]
            if copy_check:hits+=copy_check.matches(value)
            reason='含禁用词「'+'、'.join(dict.fromkeys(hits))+'」' if hits else ''
            if not value.strip() or len(value)>60:reason='须为 1–60 字'
            if reason:
                problems.append(issue('case_field',f'第 {n} 位案例卡 {field} {reason}，请改写该项。') |
                                {'target':'cards/'+path,'field':field})
    return problems


def position(box):
    x,y=box['x']+box['width']/2,box['y']+box['height']/2
    horizontal='左' if x<1/3 else '右' if x>2/3 else '中'
    vertical='上' if y<1/3 else '下' if y>2/3 else '中'
    return '中央' if horizontal==vertical=='中' else horizontal+vertical


def card_facts(layout):
    box=layout['subject']
    labels=layout['labels']
    parts=[label_position+('半透明' if label.get('opacity') is not None and 0<label['opacity']<1 else '')+
           OVERLAYS[label['kind']]+('内嵌局部图' if label.get('image_box') else '')
           for label in labels for label_position in [position(label['box'])]]
    crop=layout['crop']
    return {'purpose':PURPOSE_LABELS[layout['purpose']],'crop':crop,'people_count':len(layout['people']),
            'subject':box,'background_kind':layout['background_kind'],'light_kind':layout['light_kind'],
            'overlay_types':[r['kind'] for r in labels],
            'arrangement':'，'.join([f"{len(layout['people'])} 人",f"主体位于{position(box)}",CROP_LABELS[crop],
                f"主体高 {box['height']:.2f}",BACKGROUND_LABELS[layout['background_kind']],LIGHT_LABELS[layout['light_kind']],*parts])}


def inference_errors(category, value, ids):
    try:row=CategoryInference.model_validate(value)
    except ValueError as error:
        return ['.'.join(map(str,e['loc']))+' '+e['msg'] if e['loc'] else e['msg'] for e in error.errors(include_input=False)]
    errors=[]
    if set(row.applicable_rule_ids)-set(ids):errors.append('applicable_rule_ids 只能选 '+ '、'.join(ids))
    if any(REFERENCE_ID.search(v) or any(re.search(r'(?<![\w-])'+re.escape(i)+r'(?![\w-])',v,re.ASCII) for i in ids)
           for v in [*row.adjustments,row.not_applicable,*row.uncertain]):
        errors.append('说明文字不能填写编号，编号仅放入 applicable_rule_ids')
    return errors


def rule_summaries(rules):
    return {r['id']:REFERENCE_ID.sub('',r['instruction'].split('。')[0]).strip() for r in rules}


def render_inference(value, summaries):
    refs='、'.join(i+' '+summaries[i] for i in value['applicable_rule_ids'])
    return '；'.join(['适用规则：'+(refs or '无适用规则'),'调整：'+('、'.join(value['adjustments']) or '无'),
                    '不适用：'+(value['not_applicable'] or '无'),'不确定：'+('、'.join(value['uncertain']) or '无')])


def render_cases(cards,categories,slots):
    from .visual_briefs import overlay_spec
    by_ref={s['reference']:s for s in slots.values() if s.get('reference')}
    rows=[]
    for card in cards:
        ref=card['reference']
        slot=by_ref[ref]
        facts=card['arrangement']
        if 'source_sha256' in slot:
            layout=slot['layout']
            facts='，'.join([slot['arrangement'],CROP_LABELS[layout['crop']],slot['scene'],LIGHT_LABELS[layout['light_kind']],
                f"主体高 {slot['subject_height']:.2f}",'主体位于'+position(layout['subject']),overlay_spec(layout['labels'])])
        rows.append(' · '.join([categories[ref],ref,card['purpose'],facts,*(card[k] for k in CARD_FIELDS)]))
    return ('\n\n'.join(rows) or '本版主图均使用纯规则。\n').encode()
