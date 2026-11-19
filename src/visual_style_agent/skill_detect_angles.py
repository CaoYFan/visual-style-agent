import argparse
import hashlib
import json
from pathlib import Path

from PIL import Image, ImageOps


def inspect(images, split_directory=None, panel_order=None):
    if split_directory and (len(images)!=1 or sorted(panel_order or [])!=['back','front','side']):
        raise ValueError('Confirm one three-panel image and its left-to-right front/back/side order')
    rows=[];seen={}
    for path in images:
        with Image.open(path) as opened:
            photo=ImageOps.exif_transpose(opened).convert('RGB')
        width,height=photo.size
        key=hashlib.sha256(f'{width}x{height}:'.encode()+photo.tobytes()).hexdigest()
        rows.append({'file':str(path),'size':[width,height],'duplicate_of':seen.get(key),
            'possible_three_panel':width/height>=2.4,'angle':'unknown'})
        seen.setdefault(key,str(path))
        if split_directory:
            if width/height<2.4:
                raise ValueError('The image does not have the expected shape for three equal columns')
            split_directory.mkdir(parents=True,exist_ok=True)
            outputs=[split_directory/f'{angle}.png' for angle in panel_order]
            if any(output.exists() for output in outputs):
                raise FileExistsError('Choose a fresh split output directory')
            for index,output in enumerate(outputs):
                photo.crop((index*width//3,0,(index+1)*width//3,height)).save(output)
            rows[-1]['confirmed_panels']={angle:str(output) for angle,output in zip(panel_order,outputs)}
    return rows


if __name__=='__main__':
    parser=argparse.ArgumentParser(description='Inspect image proportions and duplicates. Angle labels must be confirmed by a person.')
    parser.add_argument('images',nargs='+',type=Path)
    parser.add_argument('--split-directory',type=Path)
    parser.add_argument('--panel-order',nargs=3,choices=['front','back','side'])
    args=parser.parse_args()
    print(json.dumps(inspect(args.images,args.split_directory,args.panel_order),ensure_ascii=False))
