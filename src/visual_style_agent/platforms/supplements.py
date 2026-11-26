"""Resolve manual references independently and retain an immutable primary collection."""
import json
import os
from pathlib import Path

from ..collection_design import freeze_collection
from ..domain import AgentError, NeedsInput, ProductUnavailable
from ..intake import normalized
from ..storage import digest, file_hash, write_json
from .accounts import choose
from .admission import missing_evidence
from .contract import provenance, validate_product
from .registry import LEGACY, installed, pinned, resolve


def selection(root, platform, ident=None):
    if platform!=LEGACY:
        return choose(root,platform,ident)
    from ..browser_session import session_status
    directory=Path(os.environ.get('VSA_COLLECTOR_PROFILE') or os.environ.get('VSA_TMALL_PROFILE','.browser-profiles/tmall-main')).resolve()
    binding=directory/'account-binding.json'
    if not binding.is_file():raise NeedsInput('login','请在天猫工作台核对专用账号')
    account=json.loads(binding.read_bytes()).get('account_id')
    options={'account_id':account,'profile_directory':str(directory),'session_directory':str(Path(root)/'platform-sessions')}
    if not account or session_status(options).get('status')!='authenticated':
        raise NeedsInput('login','请在天猫工作台核对专用账号')
    return options


def prepare(values, root):
    if not isinstance(values,list) or len(values)>5:raise AgentError('最多补充五条商品链接')
    rows=[]
    for value in values:
        if not isinstance(value,str) or len(value)>8192:raise AgentError('补充商品链接格式无效')
        try:
            link=resolve(value.strip())
            package=installed()[link['platform']]
            row=link | package.stamp
            if os.environ.get(package.config.live_env)!='1' or missing_evidence(package):
                row['reason']='平台未开放'
            else:
                selected=selection(root,package.config.id)
                row.update(account_id=selected['account_id'],profile_id=Path(selected['profile_directory']).name)
        except (AgentError,ValueError) as exc:
            row={'reason':str(exc)}
        rows.append(row)
    return rows


def merge(root, directory, primary, requests, target):
    seed=primary['products'][0]
    reports=[]
    extra=[]
    archives=[]
    seen={resolve(p['source_url'])['canonical_id'] for p in primary['products']}
    hashes={p['sha256'] for p in primary['products']}
    for index,request in enumerate(requests,1):
        report={'position':index,'canonical_id':request.get('canonical_id')}
        reports.append(report)
        if request.get('reason'):
            report['reason']=request['reason']
            continue
        try:
            package=pinned(request)
            if missing_evidence(package) or os.environ.get(package.config.live_env)!='1':raise AgentError('平台未开放')
            session=selection(root,package.config.id,request.get('profile_id'))
            if session['account_id']!=request['account_id']:raise NeedsInput('login','专用账号身份已变化')
            ident=request['canonical_id']
            if ident in seen:raise AgentError('补充商品重复')
            assets=directory/'supplements'/digest(ident)
            options=session | package.stamp | {'asset_directory':str(assets),'seed_url':request['canonical_url'],
                                                'collection_dataset_version':1,'media_scope':'full'}
            product=package.factory()(options).collect('seed') | {'id':ident}
            if normalized(product['brand'])!=normalized(seed['brand']):raise AgentError('补充商品品牌与种子不符')
            if not Path(product['asset']).resolve().is_relative_to(assets.resolve()):raise AgentError('补充商品素材越界')
            if resolve(product['source_url'])['canonical_id']!=ident:raise AgentError('补充商品身份不一致')
            source=Path(product['asset']).with_suffix('.source.json')
            raw=json.loads(source.read_bytes())
            if provenance(raw)!=package.stamp:raise AgentError('补充商品平台包凭据不符')
            if product['sha256'] in hashes:raise AgentError('补充商品主图重复')
            snapshot=freeze_collection(product)
            pixels={row['asset_id']:row['sha256'] for row in snapshot['assets']}
            rows=[row | {'region':region(row['source_role']),'sha256':pixels[row['asset_id']]} for row in snapshot['occurrences']]
            validate_product(raw,rows)
            extra.append(product)
            archives.append({'product_id':ident,'manifest':str(source),'sha256':file_hash(source)})
            seen.add(ident)
            hashes.add(product['sha256'])
            report['accepted']=True
        except (AgentError,ProductUnavailable,ValueError,OSError) as exc:report['reason']=str(exc)
    products=[seed,*extra,*primary['products'][1:]][:target]
    selected={Path(product['asset']).with_suffix('.source.json') for product in products}
    result=primary | {'products':products,'product_archives':[row for row in primary['product_archives']+archives
                                                               if Path(row['manifest']) in selected],
                      'canonical_ids':[resolve(p['source_url'])['canonical_id'] for p in products],
                      'supplements':reports,'insufficient_products':len(products)<target,
                      'distinct_primary_hashes':len({p['sha256'] for p in products})}
    write_json(directory/'supplemented-reference-set.json',result)
    return result


def region(role):
    if role in {'main','gallery','thumbnail'}:return 'main'
    if role=='skc':return 'sku'
    return role
