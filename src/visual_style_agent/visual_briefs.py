"""Render production briefs and their scene choices from measured training images."""
import re
from collections import Counter, defaultdict
from io import BytesIO
from pathlib import Path

from PIL import Image

from .domain import BACKGROUND_LABELS, CROP_LABELS, LIGHT_LABELS
from .visual_writing import OVERLAYS, position


def preview(asset):
    with Image.open(asset['path']) as original:
        image=original.convert('RGB')
        image.thumbnail((1024,1024))
        out=BytesIO()
        image.save(out,format='JPEG',quality=85)
    return out.getvalue()


def scene(layout):
    kind=layout['background_kind']
    color=str(layout['background_color']).lower()
    if kind=='light_solid' and re.fullmatch(r'#([0-9a-f]{2})\1\1',color):return '浅灰影棚'
    if kind=='dark_solid' and re.search('metal|金属',color+' '+layout.get('background_note',''),re.I):return '金属深色影棚'
    return {'pure_white':'白底影棚','light_solid':'浅色影棚','dark_solid':'深色影棚'}.get(kind,BACKGROUND_LABELS[kind])


COLOR={'white':'白色','black':'黑色','red':'红色','blue':'蓝色','green':'绿色','grey':'灰色','gray':'灰色',
       'orange':'橙色','pink':'粉色','yellow':'黄色','transparent':'透明','none':'无','multi':'多色'}
FACING={'front':'正面','back':'背面','side':'侧面','three_quarter':'斜侧面','unknown':'朝向依参考图'}


def chinese(value, words=(), fallback='依参考图'):
    if not value:return value
    if re.fullmatch(r'#[0-9a-fA-F]{3,8}',value) or not re.search('[a-zA-Z]',value):return value
    tokens=value.lower().replace('_',' ').replace('-',' ')
    if tokens in COLOR:return COLOR[tokens]
    return '、'.join(dict.fromkeys(label for word,label in words if word in tokens)) or fallback


def visible_layout(layout):
    result={k:v for k,v in layout.items() if k not in ('observed','inferred','categories')}
    for key in ('background_note','light_note','whitespace','background_color'):
        if key in result:result[key]=chinese(result[key],fallback='按实测图核对')
    result['light_direction']=chinese(layout['light_direction'],(('front','正面'),('top','上方'),('left','左侧'),
        ('right','右侧'),('back','后方'),('diffus','漫射'),('flat','均匀'),('none','无方向性')))
    result['people']=[p | {'pose':chinese(p['pose'],(('standing','站立'),('walking','行走'),('sitting','坐姿'),
        ('pocket','手插袋'),('smil','微笑'),('collar','手触衣领'),('profile','侧身')))} for p in layout['people']]
    result['labels']=[label | {k:chinese(label[k]) for k in ('foreground','background','shape')} | {'kind':OVERLAYS[label['kind']]} for label in layout['labels']]
    return result


def arrangement(layout, *, scene_planning=False):
    observed=layout.get('observed','')
    if scene_planning:
        if layout['background_kind']=='graphic' and not layout['people']:
            return '三格信息图' if re.search('three[- ]panel|三格',observed,re.I) else '信息图'
        if len(layout['people'])==2 and re.search('split[- ]screen|双格',observed,re.I):
            return '双格人像，展示两种姿态'
        if len(layout['people'])==1 and any(label['kind']=='selling_point' for label in layout['labels']) and (
                any(label.get('image_box') for label in layout['labels']) or re.search('图示.{0,12}平铺图|细节小图|inset (?:image|photo)',observed,re.I)):
            return '单人画面，保留卖点文字和内嵌小图'
    if len(layout['people'])==2 and re.search(r'split.{0,10}panel|two.{0,10}panel|diptych|双拼|双联|左右拼',observed,re.I):
        if re.search(r'front and three[- ]quarter|正面.{0,4}斜侧面',observed,re.I):
            return '左右双拼，展示正面和斜侧面'
        return '左右双拼，两个展示角度'
    return f"{len(layout['people'])} 个人物画面" if layout['people'] else '无人物'


def bind_slot(n,row,reference,sources,data,observations,idmap,categories,*,modern=True,scene_planning=False):
    sha=sources[reference] if modern and reference else row['sha256']
    layout=observations[sha]
    slot={'position':n,'purpose':layout['purpose'],'required':n<=data['main_image_count'],
          'observation':idmap[sha],'canvas_ratio':data['assets'][sha]['size'],
          'subject_height':layout['subject']['height'],'layout':layout,'categories':categories,
          'reference':reference,'pure_rules':reference is None}
    if modern:return slot | {'source_sha256':sha,'scene':scene(layout),'arrangement':arrangement(layout,scene_planning=scene_planning),'layout':visible_layout(layout)}
    return slot | {'intent':layout['inferred']}


