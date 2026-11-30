"""Bind pilot collections, frozen distillation and the human Skill decision."""
import json
from pathlib import Path
import time

from ..collection_design import freeze_collection
from ..collection_handoff import distill_request
from ..domain import AgentConfig, AgentError
from ..frozen_platform import FrozenPlatform
from ..storage import digest, file_hash, single_task_lock, write_json
from .admission_records import directory, index, put, records, save
from .contract import provenance, validate_product
from .registry import identify, installed


def capture(package, link, manifest, *, failed=False):
    """Incomplete attempts are visible to reviewers but cannot authorize learning."""
    complete = False
    products = []
    sha = None
    if manifest.is_file() and not failed:
        sha = file_hash(manifest)
        doc = json.loads(manifest.read_bytes())
        try:
            if provenance(doc)!=package.stamp or doc.get('collection_dataset_version')!=1:
                raise AgentError('采集包凭据不符')
            frozen = FrozenPlatform({'reference_manifest':str(manifest),'reference_manifest_sha256':sha,
                                     'seed_url':link['canonical_url']})
            for item in frozen.products:
                product = frozen.collect(item['id'])
                snapshot = freeze_collection(product)
                proof = json.loads(Path(product['asset']).with_suffix('.source.json').read_bytes())
                if provenance(proof)!=package.stamp:
                    raise AgentError('商品归档的平台包不符')
                assets = {a['asset_id']:a for a in snapshot['assets']}
                rows = [r | {'region':r['source_role'],'sha256':assets[r['asset_id']]['sha256']} for r in snapshot['occurrences']]
                validate_product(proof,rows)
                products.append({'product_id':identify(product['source_url'])['product_id'],
                                 'source_url':product['source_url'], 'images':[{'role':r['region'],'url':r['source_url'],'label':raw.get('label','')}
                                           for r,raw in zip(rows,proof['media_occurrences'],strict=True)],
                                 'video_count':proof.get('skipped',[]).count('video_cover')})
            complete = (len(products)==doc['target_products'] and not doc.get('insufficient_products'))
        except (AgentError,ValueError,KeyError,OSError):
            complete = False
    campaign = link['product_id'].partition('-')[0]
    key = campaign+'-'+(sha or str(time.time_ns()))
    root = directory(package)
    row = package.stamp | {'capture_id':key,'campaign':campaign,'store':campaign,'is_mock':False,
          'complete':complete,'manifest_sha256':sha,'order_reviewed':False,'products':products,'observed_at':time.time()}
    with single_task_lock(root):
        review = index(root)
        existing = records(root,review,'captures').get(key)
        if existing and existing[1].get('complete')==complete:
            return existing[1]
        save(root,review,'captures',key,row)
        write_json(root/'review.json',review)
    return row


def approved_capture(root, manifest):
    package = installed()['vip']
    manifest = Path(manifest).resolve()
    base = (Path(root)/'platform-pilots'/'vip'/package.sha256).resolve()
    if manifest.name!='reference-set.json' or manifest.parent.parent!=base or not manifest.is_file():
        raise AgentError('请选择当前版本的试采清单')
    sha = file_hash(manifest)
    folder = directory(package)
    for _,row in records(folder,index(folder),'captures').values():
        if (row.get('manifest_sha256')==sha and provenance(row)==package.stamp and row.get('complete') is True
                and row.get('order_reviewed') is True and row.get('is_mock') is False and row.get('reviewer')=='caoyifan'):
            return package,row
    raise AgentError('试采清单已改变或尚未完成审核')


def start(root, project, manifest, config, *, provider_token_limits=False, round_no=0):
    from ..engine import Agent
    manifest = Path(manifest).resolve()
    package, row = approved_capture(root,manifest)
    frozen = FrozenPlatform({'reference_manifest':str(manifest),'reference_manifest_sha256':row['manifest_sha256']})
    collected = package.stamp | {'manifest':str(manifest),'sha256':row['manifest_sha256'],
                'seed_url':frozen.collect('seed')['source_url'],'product_count':len(frozen.products)}
    request = distill_request(collected,config)
    config = AgentConfig.model_validate(request['config'])
    binding = {'capture_id':row['capture_id'],'manifest_sha256':row['manifest_sha256'],**package.stamp}
    job = 'pilot-'+digest([binding,config.model_dump(),round_no])[:24]
    agent = Agent(Path(root)/'platform-pilot-runs'/job,project)
    try:
        if not agent.store.db.execute('SELECT 1 FROM jobs WHERE id=?',(job,)).fetchone():
            agent.create(config,collected['seed_url'],job_id=job,request_extra={'pilot_admission':binding})
        info = agent.store.job(job)
        if info['status'] in ('completed','cancelled','failed'):
            return agent.summary(job)
        if info['status']=='waiting_input' and not (provider_token_limits and info['reason']=='model_output_truncated'):
            return agent.summary(job)
        if provider_token_limits:
            # The signed capture and original config determine the same job and ledger on every invocation.
            from ..model_audit import record
            from ..model_budget import RELAY_OUTPUT_LIMITS
            with single_task_lock(agent.root):
                profiles = (config.vision_model,config.text_model)
                relay = (Path(project)/'services/pi-runner/providers/relay-chat.mjs').resolve()
                if (info['request'].get('pilot_admission')!=binding or not config.learning_only
                        or not config.model_budget or not config.learning_optimization
                        or any(not p or p.model_id not in RELAY_OUTPUT_LIMITS or Path(p.provider_module).resolve()!=relay for p in profiles)):
                    raise AgentError('本轮 token 豁免需要已审核的试采清单和已定价的中转模型')
                grant = {'binding':binding,'output_limits':{p.model_id:RELAY_OUTPUT_LIMITS[p.model_id] for p in profiles}}
                prior = agent.store.get(job,'pilot_token_grant','current')
                if prior and prior!=grant:
                    raise AgentError('试采 token 豁免的清单或模型已变化')
                if not prior:
                    record(agent.store,job,'pilot_token_grant','current',grant)
                    agent.store.event(job,'budget','pilot_token_limits_waived',grant)
        return agent.run(job)
    finally:
        agent.close()


def record_skill(store, job, review, decision):
    binding = store.job(job)['request'].get('pilot_admission')
    if not binding or decision['action'] not in ('approve','reject'):
        return
    package = installed()['vip']
    if provenance(binding)!=package.stamp:
        raise AgentError('待验收的平台包已变化')
    row=store.get(job,'skill_reviews',job+'-'+review['id'])
    if not row or row.get('reviewer')!='caoyifan' or row.get('status')!='decided' or row['decision']['action'] not in ('approve','discard'):
        raise AgentError('请由 caoyifan 在 Skill 审核页导出决定')
    if store.get(job,'learning_release_commands',review['id'])!=decision:raise AgentError('审核决定不匹配')
    confirmation={'reviewer':row['reviewer']}
    put(package,'acceptance',job+'-'+review['id'],binding | {'run_id':job,'passed':decision['action']=='approve',
        'is_mock':review['snapshot']['is_mock'],'skill_sha256':review['snapshot']['artifact']['sha256'],
        'reviewer':confirmation['reviewer'],'reason':decision.get('feedback',''),'review_hash':review['hash']})
