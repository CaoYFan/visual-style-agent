from __future__ import annotations

from .platforms import registry
import json
import re
from pathlib import Path

from .domain import AgentError, NeedsInput, PLATFORM_ACCOUNT_PAUSES, Product
from .storage import canonical, digest, file_hash, run_lock


TMALL_ADAPTER=registry.installed()[registry.LEGACY].spec
COLLECTION_FAILURES={'needs_evidence','platform_timeout','platform_connection','product_unavailable','collection_checkpoint','page_obstructed','page_abnormal'}


def account_resource(run):
    config=run['config'];options=config['platform_options']
    package=registry.for_adapter(config['platform_adapter'])
    if (package and package.config.capabilities.account_hold and config.get('collect_full_reference_set')
        and options.get('account_id') and options.get('source_mode','browser')=='browser' and not options.get('capture_manifest')):
        return 'account:'+options['account_id']
    return None


def capture_complete(store,ident):
    return bool(store.get(ident,'reference_sets','complete'))


def collection_failure(store,run,status,reason):
    return account_resource(run) and not capture_complete(store,run['id']) and (
        status=='failed' or status=='waiting_input' and reason in PLATFORM_ACCOUNT_PAUSES | COLLECTION_FAILURES)


def collection_hold(store,resource):
    row=store.db.execute('SELECT run_id FROM collection_holds WHERE resource=?',(resource,)).fetchone()
    return row[0] if row else None


def has_recovery_hold(store,run):
    resource=account_resource(run)
    return bool(resource and (collection_hold(store,resource)==run['id'] or
        store.get(run['id'],'collection_recovery','workbench_wait') is not None))


def keep_hold(store,run,risk=None):
    if run['config']['platform_options'].get('workbench_live'):
        store.db.execute("INSERT OR IGNORE INTO records VALUES(?, 'collection_recovery', 'workbench_wait', '{}')",
            (run['id'],))
    else:
        store.db.execute('INSERT OR IGNORE INTO collection_holds VALUES(?,?)',(account_resource(run),run['id']))
    if risk and risk.get('status')=='paused' and risk.get('verification_url'):
        requirement={key:risk.get(key) for key in ('verification_url','detected_at')}
        store.db.execute("""INSERT INTO records VALUES(?,?,?,?) ON CONFLICT(job,kind,key) DO UPDATE SET data=excluded.data""",
            (run['id'],'collection_recovery','restriction',canonical(requirement)))


def release_hold(store,ident):
    store.db.execute('DELETE FROM collection_holds WHERE run_id=?',(ident,))
    store.db.execute("DELETE FROM records WHERE job=? AND kind='collection_recovery' AND key='workbench_wait'",(ident,))


def is_resume_checkpoint_error(error):
    return isinstance(error,(KeyError,TypeError,ValueError,OSError,AgentError)) and (
        not isinstance(error,NeedsInput) or error.reason in {'needs_evidence','collection_checkpoint'})


def attempt_options(store,ident,original_directory):
    attempt=store.get(ident,'collection_recovery','attempt',{})
    fresh=attempt.get('fresh_id')
    if fresh:
        root=store.root/'jobs'/ident
        target=root/'collection-attempts'/fresh/'assets'
        if not target.resolve().is_relative_to(root.resolve()):
            raise AgentError('Recovery output escaped its task')
    else:target=Path(original_directory)
    return {'asset_directory':str(target),'require_resume_checkpoint':bool(attempt.get('require_checkpoint'))}