def overlay_spec(labels):
    specs=[]
    commercial=False
    for label in labels:
        if label['kind'] in ('price','promotion','价格','促销'):
            commercial=True
            continue
        tier={'primary':'一级','secondary':'二级','fine_print':'小字','unknown':'层级按图核对'}[label['hierarchy']]
        color=chinese(label['foreground'])
        ratio=label.get('font_height_ratio')
        specs.append('，'.join([position(label['box']),OVERLAYS.get(label['kind'],label['kind']),color,tier]+
                               ([f'字高约画面 {ratio*100:g}%'] if ratio else [])))
    note='原图有价格/促销层，按店铺当期活动另加，不属于风格。' if commercial else ''
    return ('；'.join(specs) or '无风格文字叠加')+'。'+note


def observation_names(data,observations,refs):
    names={}
    counts=Counter()
    numbers={p['id']:n for n,p in enumerate(data['products'],1)}
    for row in data['occurrences']:
        ident=row['product_id']
        counts[ident]+=1
        names.setdefault(row['sha256'],f'商品 {numbers[ident]} 第 {counts[ident]} 张')
    for ref,sha in refs.items():
        names[sha]=f'图位 {int(Path(ref).stem.split("-")[-1])} 参考图'
    ordered=dict.fromkeys(r['sha256'] for r in data['occurrences'] if r['sha256'] in observations)
    return {f'obs-{i:03}':names[sha] for i,sha in enumerate(ordered,1)}


def replace_observations(text,names):
    return re.sub(r'obs-\d+',lambda m:names.get(m[0],m[0]),text)


def measured_scenes(data,observations,sources):
    samples=defaultdict(lambda:defaultdict(list))
    counts=defaultdict(Counter)
    owners={}
    styles={}
    for n,product in enumerate(data['products'],1):
        rows=(r for r in data['occurrences'] if r['product_id']==product['id'] and r['region']=='main')
        title=sources.get(product['id'],{}).get('title') or product.get('title','')
        features=[w for w in ('长款','短款','中长','连帽','立领','宽松','修身','轻薄','加厚','户外','通勤','男','女','儿童') if w in title]
        styles[n]='、'.join(features+[product['category']])
        for pos,row in enumerate(rows,1):
            sha=row['sha256']
            if sha not in observations:continue
            name=scene(observations[sha])
            counts[name][n]+=1
            samples[name][pos].append(sha)
            owners.setdefault((sha,pos),n)
    stats={name:[{'number':n,'product':f'商品 {n}（{styles[n]}）','count':count}
                 for n,count in group.items()] for name,group in counts.items()}
    return samples,stats,owners


def scene_samples(data,observations,sources):
    samples,stats,owners=measured_scenes(data,observations,sources)
    table=['先按目标商品款式选择场景，同一商品各主图位采用所选场景的实测分支。','',
           '| 场景 | 实测商品及款式 | 主图张数 |','|---|---|---|']
    for name,products in stats.items():
        table.append('| '+name+' | '+'；'.join(p['product'] for p in products)+' | '+
                     '、'.join(f"商品 {p['number']} × {p['count']}" for p in products)+' |')
    return samples,'\n'.join(table),owners


def layout_description(layout,size,panel):
    measured=visible_layout(layout)
    poses=('、'.join(dict.fromkeys(p['pose'] for p in measured['people'])) if panel.startswith('左右双拼') else
           '、'.join(FACING[p['facing']]+' '+p['pose'] for p in measured['people']))
    box=measured['subject']
    return (f'画布 {size[0]} × {size[1]}。{panel}'+('（'+poses+'）' if poses else '')+'。'
            +f'主体高占画面 {box["height"]*100:g}%，水平中心在 {(box["x"]+box["width"]/2)*100:g}%，'
            +CROP_LABELS[measured['crop']]+'。')


def description(layout,size):
    measured=visible_layout(layout)
    return (f'采用{scene(layout)}，'+layout_description(layout,size,arrangement(layout))
            +f'采用{LIGHT_LABELS[measured["light_kind"]]}，来光{measured["light_direction"]}。'
            +'文字规格：'+overlay_spec(measured['labels'])+'仅用目标商品已授权的文字与品牌标识，风格图不写价格。')


def brief_materials(data,observations,slots,sources,reference_sources):
    samples,table,owners=scene_samples(data,observations,sources)
    files={}
    linked={sha:path for path,sha in reference_sources.items()}
    for n,slot in slots.items():
        if not slot['required']:continue
        source=slot['source_sha256']
        layout=observations[source]
        choices=dict(samples)
        choices.setdefault(slot['scene'],{})
        lines=['本商品选哪个场景：'+' / '.join(choices),'',f'## 第 {n} 位出图单','',
               '图位参考：'+(f"[参考图](../images/{Path(slot['reference']).name})" if slot['reference'] else '纯规则图位')+'。',
               '参考图实测描述：'+description(layout,slot['canvas_ratio'])]
        for idx,(name,positions) in enumerate(choices.items(),1):
            lines+=['','### '+name,'']
            available=[s for s in positions.get(n,[]) if all(observations[s][key]==layout[key] for key in ('role','purpose'))]
            if name==slot['scene']:sha=source
            elif available:sha=next((s for s in available if s in linked),available[0])
            else:
                nearest=min(positions,key=lambda pos:(all(observations[s]['purpose']!=layout['purpose'] for s in positions[pos]),abs(pos-n),pos))
                sha=next((s for s in positions[nearest] if observations[s]['purpose']==layout['purpose']),positions[nearest][0])
                lines.append(f'该场景无实测，参考商品 {owners[sha,nearest]} 主图第 {nearest} 位。')
            ref=linked.get(sha)
            if not ref:
                ref=f'references/briefs/images/slot-{n:02}-scene-{idx:02}.jpg'
                files[ref]=preview(data['assets'][sha])
            lines.append('![场景参考图]('+('../images/'+Path(ref).name if ref.startswith('references/images/') else 'images/'+Path(ref).name)+')')
            if name!=slot['scene'] and not available:
                lines+=['',f'采用{name}，以所附商品 {owners[sha,nearest]} 主图第 {nearest} 位作为场景参考。只使用目标商品的品牌元素，风格图不写价格。']
            else:lines+=['',description(observations[sha],data['assets'][sha]['size'])]
        files[f'references/briefs/slot-{n:02}.md']=('\n'.join(lines)+'\n').encode()
    return files,table


