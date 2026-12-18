"""Build and render per-run overlays from measured labels and target evidence."""
import base64
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageDraw, ImageOps, UnidentifiedImageError

from .composition import color, draw_labels
from .domain import AgentError, FrameBox, NeedsInput
from .storage import atomic_write, digest, file_hash


def frozen_asset(root, data, *, font=False):
    folder = root/'intake'/'skill-layers'
    if font:
        raw = Path(data).read_bytes()
        suffix = Path(data).suffix
    else:
        try:
            raw = base64.b64decode(data, validate=True)
            if len(raw)>5_000_000:raise ValueError('image exceeds 5 MB')
            with Image.open(BytesIO(raw)) as source:
                if source.format not in {'PNG','JPEG','WEBP'} or source.width*source.height>20_000_000:
                    raise ValueError('invalid overlay format or dimensions')
                out = BytesIO()
                source.convert('RGBA').save(out,format='PNG')
                raw = out.getvalue()
        except (ValueError, TypeError, UnidentifiedImageError, OSError, Image.DecompressionBombError) as error:
            raise AgentError('叠加素材须为不超过 5 MB 的 PNG、JPEG 或 WebP。') from error
        suffix = '.png'
    from hashlib import sha256
    ident = sha256(raw).hexdigest()
    path = folder/(ident+suffix)
    if not path.exists():atomic_write(path,raw)
    if file_hash(path)!=ident:raise AgentError('冻结的叠加素材已变更。')
    return {'path':str(path),'sha256':ident}


# 未配置 label_font 时按系统查找可排中文的字体：macOS、Linux、Windows 依次尝试，避免只能在 Mac 上出图。
DEFAULT_LABEL_FONTS = ('/System/Library/Fonts/STHeiti Medium.ttc','/System/Library/Fonts/PingFang.ttc',
                       '/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc','/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc',
                       '/usr/share/fonts/truetype/wqy/wqy-microhei.ttc','C:/Windows/Fonts/msyh.ttc','C:/Windows/Fonts/simhei.ttf')


def default_label_font():
    return next((Path(p) for p in DEFAULT_LABEL_FONTS if Path(p).is_file()),Path(DEFAULT_LABEL_FONTS[0]))


def overlay_inputs(root, body, config, album=None):
    content = body.get('overlays', {})
    if not isinstance(content,dict) or set(content)-{'selling_points','logo','illustration','use_detected','review_detected','swatches','disabled'}:
        raise AgentError('叠加资料字段无效。')
    points = content.get('selling_points',[])
    if not isinstance(points,list) or len(points)>12 or any(not isinstance(t,str) or not t.strip() or len(t)>160 for t in points):
        raise AgentError('卖点应为最多 12 条、每条 160 字以内的文字。')
    flags = content.get('use_detected',True)
    review = content.get('review_detected',False)
    if type(flags) is not bool or type(review) is not bool:raise AgentError('识别文案选项无效。')
    swatches = content.get('swatches',[])
    if not isinstance(swatches,list) or len(swatches)>12 or any(not isinstance(row,dict) or set(row)!={'name','data'}
                                                               or not isinstance(row['name'],str) or not row['name'].strip()
                                                               for row in swatches):
        raise AgentError('色块须绑定对应色款的目标素材。')
    disabled = content.get('disabled',[])
    known = {f"{slot['occurrence_id']}:{index}" for slot in (album or {}).get('slots',[])
             for index in range(len(slot['elements']))}
    if not isinstance(disabled,list) or any(not isinstance(ident,str) or ident not in known for ident in disabled):
        raise AgentError('停用的叠加位不属于当前参考相册。')
    result = {'selling_points':[text.strip() for text in points], 'use_detected':flags,'review_detected':review,
              'disabled':list(dict.fromkeys(disabled)),
              'swatches':[{'name':row['name'].strip(),'asset':frozen_asset(root,row['data'])} for row in swatches]}
    for kind in ('logo','illustration'):
        if kind in content:result[kind]=frozen_asset(root,content[kind])
    font_path = Path(config.label_font) if config.label_font else default_label_font()
    if font_path.is_file():result['font']=frozen_asset(root,font_path,font=True)
    return result


def detected_copy(rows, target):
    result = []
    for row in rows:
        try:
            if not isinstance(row,dict) or set(row)!={'text','box'}:
                continue
            text = row['text']
            box = FrameBox.model_validate(row['box']).model_dump()
            if not isinstance(text,str) or not text.strip() or len(text)>160:
                continue
        except (ValueError, TypeError):
            continue
        result.append({'text':text.strip(),'source':'recognized','asset_sha256':target,'box':box})
    return result


