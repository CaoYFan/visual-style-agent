"""List or select a verified bundled reference; does not call any model."""
import argparse
import hashlib
import json
from pathlib import Path


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    modes=parser.add_mutually_exclusive_group()
    modes.add_argument('--list',action='store_true');modes.add_argument('--id')
    modes.add_argument('--recipes',action='store_true');modes.add_argument('--recipe')
    parser.add_argument('--family');parser.add_argument('--role');parser.add_argument('--people',choices=['yes','no'])
    args=parser.parse_args();root=Path(__file__).resolve().parents[1]
    rows=json.loads((root/'references/templates.json').read_text())['templates']
    def verify(chosen):
        path=(root/chosen['reference_image']).resolve()
        if not path.is_relative_to(root) or hashlib.sha256(path.read_bytes()).hexdigest()!=chosen['reference_sha256']:
            parser.error('Reference image changed or escaped the skill directory')
    if args.recipes or args.recipe:
        recipes=json.loads((root/'references/recipes.json').read_text())
        if args.recipes:
            for recipe in recipes:
                print(json.dumps({k:recipe.get(k) for k in ['id','name','substyle','image_role','source_asset_id']},ensure_ascii=False))
            return
        recipe=next((r for r in recipes if r.get('id')==args.recipe),None)
        if not recipe:parser.error('Unknown recipe ID; use --recipes')
        chosen=next((t for t in rows if t['asset_id']==recipe.get('source_asset_id')),None)
        if not chosen:parser.error('Recipe has no bound source asset')
        verify(chosen)
        rules={r['id']:r for r in json.loads((root/'references/style-rules.json').read_text())['rules']}
        if not recipe.get('rule_ids') or not set(recipe['rule_ids'])<=set(rules):parser.error('Recipe cites unknown rules')
        print(json.dumps({'recipe':recipe,'rules':[rules[k] for k in recipe['rule_ids']],'template':chosen},ensure_ascii=False,indent=2));return
    if args.id:
        chosen=next((t for t in rows if t['asset_id']==args.id),None)
        if not chosen:parser.error('Unknown template ID; use --list')
        verify(chosen)
        print(json.dumps(chosen,ensure_ascii=False,indent=2));return
    for row in rows:
        if args.family and row['family']!=args.family:continue
        if args.role and row['classification']['image_role']!=args.role:continue
        if args.people and bool(row['models'])!=(args.people=='yes'):continue
        print(json.dumps({'id':row['asset_id'],'family':row['family'],'role':row['classification']['image_role'],
            'people':len(row['models']),'reference_image':row['reference_image']},ensure_ascii=False))


if __name__=='__main__':main()
