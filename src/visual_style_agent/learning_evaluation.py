"""Holdout evaluation receipts and promotion gate; no model or image side effects."""
from math import ceil
import math
from pathlib import Path

from .domain import AgentError,NeedsInput
from .storage import digest,file_hash


def promotion(current,previous=None):
    issues=[]
    if previous:
        if set(current)!=set(previous):return {'passed':False,'issues':['Score dimensions differ']}
        if sum(current.values())<sum(previous.values()):issues.append('Total score decreased')
        issues.extend(dim+' decreased by more than 0.5' for dim in current if previous[dim]-current[dim]>0.5)
    return {'passed':not issues,'issues':issues}


def record_evaluation(store,job,artifact_sha256,data):
    """Import measured scores bound to real generation jobs and verified pixels.

    Evaluation rendering remains a separately authorized production operation;
    learning_only cannot acquire image permissions through this command.
    """
    from .skills import load_skill
    config=store.job(job)['config'];policy=config.get('learning_optimization')
    if not policy:raise AgentError('Evaluation requires a frozen production learning policy')
    artifacts=store.records(job,'skill_artifacts');artifact=next((a for a in artifacts if a['sha256']==artifact_sha256),None)
    if not artifact:raise AgentError('Unknown evaluation artifact')
    loaded=load_skill(artifact);training={p['id'] for p in loaded['reference_index']}
    manifest={'product_ids':policy['eval_product_ids'],'source_hashes':policy['eval_source_hashes']}
    if len(set(manifest['product_ids'])) not in {2,3} or len(set(manifest['source_hashes']))<2:
        raise AgentError('Freeze 2-3 holdout products and their source hashes before evaluation')
    if training&set(manifest['product_ids']):raise AgentError('Evaluation products overlap learning')
    if data.get('eval_set_sha256')!=digest(manifest):raise AgentError('Evaluation set version differs')
    samples=data.get('samples',[]);dimensions=set(policy['dimensions']);humans=0;values={d:[] for d in dimensions};seen=set();calibration=[]
    if not samples:raise AgentError('Evaluation samples are missing')
    for sample in samples:
        ident=sample['product_id']
        if ident not in manifest['product_ids'] or sample.get('source_sha256') not in manifest['source_hashes']:raise AgentError('Sample is outside the frozen holdout')
        generation=store.job(sample['generation_job']);request=generation['request']
        if request.get('target_hash')!=sample['source_sha256']:raise AgentError('Generated target is not the frozen holdout source')
        if request.get('skill_artifact',{}).get('sha256')!=artifact_sha256:raise AgentError('Generation did not use this fixed skill')
        outputs=[o for row in store.db.execute("SELECT result FROM stages WHERE job=? AND task='generate' AND status='succeeded'",(sample['generation_job'],))
            for o in __import__('json').loads(row['result']).get('outputs',[])]
        output=next((o for o in outputs if o['sha256']==sample['output_sha256']),None)
        if generation['config']['execution']=='mock' or not output or file_hash(Path(output['path']))!=sample['output_sha256']:
            raise AgentError('Evaluation requires verified real generated pixels')
        if sample['output_sha256'] in seen:raise AgentError('Repeated evaluation output')
        seen.add(sample['output_sha256'])
        llm=sample['llm_scores'];human=sample.get('human_scores')
        for scores in [llm]+([human] if human is not None else []):
            if set(scores)!=dimensions or any(type(v) not in {int,float} or not math.isfinite(v) or not 1<=v<=5 for v in scores.values()):raise AgentError('Scores must cover every dimension with finite values 1-5')
        if human is not None:
            if not sample.get('reviewer','').strip():raise AgentError('Human scores require a reviewer')
            humans+=1
            calibration.append({'product_id':ident,'output_sha256':sample['output_sha256'],
                'differences':{d:human[d]-llm[d] for d in dimensions},'human_authoritative':True})
        final=human if human is not None else llm
        for d in dimensions:values[d].append(final[d])
    if {s['product_id'] for s in samples}!=set(manifest['product_ids']):raise AgentError('Evaluate every holdout product')
    if humans<ceil(len(samples)*0.3):raise AgentError('At least 30% of evaluation samples need human scores')
    scores={d:sum(v)/len(v) for d,v in values.items()}
    previous_artifacts=[a for a in artifacts if a['revision']<artifact['revision']]
    previous=max(previous_artifacts,key=lambda a:a['revision']) if previous_artifacts else None
    prior=store.get(job,'learning_evaluations',previous['sha256']) if previous else None
    if previous and not prior:raise AgentError('Previous revision needs a comparable evaluation baseline')
    if prior and prior['eval_set_sha256']!=digest(manifest):raise AgentError('Evaluation baseline uses another holdout version')
    result={'artifact_sha256':artifact_sha256,'eval_set_sha256':digest(manifest),'samples':samples,
        'scores':scores,'calibration':calibration,'promotion':promotion(scores,prior['scores'] if prior else None)}
    existing=store.get(job,'learning_evaluations',artifact_sha256)
    if existing and existing!=result:raise AgentError('Evaluation receipt is immutable')
    store.put(job,'learning_evaluations',artifact_sha256,result)
    return result


