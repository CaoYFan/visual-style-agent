import argparse
import json
from pathlib import Path


def check_missing(slots, confirmed):
    report=[]
    for slot in slots:
        missing=sorted(set(slot['required_views'])-set(confirmed))
        review=not missing and slot.get('confirm_view',False)
        report.append({'id':slot['id'],'missing_views':missing,'status':'skip' if missing else 'confirm' if review else 'ready',
            'reason':'缺少已确认的视角：'+'、'.join(missing) if missing else '需人工核对该图位所需视角' if review else ''})
    return report


if __name__=='__main__':
    parser=argparse.ArgumentParser(description='List slots that lack explicitly confirmed product views.')
    group=parser.add_mutually_exclusive_group()
    group.add_argument('legacy_slots',type=Path,nargs='?',help='已有图位 JSON 数组')
    group.add_argument('--slots',type=Path,help='图位蓝本，默认使用包内 references/slots.json')
    parser.add_argument('--confirmed',nargs='*',choices=['front','back','side'],default=[])
    args=parser.parse_args()
    path=args.slots or args.legacy_slots or Path(__file__).resolve().parents[1]/'references'/'slots.json'
    slots=json.loads(path.read_bytes())
    if isinstance(slots,dict):slots=slots['slots']
    print(json.dumps(check_missing(slots,args.confirmed),ensure_ascii=False))