def collect_only(store, run, *, session=None):
    from .adapters import Tools
    from .domain import AgentConfig

    ident = run['id']
    config = AgentConfig.model_validate(run['config'])
    with run_lock(store.root, ident):
        store.check_cancel(ident)
        if not store.db.execute('SELECT 1 FROM jobs WHERE id=?', (ident,)).fetchone():
            with store.node(ident, 'prepare', 'graph', run['snapshot']):
                items = run['snapshot']['items']
                if len(items) != 1 or items[0]['kind'] != 'url' or items[0]['role'] != 'reference':
                    raise AgentError('Collection-only requires exactly one validated Tmall link')
                store.create(ident, run['config'], {
                    'queue_run':ident, 'seed':items[0]['value'], 'target':None,
                    'learning_scope':run['snapshot']['scope'], 'batch_inputs':[items[0] | {'id':'seed'}],
                    'shared_collection_session':True,
                })
        store.status(ident, 'running')
        if not capture_complete(store, ident):
            with store.node(ident, 'collect_set', 'graph', {'seed':store.job(ident)['request']['seed']}):
                tools = Tools(store, ident, config)
                if session is not None:
                    from .page_imports import PRODUCT,copy_product,inventory
                    from .workbench_collection import row_for
                    item=run['snapshot']['items'][0].get('item_id')
                    saved={}
                    if item and store.records(item,PRODUCT):
                        rows,_=inventory(store,row_for(store,item))
                        saved={r['id']:copy_product(r['product'],tools.collection_directory/'manual')
                            for r in rows if r.get('source')=='手动保存' and r['status'] in {'有效','缺详情图'}}
                    session.options.update(collection_job=ident,collection_notice_store=store)
                    result=tools.platform.collect_reference_set(session=session,**({'saved_products':saved} if saved else {}))
                else:
                    result=tools.platform.collect_reference_set()
                products = [Product.model_validate(product).model_dump() for product in result['products']]
                directory = tools.collection_directory.resolve()
                manifest = directory / 'reference-set.json'
                target=config.reference_count+1
                if requests:=config.platform_options.get('supplements'):
                    from .platforms.supplements import merge
                    result=merge(store.root,directory,result,requests,target)
                    store.put(ident,'collection_supplements','current',{'items':result['supplements']})
                    if result['insufficient_products']:
                        raise NeedsInput('needs_references',f"仍需补充 {target-len(result['products'])} 件商品")
                    manifest=directory/'supplemented-reference-set.json'
                    products=[Product.model_validate(p).model_dump() for p in result['products']]
                if result.get('platform',registry.LEGACY)!=registry.LEGACY and len(products)<target:
                    raise NeedsInput('needs_references',f'仍需补充 {target-len(products)} 件同品牌商品')
                expected_count=(1<=len(products)<=target if config.platform_options.get('workbench_live') else len(products)==target)
                if (not expected_count or products[0]['id'] != 'seed'
                    or len({p['source_url'] for p in products}) != len(products)
                    or len({p['id'] for p in products}) != len(products)
                    or len({p['sha256'] for p in products}) != len(products)
                    or any(p['is_mock'] or (p['brand'].casefold().strip() != products[0]['brand'].casefold().strip())
                           or not Path(p['asset']).resolve().is_relative_to(directory)
                           or file_hash(Path(p['asset'])) != p['sha256'] for p in products)):
                    raise AgentError('Collected set differs from its frozen evidence')
                store.check_cancel(ident)
                with store.transaction():
                    store_reference_set(store,ident,products,manifest)
        store.status(ident, 'completed')
    return {'status':'completed'}


def store_reference_set(store,ident,products,manifest):
    receipt={'manifest':str(manifest),'sha256':file_hash(manifest),'product_ids':[p['id'] for p in products]}
    records=[('products',p['id'],p) for p in products]+[('reference_sets','complete',receipt)]
    store.db.executemany('INSERT INTO records VALUES(?,?,?,?) ON CONFLICT(job,kind,key) DO UPDATE SET data=excluded.data',
        [(ident,kind,key,canonical(value)) for kind,key,value in records])
    return receipt


def collect_imported(store,run,record):

    report=Path(record['report'])
    if not report.is_file() or file_hash(report)!=record['report_sha256']:
        raise NeedsInput('collection_checkpoint','Historical source report changed; no collection was started')
    options={'session_directory':str(store.root/'platform-sessions')} | run['config']['platform_options'] | attempt_options(
        store,run['id'],record['directory'])
    options.update(collection_guard=lambda:store.check_cancel(run['id']),collection_job=run['id'],collection_notice_store=store)
    existing=store.get(run['id'],'reference_sets','complete')
    if not existing:
        result=registry.collector(options).collect_reference_set()
        manifest=Path(options['asset_directory'])/'reference-set.json'
        store.put(run['id'],'reference_sets','complete',{'manifest':str(manifest),'sha256':file_hash(manifest),
            'product_ids':[row['id'] for row in result['products']]})
    return {'status':'completed'}


