"""Deterministic visual evidence overlays; no image generation or semantic inference."""
import hashlib
from io import BytesIO

from PIL import Image,ImageDraw


def overlay_bytes(frame,data):
    with Image.open(BytesIO(data)) as source:
        source=source.convert('RGB');source.thumbnail((768,1024))
        width,height=source.size
        canvas=Image.new('RGB',(max(300,width),height+48),'#f4f6f4')
        left=(canvas.width-width)//2;canvas.paste(source,(left,48))
    draw=ImageDraw.Draw(canvas)
    whole=frame.get('coordinate_space')=='source_normalized'
    title={'planned_output_normalized':'FROZEN PLAN (not a pixel measurement)','output_normalized':'OUTPUT ESTIMATE (model observation)'}.get(frame.get('coordinate_space'))
    draw.text((8,7),title or ('FULL SOURCE' if whole else 'CROP ONLY'),fill='#163c30')
    draw.text((8,25),'G garment | M model | L label | red: detail crop',fill='#163c30')
    def rect(box,color,label):
        x=left+box['x']*width;y=48+box['y']*height
        draw.rectangle((x,y,x+box['width']*width,y+box['height']*height),outline=color,width=2)
        draw.text((x+2,y+2),label,fill=color)
    if whole:
        w,h=frame['source_size'];x0,y0,x1,y1=frame['crop']
        rect({'x':x0/w,'y':y0/h,'width':(x1-x0)/w,'height':(y1-y0)/h},'#c32a30','CROP')
    for kind,color,prefix in [('garments','#007d4c','G'),('models','#1868ca','M'),('labels','#b85b00','L')]:
        for index,row in enumerate(frame[kind],1):rect(row if kind=='garments' else row['box'],color,prefix+str(index))
    out=BytesIO();canvas.save(out,'JPEG',quality=90)
    return out.getvalue()


def build_previews(presentation,visual,read):
    files={};index=[]
    if not presentation or presentation['version']<2:return files,index
    for frame in presentation['templates']:
        receipt=visual[frame['product_id']]
        row=next(r for r in receipt['images'] if r['asset_id']==frame['asset_id'])
        field='full_preview' if frame['coordinate_space']=='source_normalized' else 'preview'
        name='assets/layout/'+hashlib.sha256(frame['asset_id'].encode()).hexdigest()+'.jpg'
        data=overlay_bytes(frame,read(frame['product_id'],row[field]));files[name]=data
        index.append({'asset_id':frame['asset_id'],'resource':name,'sha256':hashlib.sha256(data).hexdigest()})
    return files,index