def confirm_detected_copy(preview, decision):
    if not isinstance(decision,dict) or set(decision)!={'hash','points'} or decision['hash']!=preview['hash']:
        raise AgentError('识别文案已变化，请刷新。')
    points = decision['points']
    if not isinstance(points,list) or len(points)!=len(preview['points']) or any(
            point is not None and (not isinstance(point,str) or not point.strip() or len(point)>160) for point in points):
        raise AgentError('请为每条识别文案提交保留、修改或删除。')
    kept = []
    edited = []
    for point, original in zip(points,preview['points'],strict=True):
        if point is None:continue
        if point.strip()==original['text']:
            kept.append({'text':original['text'],'box':original['box']})
        else:edited.append(point.strip())
    return kept, edited


def fill_layers(frame, request, analysis, *, occurrence='', target=None):
    content = request['overlays']
    disabled = set(content.get('disabled',[]))
    labels = [label for index,label in enumerate(frame.get('labels', [])) if f'{occurrence}:{index}' not in disabled]
    points = [{'text':text,'source':'provided'} for text in content['selling_points']]
    if content['use_detected']:
        explicit = {point['text'] for point in points}
        points.extend(row for row in detected_copy(analysis.get('visible_selling_points',[]),request['target_sha256'])
                      if row['text'] not in explicit)
    layers = []
    cards = [row for row in labels if row['kind'] in {'selling_point','annotation'}
             and not any(term in (row.get('text') or '') for term in ('调色盘','多色','颜色可选'))]
    for row, point in zip(cards,points):
        label = {k:v for k,v in row.items() if k!='text'}|{'text':point['text']}
        bg = color(label['background'])
        box = label['box']
        if bg and label['shape'].casefold() in {'rectangle','rect','矩形','方形',
                                                 'rounded_rectangle','rounded rectangle','圆角矩形','ellipse','circle','椭圆','圆形'}:
            layers.append({'kind':'shape','box':box,'shape':label['shape'],'fill':label['background'],
                           'radius':label.get('corner_radius_ratio'),'opacity':1 if label.get('opacity') is None else label['opacity']})
            label.update(background='transparent',shape='text')
        has_picture = not layers or all(layer['kind']!='image' for layer in layers)
        illustration = content.get('illustration') if has_picture else None
        crop = None
        if not illustration and target and analysis.get('texture_box') and any(term in point['text'] for term in ('面料','纹理','织物','鸭绒')):
            illustration,crop=target,analysis['texture_box']
        diagram = 'water_drops' if '防泼水' in point['text'] and not illustration else None
        if (illustration or diagram) and box['width']>=0.18:
            size = min(box['width']*.22,box['height']*.8)
            icon_box = row.get('image_box') or {'x':box['x']+box['width']*.04,'y':box['y']+(box['height']-size)*.5,'width':size,'height':size}
            layers.append({'kind':'image','box':icon_box,'asset':illustration,'diagram':diagram,'content':point,
                           **({'crop':crop} if crop else {})})
            offset = size+box['width']*.08
            if not row.get('image_box'):label['box']=box|{'x':box['x']+offset,'width':box['width']-offset}
        layers.append({'kind':'text','box':label['box'],'label':label,'font':content.get('font'),'content':point})
    logos = [row for row in labels if row['kind']=='brand']
    if logos and content.get('logo'):
        layers.append({'kind':'logo','box':logos[0]['box'],'asset':content['logo']})
    palettes = [row for row in labels if row['kind']=='swatch' or any(term in (row.get('text') or '') for term in ('调色盘','多色','颜色可选'))]
    if palettes and content.get('swatches'):
        allowed = set(request['colors'])
        swatches = list({row['name']:row for row in content['swatches'] if row['name'] in allowed}.values())
        if swatches:
            layers.append({'kind':'swatch','box':palettes[0]['box'],'colors':swatches[:palettes[0].get('swatch_capacity',4)]})
    return layers


def _px(box, canvas):
    box = FrameBox.model_validate(box).model_dump()
    return tuple(round(v * n) for v,n in zip((box['x'],box['y'],box['width'],box['height']),(*canvas.size,*canvas.size)))


def _pixels(asset):
    path = Path(asset['path'])
    if file_hash(path)!=asset['sha256']:raise AgentError('冻结的叠加素材已变更。')
    with Image.open(path) as source:return source.convert('RGBA')