def require_evaluation(store,job,artifact):
    config=store.job(job)['config'];policy=config.get('learning_optimization')
    if config.get('production_workflow_version')==2:return store.get(job,'learning_evaluations',artifact['sha256'])
    if not policy or not policy['require_evaluation']:return None
    result=store.get(job,'learning_evaluations',artifact['sha256'])
    if not result:raise NeedsInput('learning_evaluation','A real holdout evaluation and human sample are required before review')
    if not result['promotion']['passed']:raise NeedsInput('learning_evaluation','Promotion rejected: '+'; '.join(result['promotion']['issues']))
    return result


def prepare_evaluation(store,job,base_sha256,*,candidate_sha256=None,manifest=None,total_token_limit=None):
    """Read-only paired evaluation preparation, with no implicit spending grant."""
    import json
    from .skills import load_skill,repeats_learning_image
    artifacts={a['sha256']:a for a in store.records(job,'skill_artifacts')}
    if base_sha256 not in artifacts:raise AgentError('Unknown evaluation baseline artifact')
    if candidate_sha256 and candidate_sha256 not in artifacts:raise AgentError('Unknown evaluation candidate artifact')
    if candidate_sha256==base_sha256:raise AgentError('Baseline and candidate must be different immutable packages')
    selected=[artifacts[base_sha256]]+([artifacts[candidate_sha256]] if candidate_sha256 else [])
    loaded=[load_skill(a) for a in selected];missing=[];products=[]
    if not candidate_sha256:missing.append('candidate_artifact')
    if total_token_limit is None:missing.append('whole_chain_token_limit')
    elif type(total_token_limit) is not int or not 1<=total_token_limit<=4_000_000:raise AgentError('Evaluation whole-chain token ceiling must be 1..4000000')
    if manifest is None:missing.append('holdout_manifest')
    else:
        manifest=Path(manifest).resolve();data=json.loads(manifest.read_text())
        if set(data)!={'version','products'} or data['version']!=1 or not isinstance(data['products'],list) or not 2<=len(data['products'])<=3:
            raise AgentError('Holdout manifest requires version 1 and 2-3 independent products')
        training_ids={p['id'] for value in loaded for p in value['reference_index']}
        training_urls={p['source_url'] for value in loaded for p in value['reference_index']}
        training_hashes={p['sha256'] for value in loaded for p in value['reference_index']}
        for value in loaded:
            for collection in value.get('collections',{}).get('products',[]):
                training_hashes.update(a['sha256'] for a in collection['assets'])
        ids=set();urls=set();hashes=set()
        for product in data['products']:
            if not isinstance(product,dict) or set(product)!={'product_id','source_url','images'} or not isinstance(product['product_id'],str) or not product['product_id'].strip() or not isinstance(product['source_url'],str) or not product['source_url'].strip():raise AgentError('Invalid holdout product identity')
            ident=product['product_id'];url=product['source_url']
            if url.startswith(('http://','https://','mock://')):
                from .intake import canonical_url
                url=canonical_url(url)
            if ident in ids or url in urls:raise AgentError('Holdout products must be independent, not color variants or duplicate identities')
            if ident in training_ids or url in training_urls:raise AgentError('Holdout identity overlaps learning')
            ids.add(ident);urls.add(url);images=[]
            if not isinstance(product['images'],list) or not product['images']:raise AgentError('Each holdout needs real source images')
            for image in product['images']:
                if not isinstance(image,dict) or set(image)!={'path','sha256'}:raise AgentError('Holdout image requires path and sha256')
                path=(manifest.parent/image['path']).resolve()
                if not path.is_relative_to(manifest.parent) or not path.is_file() or file_hash(path)!=image['sha256']:raise AgentError('Holdout source changed or escaped manifest directory')
                if image['sha256'] in hashes or image['sha256'] in training_hashes:raise AgentError('Holdout pixels duplicate training or another holdout')
                if any(repeats_learning_image(a,path) for a in selected):raise AgentError('Reencoded holdout pixels overlap learning')
                hashes.add(image['sha256']);images.append({'path':str(path),'sha256':image['sha256']})
            products.append({'product_id':ident,'source_url':url,'images':images})
    pair=[{'artifact_sha256':a['sha256'],'revision':a['revision'],'product_id':p['product_id'],'source_sha256':im['sha256']}
        for a in selected for p in products for im in p['images']]
    return {'ready':not missing,'missing':missing,'base_sha256':base_sha256,'candidate_sha256':candidate_sha256,
        'total_token_limit':total_token_limit,'holdouts':products,'planned_evaluations':pair,
        'eval_set_sha256':digest(products) if products else None,
        'human_sample_minimum_per_artifact':ceil(sum(len(p['images']) for p in products)*0.3),
        'human_sample_minimum':len(selected)*ceil(sum(len(p['images']) for p in products)*0.3),
        'live_services_verified':False,'network_calls':0,'generation_performed':False,
        'notes':['Preparation only; does not approve either skill or start a paid run.','The future evaluator must share this token ceiling across every sample, both versions and retries.']}
