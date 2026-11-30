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
        if 'lint' in snapshot['store_skill']:
            snapshot['store_skill_lint']=snapshot['store_skill']['lint']
            for kind in ('consolidation_receipt','auto_revisions'):
                snapshot[kind]=[r for r in store.records(job,kind) if r['revision']==artifact['revision']]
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
        if not store.get(job,'skill_reviews',job+'-'+ident):release_candidate(store,job,existing)
        return existing
    store.put(job,'learning_reviews',ident,row)
    release_candidate(store,job,row)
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
    release=store.get(job,'skill_reviews',job+'-'+row['id'])
    if release and store.get(job,'learning_release_commands',row['id'])!=decision:
        raise AgentError('请在 Skill 审核页提交决定')
    pilot=store.job(job)['request'].get('pilot_admission')
    if pilot and not release:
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


def release_candidate(store,job,review,*,adopt=False):
    """Bind the external candidate to a separate decision from the engine checkpoint."""
    from pathlib import Path
    from .skill_release import open_review, check
    from .visual_distill import package_files, inventory
    from .skill_directory import local_directory
    snapshot=review['snapshot']
    candidate=snapshot.get('store_skill') or store.get(job,'codex_skill_exports',snapshot['artifact']['sha256'])
    if not candidate and (adopt or store.job(job)['request'].get('pilot_admission')):candidate=snapshot['artifact']
    if not candidate:return
    existing=store.get(job,'skill_reviews',job+'-'+review['id'])
    if existing:return existing
    root=Path(local_directory(candidate)['directory'])
    files=package_files(root)
    issues=check(files,{'name':root.name},'learning')
    errors=[p for p in issues if p['level']=='error']
    # Load the frozen archive independently and resolve each recipe against its rule index.
    loaded=load_skill(snapshot['artifact'])
    rules={r['id'] for r in loaded['style']['rules']}
    valid_recipes=bool(loaded['recipes']) and all(set(r['rule_ids'])<=rules for r in loaded['recipes'])
    evaluation=snapshot.get('evaluation') or {}
    layers=[{'name':'格式检查','passed':not errors},{'name':'完整性检查','passed':bool(snapshot['scope'])},
            {'name':'加载测试','passed':valid_recipes}]
    for layer in layers:
        if not layer['passed']:layer['reason']='冻结包未通过 '+layer['name']
    comparable=evaluation.get('promotion',{}).get('passed',True)
    layers.append({'name':'两臂盲评','passed':False,'reason':'无独立两臂盲评样本' if comparable else '留出集评估未通过'})
    report={'passed':False,'blind_sample':'insufficient','sample_only':all(r['passed'] for r in layers[:3]) and comparable,
            'layers':layers,'issues':issues,'scores':[]}
    request=store.job(job)['request']
    lineage=request.get('skill_lineage',job)
    history=store.get(lineage,'skill_lineage',lineage,[])
    prior=store.get(job,'learning_release_plan',str(loaded['revision']),{})
    version={'review_id':job+'-'+review['id'],'run_id':job,'profile':'learning','root':str(root),'files':inventory(files),
             'revision':loaded['revision'],'round':max((r['round'] for r in history),default=-1)+1,'attempt':0,
             'mode':'second' if prior else 'fresh' if request.get('skill_lineage') else 'initial',
             'notice':prior.get('notice',''),'scope':prior.get('targets',[]),'plan':prior.get('plan',[]),'feedback_sha256':prior.get('feedback_sha256'),
             'parent_sha256':prior.get('parent_sha256',request.get('parent_skill_sha256')),'skill_sha256':candidate['sha256'],'candidate':candidate,
             'learning_review':review['id'],'report':report,'is_mock':loaded['is_mock'],'pilot':bool(request.get('pilot_admission'))}
    with store.transaction():
        if parent_id:=prior.get('review_id'):
            from .skill_release import reopen_review
            reopen_review(store,job,parent_id,'second')
            from .review_forecast import finish_learning_work
            finish_learning_work(store,job)
        return open_review(store,lineage,version)


