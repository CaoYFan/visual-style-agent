import argparse
import json
import re


def slot_filename(position, title, certainty, reason=''):
    if not 1<=position<=99 or certainty not in ('确定','不确定','跳过'):
        raise ValueError('Invalid position or certainty')
    title=re.sub(r'[^\w\u4e00-\u9fff-]','',title)[:32] or '图位'
    reason=re.sub(r'[^\w\u4e00-\u9fff-]','',reason)[:16]
    name=f'{position:02d}-{title}'
    suffix='.txt' if certainty=='跳过' else '.png'
    return {'marked':f'{name}-{certainty}'+(f'-{reason}' if reason else '')+suffix,
        'clean':None if certainty=='跳过' else name+suffix}


if __name__=='__main__':
    parser=argparse.ArgumentParser(description='Name the marked and clean copies of a product image slot.')
    parser.add_argument('position',type=int,help='图位顺序，1–99')
    parser.add_argument('title',help='图位名称')
    parser.add_argument('certainty',help='图位的确定程度',choices=['确定','不确定','跳过'])
    parser.add_argument('--reason',default='',help='不确定或跳过原因')
    args=parser.parse_args()
    print(json.dumps(slot_filename(args.position,args.title,args.certainty,args.reason),ensure_ascii=False))
