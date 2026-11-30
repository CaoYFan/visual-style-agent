"""Latest effective observations and deterministic, evidence-bound rule revisions."""
from copy import deepcopy

from .domain import AgentError,StyleDelta
from .storage import digest


def normalize_delta_evidence(delta,observations,collections=()):
    """Collapse only exact, source-bound image IDs to the product-level rule schema."""
    ids={o['product_id'] for o in observations};aliases={}
    for observation in observations:
        for frame in observation.get('presentation',[]):
            aliases[frame['asset_id']]=observation['product_id']
    for design in collections:
        if design['product']['id'] in ids:
            for frame in design['frames']:aliases[frame['asset_id']]=design['product']['id']
    result=deepcopy(delta);used={}
    for rule in result['upsert_rules']+result['remove_rules']:
        evidence=[]
        for ref in rule['evidence']:
            target=ref if ref in ids else aliases.get(ref,ref)
            if target!=ref:used[ref]=target
            if target not in evidence:evidence.append(target)
        rule['evidence']=evidence
    return result,used


def effective_observations(evidence,revisions=None):
    observations=[evidence['seed']['observation']]+[r['observation'] for r in evidence['rounds']]
    latest={o['product_id']:o for o in observations}
    for row in sorted(revisions if revisions is not None else evidence.get('revisions',[]),key=lambda r:r.get('revision',0)):
        if row['refreshed'] or row.get('lineage'):
            for observation in row['observations']:
                if observation['product_id'] not in latest:raise AgentError('Revision observes an unknown product')
                latest[observation['product_id']]=observation
    return [deepcopy(latest[o['product_id']]) for o in observations]


def apply_delta(parent,delta,products):
    from .skills import validate_style
    value=StyleDelta.model_validate(delta).model_dump();ids={p['id'] for p in products}
    if value['is_mock']!=parent['is_mock'] or not set(parent['support_products'])<=ids:
        raise AgentError('Refinement provenance or parent scope differs')
    rules={r['id']:deepcopy(r) for r in parent['rules']};upserts=[r['id'] for r in value['upsert_rules']];drops=[r['id'] for r in value['remove_rules']]
    if len(set(upserts))!=len(upserts) or len(set(drops))!=len(drops) or set(upserts)&set(drops):raise AgentError('Refinement repeats or conflicts on a rule ID')
    for item in value['upsert_rules']+value['remove_rules']:
        if not set(item['evidence'])<=ids:raise AgentError('Refinement cites unknown evidence')
    for item in value['remove_rules']:
        if item['id'] not in rules:raise AgentError('Refinement deletes an unknown rule')
        del rules[item['id']]
    for rule in value['upsert_rules']:rules[rule['id']]=rule
    result=deepcopy(parent);result['rules']=list(rules.values());result['support_products']=[p['id'] for p in products]
    result['missing_dimensions']=sorted({'product','lighting','layout','detail','outfit'}-{r['dimension'] for r in result['rules']})
    result['missing_layers']=sorted({'brand_visual','category','task_recipe'}-{r['layer'] for r in result['rules']})
    result=validate_style(result,products)
    old={r['id']:r for r in parent['rules']};new={r['id']:r for r in result['rules']}
    changes={'added':[i for i in new if i not in old],'removed':[i for i in old if i not in new],
        'modified':[i for i in old if i in new and old[i]!=new[i]],'retained':[i for i in old if i in new and old[i]==new[i]]}
    return result,changes


def apply_reference_delta(parent,delta,products,comparison):
    """A single new product can contribute evidence without erasing earlier product rules."""
    baseline={r['id']:r for r in parent['rules']}
    ident=comparison['product_id']
    for rule in delta['upsert_rules']:
        previous=baseline.get(rule['id'])
        if ident not in rule['evidence'] or previous and not set(previous['evidence'])<=set(rule['evidence']):
            raise AgentError('Round rule updates need current evidence and must retain previously cited products')
    result,changes=apply_delta(parent,delta|{'remove_rules':[]},products)
    for rule in result['rules']:
        if rule['id'] in comparison['supported'] and ident not in rule['evidence']:
            rule['evidence'].append(ident)
    return result,changes|{'deferred_removals':[r['id'] for r in delta['remove_rules']]}


