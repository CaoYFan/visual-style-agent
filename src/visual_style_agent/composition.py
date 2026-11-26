"""Deterministic, receipt-bound label rendering and source-mask composition."""
from pathlib import Path
from PIL import Image,ImageColor,ImageDraw,ImageFont,ImageChops,ImageOps
from .domain import AgentError,NeedsInput
from .storage import atomic_write,digest,file_hash,write_json


def color(value):
    value={'白色':'white','黑色':'black','蓝色':'blue','红色':'red','灰色':'gray','透明':'transparent'}.get(value,value)
    if value=='transparent':return None
    try:return ImageColor.getrgb(value)
    except (ValueError,TypeError) as error:raise NeedsInput('label_design','Label color must be a known color or #hex, not an unmeasured guess') from error


def draw_labels(canvas,selection):
    if not selection['presentation']['labels']:return []
    font_asset=selection.get('font')
    if not font_asset or file_hash(Path(font_asset['path']))!=font_asset['sha256']:raise AgentError('Frozen font changed')
    draw=ImageDraw.Draw(canvas);layers=[]
    for label in selection['presentation']['labels']:
        if label['font_weight']=='unknown' or label['hierarchy']=='unknown':raise NeedsInput('label_design','Label weight and hierarchy must be measured before rendering')
        b=label['box'];x=round(b['x']*canvas.width);y=round(b['y']*canvas.height);w=round(b['width']*canvas.width);h=round(b['height']*canvas.height)
        ratio=label['font_height_ratio']
        if ratio is None or ratio<=0:raise NeedsInput('label_design','A measured font-height ratio is required')
        font=ImageFont.truetype(font_asset['path'],max(1,round(ratio*canvas.height)))
        foreground=color(label['foreground']);background=color(label['background'])
        if foreground is None:raise NeedsInput('label_design','Text foreground cannot be transparent')
        shape=label['shape'].casefold().strip()
        if shape in {'rectangle','rect','矩形','方形'}:method=draw.rectangle
        elif shape in {'rounded_rectangle','rounded rectangle','圆角矩形'}:method=draw.rounded_rectangle
        elif shape in {'ellipse','circle','椭圆','圆形'}:method=draw.ellipse
        elif shape in {'text','none','纯文字','无底色'}:method=None
        else:raise NeedsInput('label_design','This label shape needs an explicit supported design; no shape was guessed')
        stroke=1 if label['font_weight']=='bold' else 0
        padding=max(1,round(min(w,h)*.06))
        italic=label.get('font_style')=='italic'
        slant=round(font.size*.25) if italic else 0
        available=w-2*padding-2*stroke-slant
        lines=[]
        for paragraph in label['text'].split('\n'):
            line=''
            for char in paragraph:
                if draw.textlength(line+char,font=font)>available:
                    if not line:raise NeedsInput('label_overflow','A label glyph is wider than its frozen box')
                    lines.append(line);line=char
                else:line+=char
            lines.append(line)
        line_height=max(max(1,(b:=font.getbbox(line or 'Ag',stroke_width=stroke))[3]-b[1]) for line in lines);spacing=max(1,round(line_height*.15))
        text_height=len(lines)*line_height+max(0,len(lines)-1)*spacing
        if w<=2*padding or text_height>h-2*padding:raise NeedsInput('label_overflow','Approved label text overflows its frozen box; it was not truncated')
        radius=round(min(w,h)*.2) if method==draw.rounded_rectangle else None
        if method and background is not None:method((x,y,x+w,y+h),fill=background,**({'radius':radius} if radius is not None else {}))
        cursor=y+padding
        for line in lines:
            length=draw.textlength(line,font=font)+slant
            left=x+padding if label['alignment']=='left' else x+(w-length)/2 if label['alignment']=='center' else x+w-padding-length if label['alignment']=='right' else None
            if left is None:raise NeedsInput('label_design','Choose an explicit label alignment')
            if italic and line:
                glyphs=Image.new('L',(max(1,round(length))+2*stroke+2,line_height+2*stroke+2))
                ImageDraw.Draw(glyphs).text((stroke,stroke),line,font=font,fill=255,anchor='lt',stroke_width=stroke)
                glyphs=glyphs.transform(glyphs.size,Image.Transform.AFFINE,
                    (1,.25,-slant,0,1,0),resample=Image.Resampling.BICUBIC)
                canvas.paste(foreground,(round(left),cursor),glyphs)
            else:
                draw.text((round(left),cursor),line,font=font,fill=foreground,anchor='lt',stroke_width=stroke)
            cursor+=line_height+spacing
        layers.append({'box_pixels':[x,y,w,h],'text':label['text'],'font_sha256':font_asset['sha256'],'font_size':font.size,
                       'alignment':label['alignment'],**({'font_style':label['font_style']} if 'font_style' in label else {}),'shape':shape,'line_count':len(lines),'corner_radius_px':radius,
                       'font_match_verified':False,'note':'Configured local font; rounded corner radius uses a fixed 20% of the shorter edge, not a source measurement'})
    return layers


