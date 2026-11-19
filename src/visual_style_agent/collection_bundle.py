"""Portable whole-album evidence; previews preserve the complete frame, not full resolution."""
from collections import Counter
from io import BytesIO
from pathlib import Path
import hashlib

from PIL import Image,ImageOps

from .collection_design import (validate_collection_observation,validate_collection_structure,
    compile_variant_relationships,verify_snapshot)
from .domain import AgentError
from .storage import canonical,digest


def bundle_collections(store,job,products):
    designs={d['product']['id']:d for d in store.records(job,'collection_designs')}
    inherited=store.get(job,'inherited_collections','current')
    old={r['product_id']:r for r in inherited['bundle']['products']} if inherited else {}
    if not designs and not old:return None,{}
    files={};rows=[]
    for p in products:
        d=designs.get(p['id'])
        if not d:
            row=old.get(p['id'])
            if not row:raise AgentError('Whole-album package must cover every learned product')
            root=Path(inherited['root']).resolve()
            for a in row['assets']:
                path=(root/a['resource']).resolve()
                if not path.is_relative_to(root):raise AgentError('Inherited collection escaped its archive')
                files[a['resource']]=path.read_bytes()
            rows.append(row);continue
        snapshot=store.get(job,'collection_snapshots',d['snapshot_sha256']);verify_snapshot(snapshot)
        if d['missing_asset_ids'] or d['product']['source_url']!=p['source_url'] or d['is_mock']!=p['is_mock']:
            raise AgentError('Collection package coverage or identity differs')
        if digest({k:v for k,v in d.items() if k!='sha256'})!=d['sha256']:raise AgentError('Collection blueprint changed')
        assets=[]
        for a in snapshot['assets']:
            resource='assets/collections/'+a['sha256']+'.jpg'
            if resource not in files:
                with Image.open(a['path']) as im:
                    data=BytesIO();ImageOps.contain(im.convert('RGB'),(1024,1536)).save(data,format='JPEG',quality=90)
                files[resource]=data.getvalue()
            assets.append({k:a[k] for k in ['asset_id','sha256','size','source_role']}|
                {'resource':resource,'preview_sha256':hashlib.sha256(files[resource]).hexdigest()})
        portable={k:v for k,v in d.items() if k not in {'sha256','refinement','qualification','review','revalidation'}}
        rows.append({'product_id':p['id'],'source_design_sha256':d['sha256'],'source_snapshot_sha256':snapshot['sha256'],
            'assets':assets,'occurrences':snapshot['occurrences'],'design':portable,'design_sha256':digest(portable),
            'order_basis':snapshot['order_basis'],'user_accepted':False})
    result={'version':1,'preview_policy':'complete frame, resized to fit 1024x1536; not original resolution',
        'products':rows,'property_sharing_verified':False}
    validate_collections(result,products,lambda name:files[name])
    files['references/collections.json']=canonical(result).encode()
    return result,files


def validate_collections(value,products,read):
    if value.get('version')!=1 or value.get('property_sharing_verified') is not False:raise AgentError('Invalid collection bundle')
    ids=[r['product_id'] for r in value['products']]
    if len(ids)!=len(set(ids)) or set(ids)!={p['id'] for p in products}:raise AgentError('Collection bundle product coverage differs')
    by_id={p['id']:p for p in products}
    for row in value['products']:
        p=by_id[row['product_id']];d=row['design'];assets={a['asset_id']:a for a in row['assets']}
        if (len(assets)!=len(row['assets']) or d['product']['id']!=p['id'] or d['product']['source_url']!=p['source_url']
            or d['is_mock']!=p['is_mock'] or d['missing_asset_ids'] or row['user_accepted'] is not False
            or not row['assets'] or row['assets'][0]['sha256']!=p['sha256']
            or digest(d)!=row['design_sha256']):raise AgentError('Collection bundle identity or design hash differs')
        for a in assets.values():
            if not a['resource'].startswith('assets/collections/') or hashlib.sha256(read(a['resource'])).hexdigest()!=a['preview_sha256']:
                raise AgentError('Collection preview differs from its inventory')
        validate_collection_observation({'is_mock':d['is_mock'],'frames':d['frames']},{'frames':row['assets']})
        occurrences=row['occurrences'];sequence=d['sequence'];counts=d['counts']
        notices=sum(o['source_role']=='notice' for o in occurrences)
        if (len(sequence)!=len(occurrences) or [o['order'] for o in occurrences]!=list(range(1,len(occurrences)+1))
            or len({o['occurrence_id'] for o in occurrences})!=len(occurrences)
            or any(o['asset_id'] not in assets for o in occurrences)
            or any({k:s[k] for k in o}!=o for o,s in zip(occurrences,sequence,strict=True))
            or counts['unique_files']!=len(assets) or counts['observed_assets']!=len(assets)
            or counts['display_occurrences']!=len(occurrences)
            or counts['platform_notice_occurrences']!=notices or counts['product_occurrences']!=len(occurrences)-notices
            or d['role_counts']!=dict(Counter(o['role'] for o in sequence))):
            raise AgentError('Collection counts or source order differs')
        if d.get('structure'):validate_collection_structure(d['structure'],d)
        if d.get('variant_relationships') and d['variant_relationships']!=compile_variant_relationships(d):
            raise AgentError('Collection variant allocation differs')
    return value
