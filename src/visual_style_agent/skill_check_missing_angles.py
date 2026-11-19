import argparse
import json
from pathlib import Path


def check_missing(slots, confirmed):
    report=[]
    for slot in slots:
        missing=sorted(set(slot['required_views'])-set(confirmed))
        report.append({'id':slot['id'],'missing_views':missing,'status':'skip' if missing else 'ready',
            'reason':'缺少已确认的视角：'+'、'.join(missing) if missing else ''})
    return report


if __name__=='__main__':
    parser=argparse.ArgumentParser(description='List slots that lack explicitly confirmed product views.')
    parser.add_argument('slots',type=Path,help='JSON array with id and required_views for each slot')
    parser.add_argument('--confirmed',nargs='*',choices=['front','back','side'],default=[])
    args=parser.parse_args()
    print(json.dumps(check_missing(json.loads(args.slots.read_bytes()),args.confirmed),ensure_ascii=False))