def reopen_unresolved(store,job):
    """Expose the retry only after the learning checkpoint can accept its next decision."""
    from .pipeline_workers import set_record
    from .skill_release import reopen_review
    with store.transaction():
        pending=store.get(job,'learning_plan_unresolved','pending')
        if pending:
            reopen_review(store,job,pending['review_id'],'second',pending)
            set_record(store,job,'learning_plan_unresolved','pending',None)


def learning_targets(learning):
    loaded=load_skill(learning['snapshot']['artifact'])
    from .learning_refinement import effective_observations
    targets={r['id']:r['instruction'] for r in loaded['style']['rules']}
    for product in learning['snapshot']['scope']:
        targets['观察/'+product['id']]={'product_id':product['id'],'category':product['category']}
    if evidence:=loaded.get('learning_evidence'):
        for obs in effective_observations(evidence):
            targets['观察/'+obs['product_id']]={k:obs[k] for k in ('product_id','facts','asset_ids')}
    for frame in (loaded.get('presentation') or {}).get('templates',[]):
        targets['参考图/'+frame['asset_id']]={k:v for k,v in frame.items() if k in ('product_id','role','purpose','composition')}
    return targets


def learning_self_items(snap):
    return [{'target':ident,'instruction':i['message'],'source':'self_check'}
            for i in snap['report']['issues'] for ident in i.get('rule_ids',[])]


def start_learning_round(store,snap,decision):
    import json
    import time
    from pathlib import Path
    from .pipeline_workers import set_record
    from .pipeline_collection import freeze_file
    from .skill_revision import review_request
    from .service import ServiceError
    job=snap['run_id']
    learning=store.get(job,'learning_reviews',snap['learning_review'])
    history=store.get(snap['lineage'],'skill_lineage',snap['lineage'])
    round_no=max(row['round'] for row in history)+1
    if decision['action']=='second':
        if snap.get('revisit') and not snap.get('retry_current') and learning['status']!='approved':
            raise ServiceError(409,'请选择当前的学习版本')
        targets=learning_targets(learning)
        opinion=decision.get('opinion','')
        request=review_request(opinion,learning_self_items(snap) if decision.get('self_check') else [],targets,snap['skill_sha256'])
        revision=snap['revision']+1
        receipt=freeze_file(store.root/'jobs'/job/'pipeline'/f'round-{round_no}'/snap['review_id']/'request.json',request)
        set_record(store,job,'learning_release_requests',str(revision),request | {'receipt':receipt,'round':round_no,
                   'review_id':snap['review_id'],'parent_sha256':snap['skill_sha256'],'feedback_sha256':digest(decision)})
        return {'round':round_no}
    info=store.job(job)
    config=dict(info['config'])
    options=dict(config['platform_options'])
    manifest=options.get('reference_manifest')
    if not manifest:
        receipt=store.get(job,'reference_sets','complete',{})
        manifest=receipt.get('manifest')
        if not manifest:
            loaded=load_skill(learning['snapshot']['artifact'])
            rows=[store.get(job,'products',ref['id']) for ref in loaded['reference_index']]
            root=store.root/'jobs'/job
            if not rows or any(not p or p['is_mock'] or not Path(p['asset']).resolve().is_relative_to(root) for p in rows):
                raise ServiceError(409,'请先完成对应的真实采集')
            frozen=freeze_file(root/'release-reference-set.json',{'status':'collected','products':rows})
            receipt={'sha256':frozen['sha256']};manifest=frozen['path']
        options.update(reference_manifest=manifest,reference_manifest_sha256=receipt['sha256'])
    from .frozen_platform import FROZEN_ADAPTER,FrozenPlatform
    frozen=FrozenPlatform(options)
    if snap['is_mock'] and any(p['is_mock'] for p in frozen.products):raise ServiceError(409,'请先完成对应的真实采集')
    for product in frozen.products:frozen.collect(product['id'])
    config.update(platform_adapter=FROZEN_ADAPTER,platform_options=options,collect_full_reference_set=False)
    child='run-'+digest([snap['lineage'],config,round_no])[:24]
    if decision['reuse_measurements']:
        from .learning_refinement import effective_observations
        loaded=load_skill(learning['snapshot']['artifact'])
        observations=effective_observations(loaded['learning_evidence'])
        set_record(store,child,'learning_observation_reuse','current',{'parent':job,'artifact':learning['snapshot']['artifact'],
                   'observations':{o['product_id']:digest(o) for o in observations}})
    source=store.db.execute('SELECT * FROM runs WHERE id=?',(job,)).fetchone()
    new={'skill_lineage':snap['lineage'],'learning_parent':job,'parent_skill_sha256':snap['skill_sha256'],'reuse_observations':decision['reuse_measurements']}
    if source:
        snapshot={k:v for k,v in json.loads(source['snapshot']).items() if k not in ('skill_artifact','effect_source_run')} | new
        store.db.execute("""INSERT INTO runs(id,task_id,scope_id,batch_id,config,mode,brief,status,created_at,snapshot)
                        VALUES(?,?,?,?,?,?,?,'queued',?,?)""",(child,source['task_id'],source['scope_id'],source['batch_id'],
                        canonical(config),source['mode'],source['brief'],time.time(),canonical(snapshot)))
    else:
        request={k:v for k,v in info['request'].items() if k not in ('skill_artifact','effect_source_run')} | new
        store.db.execute("INSERT INTO jobs(id,status,reason,config,request) VALUES(?,'created',NULL,?,?)",
                         (child,canonical(config),canonical(request)))
    return {'run_id':child,'round':round_no}