def render_layers(canvas, layers):
    canvas = canvas.convert('RGBA')
    receipts = []
    for layer in layers:
        kind = layer['kind']
        x,y,w,h = _px(layer['box'],canvas)
        if min(w,h)<1:raise NeedsInput('label_design','叠加图层在输出画布上没有可用面积。')
        if kind=='text':
            if not layer.get('font'):raise NeedsInput('label_font','缺少可用的本地排版字体。')
            draw_labels(canvas,{'presentation':{'labels':[layer['label']]},'font':layer['font']})
        else:
            patch=Image.new('RGBA',(w,h))
            draw=ImageDraw.Draw(patch)
            if kind=='shape':
                rgba=Image.new('RGBA',(1,1),color(layer['fill'])).getpixel((0,0))[:3]+(round(255*layer['opacity']),)
                bounds=(0,0,w-1,h-1)
                shape=layer['shape'].casefold()
                if shape in {'rounded_rectangle','rounded rectangle','圆角矩形'}:
                    if layer['radius'] is None:raise NeedsInput('label_design','该圆角卡片缺少已测量的圆角参数。')
                    draw.rounded_rectangle(bounds,radius=round(layer['radius']*min(w,h)),fill=rgba)
                elif shape in {'ellipse','circle','椭圆','圆形'}:draw.ellipse(bounds,fill=rgba)
                else:draw.rectangle(bounds,fill=rgba)
            elif kind=='swatch':
                colors=layer['colors'];width=w/len(colors)
                for i,row in enumerate(colors):
                    sample = _pixels(row['asset'])
                    mid = sample.crop((sample.width//3,sample.height//3,max(sample.width//3+1,sample.width*2//3),
                                       max(sample.height//3+1,sample.height*2//3)))
                    value=mid.resize((1,1),Image.Resampling.BOX).getpixel((0,0))
                    draw.rounded_rectangle((round(i*width),0,max(round(i*width),round((i+.86)*width)-1),h-1),
                                           radius=max(0,round(min(width,h)*.12)),fill=value)
            elif kind in {'logo','image'} and layer.get('asset'):
                source=_pixels(layer['asset'])
                if layer.get('crop'):
                    cx,cy,cw,ch=_px(layer['crop'],source)
                    if min(cw,ch)<1:raise NeedsInput('label_design','源图局部过小。')
                    source=source.crop((cx,cy,cx+cw,cy+ch))
                value=ImageOps.contain(source,(w,h))
                patch.alpha_composite(value,((w-value.width)//2,(h-value.height)//2))
            elif kind=='image' and layer.get('diagram')=='water_drops':
                draw.polygon([(w*.5,h*.07),(w*.25,h*.58),(w*.75,h*.58)],fill='#3b8ab4')
                draw.ellipse((w*.25,h*.31,w*.75,h*.91),fill='#3b8ab4')
                draw.ellipse((w*.38,h*.43,w*.49,h*.59),fill='#e2f5ff')
            else:raise AgentError('Unsupported overlay layer')
            canvas.alpha_composite(patch,(x,y))
        receipts.append({'kind':kind,'box_pixels':[x,y,w,h],'input_sha256':digest(layer),
                         **({'content':layer['content']} if 'content' in layer else {}),
                         **({'source':'生成示意'} if layer.get('diagram') else {})})
    return canvas, receipts


def preflight_layers(layers,width,height):
    if layers:render_layers(Image.new('RGBA',(width,height)),layers)


def compose_album(store,job,key,base,layers):
    asset, = base['outputs']
    source = _pixels(asset)
    rendered, receipt = render_layers(source,layers)
    path=store.root/'jobs'/job/'compositions'/key/'output-1.png'
    output=BytesIO()
    rendered.convert('RGB').save(output,format='PNG')
    from hashlib import sha256
    expected=sha256(output.getvalue()).hexdigest()
    value={'id':key,'base':base['outputs'],'layers':receipt,'plan_sha256':digest(layers),
           'outputs':[{'path':str(path),'sha256':expected,'is_mock':base['is_mock']}]}
    prior=store.get(job,'album_compositions',key)
    if prior and (prior!=value or file_hash(path)!=expected):raise AgentError('Frozen album composition changed')
    if not prior:
        atomic_write(path,output.getvalue())
        store.put(job,'album_compositions',key,value)
    return {'outputs':value['outputs'],'is_mock':base['is_mock']},value