def validate_design(selection,width,height):
    draw_labels(Image.new('RGB',(width,height),'white'),selection)


def foreground(target,mask_asset):
    with Image.open(target['path']) as image:source=image.convert('RGB')
    with Image.open(mask_asset['path']) as image:
        if 'A' in image.getbands() and image.getchannel('A').getextrema()!=(255,255):
            raise NeedsInput('target_mask','Use an opaque grayscale mask with white foreground and black background')
        rgb=image.convert('RGB');r,g,b=rgb.split()
        if rgb.size!=source.size or ImageChops.difference(r,g).getbbox() or ImageChops.difference(r,b).getbbox():
            raise NeedsInput('target_mask','Mask must be source-sized grayscale, with white foreground and black background')
        mask=r.copy()
    box=mask.getbbox()
    if not box:raise NeedsInput('target_mask','Foreground mask is empty')
    return source,mask,box


def compose(store,job,key,selection,target,width,height,is_mock,base=None):
    identity={'selection':selection,'target':target,'width':width,'height':height,'base':base,'renderer_version':1}
    for asset in [target]+([*base['outputs']] if base else [])+[selection[k] for k in ('reference','mask','background','font') if k in selection]:
        if asset and file_hash(Path(asset['path']))!=asset['sha256']:raise AgentError('Composition input changed')
    previous=store.get(job,'compositions',key)
    if previous:
        if previous['input_hash']!=digest(identity):raise AgentError('Composition identity changed')
        for row in previous['result']['outputs']:
            if file_hash(Path(row['path']))!=row['sha256']:raise AgentError('Composition output changed')
        return previous['result'],previous
    validate_design(selection,width,height)
    transform=None
    if base:
        if len(base['outputs'])!=1:raise AgentError('Controlled composition currently requires one output')
        with Image.open(base['outputs'][0]['path']) as image:canvas=image.convert('RGB')
        if canvas.size!=(width,height):raise AgentError('Base image size changed')
    else:
        source,mask,box=foreground(target,selection['mask'])
        area=selection['presentation']['garments'][0];region=(max(1,round(area['width']*width)),max(1,round(area['height']*height)))
        source=source.crop(box);mask=mask.crop(box)
        scale=min(region[0]/source.width,region[1]/source.height);size=(max(1,round(source.width*scale)),max(1,round(source.height*scale)))
        source=source.resize(size,Image.Resampling.LANCZOS);mask=mask.resize(size,Image.Resampling.LANCZOS)
        if 'background' in selection:
            with Image.open(selection['background']['path']) as image:canvas=ImageOps.fit(image.convert('RGB'),(width,height))
        else:canvas=Image.new('RGB',(width,height),color(selection['background_color']))
        x=round(area['x']*width+(region[0]-size[0])/2);y=round(area['y']*height+(region[1]-size[1])/2)
        canvas.paste(source,(x,y),mask)
        transform={'source_mask_bbox':list(box),'scale':scale,'offset':[x,y],'output_size':list(size),'method':'source RGB with grayscale alpha; no garment synthesis'}
        transform['actual_box']={'x':x/width,'y':y/height,'width':size[0]/width,'height':size[1]/height}
        transform['planned_box']=area
    layers=draw_labels(canvas,selection)
    directory=store.root/'jobs'/job/'compositions'/key;path=directory/'output-1.png'
    from io import BytesIO
    data=BytesIO();canvas.save(data,'PNG');atomic_write(path,data.getvalue())
    result={'outputs':[{'path':str(path),'sha256':file_hash(path),'is_mock':is_mock}],'is_mock':is_mock}
    receipt={'id':key,'input_hash':digest(identity),'inputs':identity,'result':result,'layers':layers,'transform':transform,
             'remote_image_calls':0,'is_mock':is_mock}
    write_json(directory/'receipt.json',receipt);store.put(job,'compositions',key,receipt)
    return result,receipt