def revision_evidence(store,job,evidence,revision):
    rows={r['revision']:r for r in evidence.get('revisions',[])}
    for row in store.records(job,'learning_revisions'):
        if row['revision']<revision:
            if row['revision'] in rows and rows[row['revision']]!=row:raise AgentError('Inherited revision evidence changed')
            rows[row['revision']]=row
    return evidence|{'revisions':[rows[k] for k in sorted(rows)]}


def durable_evidence(store,job):
    base=store.get(job,'inherited_learning_evidence','current') or {'seed':store.get(job,'seed_learning','seed'),'rounds':[]}
    rounds={r['index']:r for r in base['rounds']}
    for row in store.rounds(job):
        if row['index'] in rounds and rounds[row['index']]!=row:raise AgentError('Inherited learning round changed')
        rounds[row['index']]=row
    return revision_evidence(store,job,base|{'rounds':[rounds[k] for k in sorted(rounds)]},10**9)


def validate_lineage(row,products,rounds,seed_id):
    lineage=row['lineage'];base=lineage['base_round_count'];added=lineage['added_products']
    if type(base) is not int or base<0 or base+len(added)>len(rounds):raise AgentError('Invalid refinement source round')
    before=[seed_id]+[r['product_id'] for r in rounds[:base]]
    scope=before+[r['product_id'] for r in rounds[base:base+len(added)]]
    if scope!=lineage['scope_products'] or added!=scope[len(before):]:raise AgentError('Refinement scope differs from its added references')
    parent=lineage['parent_style']
    if set(parent['support_products'])!=set(before) or digest(parent)!=lineage['parent_style_sha256']:
        raise AgentError('Refinement parent style differs')
    sha=lineage['parent_artifact_sha256']
    if not isinstance(sha,str) or len(sha)!=64 or any(c not in '0123456789abcdef' for c in sha):raise AgentError('Invalid parent artifact identity')
    selected=[next(p for p in products if p['id']==i) for i in scope]
    result,changes=apply_delta(parent,lineage['delta'],selected)
    if lineage.get('patch'):
        from .learning_quality import apply_patch
        patched,receipt=apply_patch(parent,lineage['patch'],selected,lineage['feedback_items'])
        if patched!=result or receipt!=lineage['patch_receipt']:raise AgentError('Feedback patch or field diff changed')
    for step in lineage.get('auto_revisions', []):
        from .learning_quality import apply_patch
        result, receipt=apply_patch(result,step['patch'],selected,step['feedback_items'])
        if receipt!=step['receipt']:raise AgentError('Automatic revision differs from its receipt')
    if result!=lineage['output_style'] or changes!=lineage['changes'] or digest(row['observations'])!=lineage['observations_sha256']:
        raise AgentError('Refinement output, differences or observation evidence changed')
    return set(scope)


def validate_start(store,job,base_hash,feedback,refresh_observations=False,new_references=None):
    from .learning_review import validate_learning_decision
    info=store.job(job)
    if not info['config'].get('learning_only'):raise AgentError('Start refinement in a learning-only job; existing production keeps its fixed skill')
    reviews=store.records(job,'learning_reviews')
    row=max(reviews,key=lambda r:r['snapshot']['artifact']['revision']) if reviews else None
    if row and store.get(job,'skill_reviews',job+'-'+row['id']):
        expected={'base_hash':base_hash,'feedback':feedback,'refresh_observations':refresh_observations,'new_references':new_references or []}
        if store.get(job,'learning_release_refinements',row['id'])!=expected:raise AgentError('请在 Skill 审核页提交决定')
    if not row or row['snapshot']['artifact']['sha256']!=base_hash:raise AgentError('Refinement base is stale or is not the latest learning package')
    if not ((row['status']=='pending' and info['status']=='waiting_input' and info['reason']=='learning_review')
        or (row['status']=='approved' and (info['status']=='completed' or (info['reason']=='learning_review' and store.get(job,'learning_release_refinements',row['id']))) and store.get(job,'accepted_learning',base_hash))):
        raise AgentError('Refinement requires the current pending or accepted learning version')
    decision={'action':'changes','hash':row['hash'],'feedback':feedback,'refresh_observations':refresh_observations,
        'new_references':new_references or []}
    validate_learning_decision(row|{'status':'pending'},decision)
    return row,decision