def bridge_decision(store,review,decision,result):
    """The graph may consume only the checkpoint command derived from this decision."""
    from .pipeline_workers import set_record
    snap=review['snapshot']
    job=snap['run_id']
    old=store.get(job,'learning_reviews',snap['learning_review'])
    internal={'action':{'approve':'approve','second':'changes','redistill':'reject','discard':'reject'}[decision['action']],
              'hash':old['hash']}
    if decision['action']=='second':
        internal['feedback']=decision.get('opinion','').strip() or '按系统自查项补足'
        internal['refresh_observations']=False
    historical=snap.get('revisit') and not snap.get('retry_current')
    if historical and decision['action']!='second':return
    if historical:
        payload={'base_hash':old['snapshot']['artifact']['sha256'],'feedback':internal['feedback'],
                 'refresh_observations':internal['refresh_observations'],'new_references':[]}
        set_record(store,job,'learning_release_refinements',old['id'],payload)
        if store.db.execute('SELECT 1 FROM runs WHERE id=?',(job,)).fetchone():
            store.db.execute("UPDATE runs SET status='queued',reason=NULL,next_run_at=0,command=? WHERE id=?",
                             (canonical({'kind':'refine_learning','payload':payload}),job))
        return
    set_record(store,job,'learning_release_commands',old['id'],internal)
    managed=store.db.execute('SELECT status FROM runs WHERE id=?',(job,)).fetchone()
    if managed:
        if managed[0]!='waiting_input':raise AgentError('引擎已离开审核节点')
        cmd={'kind':'learning_decision','wait_reason':'learning_review','payload':{'review_id':old['id'],'decision':internal}}
        store.db.execute("UPDATE runs SET status='queued',reason=NULL,next_run_at=0,command=? WHERE id=?",(canonical(cmd),job))
    return internal


def resume_review(agent,job,row,decision,result):
    snap=row['snapshot']
    if snap['profile']!='learning':return
    if decision['action']=='second' and agent.store.get(job,'skill_reviews',row['id']+'-next'):return
    command=agent.store.get(job,'learning_release_commands',snap['learning_review'])
    if not agent._managed(job):
        if not snap.get('revisit') or snap.get('retry_current'):agent.decide_learning(job,snap['learning_review'],command)
        elif decision['action']=='second':
            agent.refine_learning(job,**agent.store.get(job,'learning_release_refinements',snap['learning_review']))
        if decision['action']=='redistill':agent.run(result['run_id'])
    if snap.get('pilot') and decision['action'] in ('approve','discard'):
        from .platforms.pilot_acceptance import record_skill
        record_skill(agent.store,job,agent.store.get(job,'learning_reviews',snap['learning_review']),command)
