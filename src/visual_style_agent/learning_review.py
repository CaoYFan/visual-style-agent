"""Human learning acceptance is separate from image-result approval."""
from .domain import AgentError
from .skills import load_skill
from .storage import canonical, digest


def create_review(store,job,artifact):
    loaded=load_skill(artifact)
    from .learning_evaluation import require_evaluation
    evaluation=require_evaluation(store,job,artifact)
    ident=f"learning-review-{artifact['revision']}"
    snapshot={'id':ident,'job':job,'artifact':artifact,'scope':[{'id':p['id'],'brand':p['brand'],'category':p['category'],'series':p['series'],'source_url':p['source_url'],'sha256':p['sha256']} for p in loaded['reference_index']],
              'style':loaded['style'],'is_mock':loaded['is_mock'],'evidence_hash':digest(loaded['learning_evidence'])}
    if store.job(job)['config'].get('production_workflow_version')==2:
        from .codex_skill import export_store_skill
        snapshot['store_skill']=export_store_skill(store,job,artifact)
    if loaded.get('quality'):snapshot['coverage_matrix']=loaded['quality']
    if evaluation:snapshot['evaluation']=evaluation
    revisions=(loaded['learning_evidence'] or {}).get('revisions',[])
    if revisions and revisions[-1].get('lineage'):
        lineage=revisions[-1]['lineage']
        snapshot['refinement']={k:lineage[k] for k in ['parent_artifact_sha256','changes','added_products','scope_products']}
        if lineage.get('patch_receipt'):snapshot['feedback_diff']=lineage['patch_receipt']
    if loaded.get('collections'):
        snapshot['collections']=[{'product_id':r['product_id'],'counts':r['design']['counts'],'variants':r['design'].get('variants',[])} for r in loaded['collections']['products']]
    row={'id':ident,'hash':digest(snapshot),'snapshot':snapshot,'status':'pending'}
    existing=store.get(job,'learning_reviews',ident)
    if existing:
        if existing['hash']!=row['hash']:raise AgentError('Immutable learning review snapshot changed')
        return existing
    store.put(job,'learning_reviews',ident,row)
    store.event(job,ident,'learning_review_created',{'review_id':ident,'hash':row['hash'],'artifact_sha256':artifact['sha256']})
    return row


def validate_learning_decision(row,decision):
    if not isinstance(decision,dict) or set(decision)-{'action','hash','feedback','refresh_observations','new_references'} or decision.get('action') not in {'approve','changes','reject'}:
        raise AgentError('Invalid learning decision')
    if 'refresh_observations' in decision and (type(decision['refresh_observations']) is not bool or decision['action']!='changes'):
        raise AgentError('Observation refresh is a boolean option for learning changes only')
    if row['status']!='pending' or decision.get('hash')!=row['hash'] or digest(row['snapshot'])!=row['hash']:
        raise AgentError('Learning review was superseded or its hash does not match')
    if decision['action']=='changes' and (not isinstance(decision.get('feedback'),str) or not decision['feedback'].strip()):
        raise AgentError('Learning revision requires explicit feedback')
    if 'feedback' in decision and (not isinstance(decision['feedback'],str) or len(decision['feedback'])>10000):raise AgentError('Invalid learning feedback')
    if 'new_references' in decision:
        import re
        values=decision['new_references']
        if (decision['action']!='changes' or not isinstance(values,list) or len(values)>20
            or any(not isinstance(i,str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}',i) for i in values)
            or len(set(values))!=len(values)):
            raise AgentError('New references must be distinct IDs bound to the configured collector')
    loaded=load_skill(row['snapshot']['artifact'])
    if skill:=row['snapshot'].get('store_skill'):
        from pathlib import Path
        from .storage import file_hash
        if file_hash(Path(skill['archive']))!=skill['sha256']:raise AgentError('Reviewed store Skill changed')
    if decision.get('refresh_observations') and not (loaded['learning_evidence'] or {}).get('visual_inputs'):
        raise AgentError('Observation refresh requires frozen multi-image evidence')


def commit_decision(store,job,row,decision):
    pilot=store.job(job)['request'].get('pilot_admission')
    if pilot:
        confirmation=store.get(job,'pilot_review',row['id'])
        if not confirmation or confirmation['decision']!=decision:
            raise AgentError('请由审核人在准入审核页导出决定')
    previous=store.get(job,'learning_decisions',row['id'])
    if previous:
        if previous!=decision:raise AgentError('Conflicting repeated learning decision')
        return
    validate_learning_decision(row,decision)
    updated=row | {'status':{'approve':'approved','changes':'changes_requested','reject':'rejected'}[decision['action']]}
    with store.transaction():
        store.db.execute('INSERT INTO records VALUES(?,?,?,?)',(job,'learning_decisions',row['id'],canonical(decision)))
        store.db.execute("UPDATE records SET data=? WHERE job=? AND kind='learning_reviews' AND key=?",(canonical(updated),job,row['id']))
        if decision['action']=='approve':
            receipt={'scope':'learning','review_id':row['id'],'review_hash':row['hash'],'sha256':row['snapshot']['artifact']['sha256'],'revision':row['snapshot']['artifact']['revision'],'mock_only':row['snapshot']['is_mock']}
            store.db.execute('INSERT OR IGNORE INTO records VALUES(?,?,?,?)',(job,'accepted_learning',receipt['sha256'],canonical(receipt)))
    store.event(job,row['id'],'learning_decision_committed',{'review_id':row['id'],'hash':row['hash'],'action':decision['action']})
