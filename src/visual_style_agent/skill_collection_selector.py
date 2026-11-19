"""Read one verified whole-album blueprint from an exported skill, without model calls."""
import argparse
import hashlib
import json
from pathlib import Path


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    group=parser.add_mutually_exclusive_group();group.add_argument('--list',action='store_true');group.add_argument('--id')
    parser.add_argument('--asset');args=parser.parse_args();root=Path(__file__).resolve().parents[1]
    data=(root/'references/collections.json').read_bytes();provenance=json.loads((root/'references/provenance.json').read_text())
    if hashlib.sha256(data).hexdigest()!=provenance.get('collections_sha256'):parser.error('Collection blueprint changed')
    bundle=json.loads(data)
    if not args.id:
        for row in bundle['products']:
            print(json.dumps({'id':row['product_id'],'counts':row['design']['counts'],'variants':row['design'].get('variants',[])},ensure_ascii=False))
        return
    row=next((p for p in bundle['products'] if p['product_id']==args.id),None)
    if row is None:parser.error('Unknown product blueprint; use --list')
    chosen=[a for a in row['assets'] if not args.asset or a['asset_id']==args.asset]
    if not chosen:parser.error('Unknown asset within this product blueprint')
    for a in chosen:
        path=(root/a['resource']).resolve()
        if not path.is_relative_to(root) or hashlib.sha256(path.read_bytes()).hexdigest()!=a['preview_sha256']:
            parser.error('Collection image changed or escaped the skill directory')
    print(json.dumps({'blueprint':row,'selected_assets':chosen,'preview_policy':bundle['preview_policy']},ensure_ascii=False,indent=2))


if __name__=='__main__':main()