def brief_evaluations(slots, *, scene_planning=False):
    from .storage import canonical
    return canonical({'evals':[{'id':n,'prompt':(f'按第 {n} 位出图单和套图计划，为目标商品制作本位画面。' if scene_planning else f'按第 {n} 位出图单，为目标商品制作{slot["scene"]}画面。'),
        'expectations':[f'主体高度占画面 {slot["subject_height"]*100:g}%',CROP_LABELS[slot['layout']['crop']],
                        overlay_spec(slot['layout']['labels'])]} for n,slot in slots.items() if slot['required']]}).encode()


def scene_brief_materials(data, observations, slots, sources, reference_sources, adaptation):
    from .visual_scenes import GRAPHIC, SCENE_REFERENCE, replacement, scene_reference
    samples, stats, owners = measured_scenes(data, observations, sources)
    files = {SCENE_REFERENCE: scene_reference(stats, adaptation)}
    linked = {sha: path for path, sha in reference_sources.items()}
    for n, slot in slots.items():
        if not slot['required']:
            continue
        source = slot['source_sha256']
        layout = observations[source]
        own = slot['scene']
        alternate = replacement(slot, adaptation['rows'].get(own))
        # Keep all subject, crop, panel and overlay instructions bound to this slot.
        geometry = layout_description(layout, slot['canvas_ratio'], slot['arrangement'])
        labels = overlay_spec(slot['layout']['labels'])
        fixed = geometry+'文字规格：'+labels+'仅用目标商品已授权的文字与品牌标识，风格图不写价格。'
        ref = slot['reference']
        lines = [f'# 第 {n} 位出图单', '', '## 本图位版式', '',
                 '图位参考：'+(f'[参考图](../images/{Path(ref).name})' if ref else '纯规则图位')+'。', fixed,
                 '', '## 场景选择']
        options = [own, alternate]+[name for name, products in stats.items() if name not in (own, alternate)
                   and (not layout['people'] or len(products)>=2 and name not in (GRAPHIC, '渐变'))]
        for idx, name in enumerate(options):
            if idx == 2:
                lines += ['', '### 其他可选场景']
            heading = ('本位参考图场景：' if idx == 0 else '若不适合本商品，改用：' if idx == 1 else '')+name
            lines += ['', ('#### ' if idx >= 2 else '### ')+heading, '']
            positions = samples.get(name, {})
            sha = source if name == own else None
            if sha is None and positions:
                same = [s for s in positions.get(n, [])
                        if all(observations[s][k]==layout[k] for k in ('role','purpose'))
                        and arrangement(observations[s],scene_planning=True)==slot['arrangement']]
                if same:
                    sha = next((s for s in same if s in linked), same[0])
                else:
                    pos = min(positions, key=lambda p: (all(observations[s]['purpose']!=layout['purpose'] for s in positions[p]), abs(p-n), p))
                    sha = next((s for s in positions[pos] if observations[s]['purpose']==layout['purpose']), positions[pos][0])
                    lines.append(f'本位没有这种场景的同类图，可参考商品 {owners[sha,pos]} 第 {pos} 张。')
            if sha:
                path = linked.get(sha)
                if not path:
                    path = f'references/briefs/images/slot-{n:02}-scene-{idx+1:02}.jpg'
                    files[path] = preview(data['assets'][sha])
                rel = ('../images/' if path.startswith('references/images/') else 'images/')+Path(path).name
                if name!=own:
                    lines.append('这张参考图用于核对背景和光线，人物、拼版和文字沿用本图位版式。')
                lines.append(f'![场景参考图]({rel})')
                light = visible_layout(observations[sha])
                lighting = f'采用{LIGHT_LABELS[light["light_kind"]]}，来光{light["light_direction"]}。'
            else:
                lines.append('店铺没有该场景的实测参考图，沿用本位版式。')
                if ref:
                    lines.append(f'![仅供版式参考](../images/{Path(ref).name})')
                lighting = '采用均匀棚拍柔光。'
            lines += ['', f'采用{name}。'+lighting+fixed]
        files[f'references/briefs/slot-{n:02}.md'] = ('\n'.join(lines)+'\n').encode()
    return files