def import_collection(scheduler,directory,config):

    root=directory.resolve()
    report_path=root/'report.json'
    assets=root/'data'/'assets'
    if not report_path.resolve().is_relative_to(root) or assets.resolve()!=assets:
        raise AgentError('Historical report or asset directory escaped the selected dataset')
    try:
        report=json.loads(report_path.read_bytes())
        ident=report['job_id']
        reason=report.get('reason')
        if (report.get('stage')!='references' or report.get('passed') is True or
            reason not in PLATFORM_ACCOUNT_PAUSES | COLLECTION_FAILURES or
            not isinstance(ident,str) or not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_-]{0,95}',ident)):
            raise AgentError('Select an interrupted reference-collection report with its original job ID')
        options={'session_directory':str(scheduler.store.root/'platform-sessions')} | config.platform_options
        candidate=assets/'.reference-set-seed.json'
        if not candidate.resolve().is_relative_to(assets) or not candidate.is_file():
            raise AgentError('Historical seed checkpoint is missing; no task was imported')
        checkpoint=json.loads(candidate.read_bytes())
        binding=checkpoint['binding'];seed=checkpoint['product']
        if set(binding)-{'seed_url','account_id','media_scope','max_images','discovery_scope','media_limit_policy'}:
            raise AgentError('Historical seed checkpoint contains unknown scope fields')
        if binding['account_id']!=options.get('account_id'):
            raise AgentError('Historical collection and authorized configuration use different accounts')
        options={**options,**binding,'asset_directory':str(assets),'shared_collection_session':True}
        for key,value in binding.items():
            if value is None:options.pop(key,None)
        discovery=registry.discovery_path(options.get('platform',registry.LEGACY), options)
        catalog=discovery.with_suffix('.catalog.json')
        for path in (discovery,catalog):
            if not path.resolve().is_relative_to(assets):
                raise AgentError('Historical discovery checkpoint escaped the selected dataset')
        frozen=json.loads(discovery.read_bytes())['binding'] if discovery.is_file() else {}
        catalog_binding=json.loads(catalog.read_bytes())['binding'] if catalog.is_file() else {}
        settings={'discovery_rank':frozen.get('discovery_rank',catalog_binding.get('discovery_rank')),
            'discovery_entry':frozen.get('discovery_entry',catalog_binding.get('discovery_entry','frozen_store')),
            'discovery_count':frozen.get('count',catalog_binding.get('count',config.reference_count)),
            'discovery_pages':catalog_binding.get('pages',options.get('discovery_pages',3)),
            'candidate_limit':catalog_binding.get('limit',options.get('candidate_limit',20))}
        options.update(settings)
        values=config.model_dump()|{'platform_options':options,'collect_full_reference_set':True,'reference_count':settings['discovery_count']}
        if not account_resource({'config':values}) or config.execution=='mock' or options.get('reference_manifest'):
            raise AgentError('Historical recovery requires the authorized live browser collector configuration')
        record={'directory':str(assets),'report':str(report_path),'report_sha256':file_hash(report_path)}
        with scheduler.store.transaction():
            prior=scheduler.store.get(ident,'collection_recovery','import')
            if prior==record:return scheduler.run(ident)
            if prior or scheduler.store.db.execute('SELECT 1 FROM runs WHERE id=? UNION ALL SELECT 1 FROM jobs WHERE id=?',(ident,ident)).fetchone():
                raise AgentError('Historical task ID is already in use')
            if collection_hold(scheduler.store,account_resource({'config':values})):
                raise AgentError('Resolve the existing priority collection for this account before importing another')
            registry.collector(options).validate_reference_resume()
            item={'kind':'url','value':binding['seed_url'],'role':'reference','category':seed['category'],
                'series':seed['series'],'brand':{'name':seed['brand'],'namespace':'tmall'}}
            scheduler.intake.submit({'items':[item],'config':values},key='collection-'+digest(ident)[:20],run_id=ident)
            if not scheduler.store.db.execute('SELECT 1 FROM runs WHERE id=?',(ident,)).fetchone():
                raise AgentError('Historical collection identity could not be registered')
            scheduler.store.db.execute('UPDATE runs SET status=?,reason=? WHERE id=?',('waiting_input',reason,ident))
            scheduler.store.db.execute('INSERT INTO records VALUES(?,?,?,?)',(ident,'collection_recovery','import',canonical(record)))
            registered=scheduler.run(ident)
            keep_hold(scheduler.store,registered,scheduler.account_risk(account_resource(registered),options))
    except (KeyError,TypeError,ValueError,OSError) as error:
        raise AgentError('Historical collection receipt or checkpoint is missing or malformed') from error
    return scheduler.run(ident)
