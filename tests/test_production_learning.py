"""Production-plan unit and offline integration regressions. Never enable live Relay."""
from copy import deepcopy
import json
import sqlite3

import pytest

from visual_style_agent.domain import AgentConfig,AgentError,Limits,NeedsInput
from visual_style_agent.engine import Agent
from visual_style_agent.model_budget import ModelLedger
from visual_style_agent.model_audit import reconcile,report,correct_supplier_cost,writeoff,annotate,budget_version
from visual_style_agent.learning_quality import quality_report,apply_patch,apply_patch_once,render_skill,narrow_single_product_scopes
from visual_style_agent.learning_evaluation import promotion
from visual_style_agent.learning_optimization import local_repair,check_stage_budget,assert_training_isolation,increase_stage_budget
from visual_style_agent.storage import canonical,digest
from test_v4_learning import policy,PROJECT,install_collection


def optimization(**changes):
    budget={'tokens':900000,'requests':150,'amount':'10'}
    return {'budgets':{k:(dict(tokens=0,requests=0,amount='0') if k=='render' else budget.copy())
        for k in ('collection_analysis','distill','revise','eval','render')},**changes}


def config(**changes):
    return AgentConfig(learning_only=True,learning_images=True,model_budget=policy(),limits=Limits(image_calls=0),
        learning_optimization=optimization(**changes))


def style():
    return {'is_mock':True,'validation_status':'mock_only','support_products':['a','b'],'missing_dimensions':[],
        'missing_layers':[],'rules':[{'id':f'{d}{i}','type':'visual_style','scope':'general','dimension':d,
        'layer':l,'instruction':f'{d} distinct instruction {i}','evidence':['a','b'],'exceptions':[]}
        for d,l in [('layout','brand_visual'),('lighting','brand_visual'),('outfit','task_recipe'),('product','category'),('detail','task_recipe')] for i in (1,2)]}


def test_call_journal_cost_is_supplier_actual_and_idempotent(tmp_path):
    a=Agent(tmp_path,PROJECT);j=a.create(AgentConfig());ledger=ModelLedger(a.store)
    try:
        ledger.reserve(j,'c','s','mock-style-v1',1000,500,policy(),Limits())
        receipt={'model':'mock-style-v1','prompt_tokens':1000,'completion_tokens':500,'cost':'0.0001','billing_unit':'CNY'}
        ledger.settle(j,'c',receipt);ledger.settle(j,'c',receipt)
        assert reconcile(a.store,j)['spent']['amount']==100000
        entries=list(a.store.db.execute('SELECT * FROM model_entries WHERE job=?',(j,)))
        assert [e['kind'] for e in entries]==['reserve','settle','release']
        assert {e['call_id'] for e in entries}=={'c'}
        with pytest.raises(sqlite3.IntegrityError):
            a.store.db.execute("INSERT INTO model_entries(job,kind,amounts) VALUES(?,'settle','{}')",(j,))
        with pytest.raises(sqlite3.IntegrityError):
            a.store.db.execute("INSERT INTO model_entries(job,kind,amounts,operator) VALUES(?,'adjustment','{}','me')",(j,))
        a.store.db.rollback()
    finally:a.close()


def test_price_snapshot_and_reconciliation_stop_new_calls(tmp_path):
    a=Agent(tmp_path,PROJECT);j=a.create(AgentConfig());ledger=ModelLedger(a.store)
    try:
        p=policy();ledger.reserve(j,'c','s','mock-style-v1',1000,500,p,Limits())
        p.prices['mock-style-v1'].input_per_million='100'
        ledger.settle(j,'c',{'model':'mock-style-v1','prompt_tokens':1000,'completion_tokens':500})
        assert reconcile(a.store,j)['spent']['amount']==2000000
        a.store.db.execute("UPDATE model_budget_accounts SET used=used+500000000 WHERE scope='run' AND kind='amount' AND id=?",(j,));a.store.db.commit()
        assert reconcile(a.store,j)['differences']['amount']['accounts']==500000000
        with pytest.raises(NeedsInput,match='journal and accounts differ'):
            ledger.reserve(j,'d','s','mock-style-v1',1,10,policy(),Limits())
    finally:a.close()


def test_unknown_ttl_writeoff_releases_hold_without_claiming_supplier_receipt(tmp_path):
    a=Agent(tmp_path,PROJECT);j=a.create(AgentConfig());ledger=ModelLedger(a.store)
    try:
        ledger.reserve(j,'c','s','mock-style-v1',1000,500,policy(),Limits())
        with pytest.raises(NeedsInput):ledger.settle(j,'c',{})
        annotate(a.store,j,'c',created_at=0)
        with pytest.raises(AgentError,match='TTL'):writeoff(a.store,j,'c',input_tokens=1000,note='expiry',operator='test',now=100)
        result=writeoff(a.store,j,'c',input_tokens=1000,output_p95=100,note='expiry',operator='test',now=90000)
        assert result['estimated'] and result['writeoff']['output_tokens']==100
        assert reconcile(a.store,j)['ok'] and not any(reconcile(a.store,j)['reserved'].values())
        assert writeoff(a.store,j,'c',input_tokens=1000,note='expiry',operator='test',now=90000)==result
        with pytest.raises(AgentError,match='adjustment'):ledger.settle(j,'c',{'model':'mock-style-v1','prompt_tokens':1000,'completion_tokens':100})
    finally:a.close()


def test_legacy_adjustment_keeps_original_entries_and_audits_reason(tmp_path):
    a=Agent(tmp_path,PROJECT);j=a.create(AgentConfig());ledger=ModelLedger(a.store)
    try:
        ledger.reserve(j,'c','s','mock-style-v1',1000,500,policy(),Limits())
        ledger.settle(j,'c',{'model':'mock-style-v1','prompt_tokens':1000,'completion_tokens':500,'cost':'0.001','billing_unit':'CNY'})
        annotate(a.store,j,'c',cost=2000000)
        a.store.db.execute("UPDATE model_budget_accounts SET used=2000000 WHERE id=? AND kind='amount'",(j,))
        a.store.db.execute("UPDATE model_entries SET amounts=? WHERE job=? AND kind='settle'",(canonical({'input_tokens':1000,'output_tokens':500,'amount':2000000}),j));a.store.db.commit()
        result=correct_supplier_cost(a.store,j,'c',reason='legacy max pricing',operator='test')
        assert result['delta']==-1000000 and reconcile(a.store,j)['ok']
        assert correct_supplier_cost(a.store,j,'c',reason='same',operator='test')==result
    finally:a.close()


def test_quality_types_scope_balance_and_matrix():
    s=style();assert quality_report(s,['a','b'])['passed']
    assert quality_report(s,['a','b'])['matrix'][0]['products']=={'a':1,'b':1}
    s['rules'][0]['evidence']=['a'];s['rules'][1].pop('type')
    errors=quality_report(s,['a','b'])['issues']
    assert {'single_product_general','missing_type_or_scope'}<={e['error'] for e in errors}
    for r in s['rules'][:6]:r['dimension']='layout'
    errors=quality_report(s,['a','b'])['issues']
    assert {'dimension_share','insufficient_rules'}<={e['error'] for e in errors}


def test_single_product_scope_normalization_only_narrows_known_evidence():
    original=style();original['rules'][0]['evidence']=['a']
    original['rules'][1]['scope']='product_specific'
    original['rules'][2]['evidence']=['unknown']
    fixed,changes=narrow_single_product_scopes(original,['a','b'])
    assert changes==[{'rule_id':'layout1','field':'scope','before':'general','after':'product_specific','evidence':['a'],
        'reason':'Only one collected product supports this rule; cross-product generality is unproven.'}]
    expected=deepcopy(original);expected['rules'][0]['scope']='product_specific'
    assert fixed==expected and original['rules'][0]['scope']=='general'
    assert narrow_single_product_scopes(fixed,['a','b'])==(fixed,[])
    assert 'missing_or_unknown_evidence' in {i['error'] for i in quality_report(fixed,['a','b'])['issues']}


@pytest.mark.parametrize('workflow',[{'image_set_version':1},
    {'platform_adapter':'visual_style_agent.frozen_platform:FrozenPlatform'}])
def test_scope_normalization_archive_preserves_raw_failure_and_rejects_tampered_audit(tmp_path,monkeypatch,workflow):
    import zipfile
    import hashlib
    from visual_style_agent.skills import load_skill,package_skill
    from visual_style_agent.storage import file_hash
    install_collection(monkeypatch);monkeypatch.delenv('VSA_RELAY_LIVE_ENABLED',raising=False)
    a=Agent(tmp_path/'data',PROJECT);c=config();j=a.create(c)
    try:
        assert a.run(j)['reason']=='learning_evaluation'
        # Exercise the packaging opt-in on already frozen offline evidence.
        a.store.db.execute('UPDATE jobs SET config=? WHERE id=?',(canonical(c.model_dump()|workflow),j));a.store.db.commit()
        loaded=load_skill(a.store.records(j,'skill_artifacts')[0]);raw=deepcopy(loaded['style'])
        raw['rules'][0]['evidence']=[raw['rules'][0]['evidence'][0]]
        draft={'name':'fixture-style','is_mock':True,'instructions':'Observed fixture style','recipes':loaded['recipes']}
        calls=a.store.counters(j)['model_requests']
        artifact=package_skill(a.store,j,raw,draft,1);fixed=load_skill(artifact)
        assert fixed['quality']['passed'] and fixed['style']['rules'][0]['scope']=='product_specific'
        assert a.store.counters(j)['model_requests']==calls
        assert package_skill(a.store,j,raw,draft,1)==artifact
        assert package_skill(a.store,j,fixed['style'],draft,1)==artifact
        with zipfile.ZipFile(artifact['archive']) as z:files={name:z.read(name) for name in z.namelist()}
        assert json.loads(files['evidence/raw-compiled-style.json'])==raw
        before=json.loads(files['evidence/quality-before-scope-normalization.json'])
        assert not before['passed'] and {i['error'] for i in before['issues']}=={'single_product_general'}
        audit=json.loads(files['evidence/scope-normalization.json']);audit['changes'][0]['evidence'].append('invented')
        files['evidence/scope-normalization.json']=canonical(audit).encode()
        manifest=json.loads(files['manifest.json']);manifest['files']['evidence/scope-normalization.json']=hashlib.sha256(files['evidence/scope-normalization.json']).hexdigest()
        files['manifest.json']=canonical(manifest).encode();fake=tmp_path/'tampered.skill'
        with zipfile.ZipFile(fake,'w') as z:
            for name,data in files.items():z.writestr(name,data)
        with pytest.raises(AgentError,match='Scope normalization'):load_skill({'archive':str(fake),'sha256':file_hash(fake)})
    finally:a.close()


def test_patches_cover_feedback_and_change_only_target_field(tmp_path):
    s=style();feedback=[{'feedback_id':'F1','text':'use soft light'}]
    patch={'is_mock':True,'operations':[{'op':'modify','rule_id':'lighting1','field':'instruction','value':'use soft side light','feedback_id':'F1'}]}
    products=[{'id':'a'},{'id':'b'}]
    output,receipt=apply_patch(s,patch,products,feedback)
    assert len(receipt['diff'])==1 and receipt['diff'][0]['field']=='instruction'
    assert s['rules'][2]['instruction']!=output['rules'][2]['instruction']
    with pytest.raises(AgentError,match='Missing feedback'):apply_patch(s,{'is_mock':True,'operations':[]},products,feedback)
    bad=deepcopy(patch);bad['operations'][0]['rule_id']='missing'
    with pytest.raises(AgentError,match='legal rule IDs'):apply_patch(s,bad,products,feedback)
    bad=deepcopy(patch);bad['operations'][0]['value']=s['rules'][2]['instruction']+' use soft light'
    assert apply_patch(s,bad,products,feedback)[1]['feedback'][0]['suspected_unimplemented']
    a=Agent(tmp_path,PROJECT);j=a.create(AgentConfig())
    try:
        first=apply_patch_once(a.store,j,s,patch,products,feedback)
        assert apply_patch_once(a.store,j,first[0],patch,products,feedback)==first
    finally:a.close()


def test_render_six_sections_and_promotion():
    text=render_skill(style(),{'instructions':'An observed conditional studio style','recipes':[{'name':'hero','prompt':'Apply {product} to the measured layout'}]},[{'category':'coat'}])
    assert all(f'## {i}.' in text for i in range(1,7)) and '商品专属规则' in text
    with pytest.raises(AgentError,match='Empty'):render_skill(style(),{'instructions':'','recipes':[]},[])
    assert not promotion({'layout':4,'lighting':3.2},{'layout':3,'lighting':4})['passed']
    assert promotion({'layout':4,'lighting':4},{'layout':3,'lighting':4})['passed']


def test_visual_retry_ceiling_binds_paid_parent_model_and_output(tmp_path):
    cfg=config()
    cfg.learning_optimization.stages['visual_measure']=cfg.learning_optimization.stages['observe_collection']
    agent=Agent(tmp_path,PROJECT)
    job=agent.create(cfg)
    store=agent.store
    model=cfg.model_id
    try:
        ledger=ModelLedger(store)
        ledger.reserve(job,'paid','batch',model,1000,500,cfg.model_budget,cfg.limits)
        ledger.settle(job,'paid',{'model':model,'prompt_tokens':1000,'completion_tokens':500})
        store.put(job,'visual_output_retry','current',{'model':model,'output_tokens':4096,'max_calls':3})
        def check(attempt,parent='paid',tokens=4096):
            check_stage_budget(store,job,cfg,'visual_measure','batch',1000,tokens,attempt=attempt,model=model,
                               visual_retry_parent=parent)
        check(3)
        with pytest.raises(NeedsInput,match='retry count'):check(4)
        with pytest.raises(AgentError,match='已结算'):check(3,parent='another-call')
        with pytest.raises(AgentError,match='已结算'):check(3,tokens=8192)
        with pytest.raises(NeedsInput,match='retry count'):check(3,parent=None)
    finally:
        agent.close()


def test_stage_budgets_grants_versions_and_holdout_isolation(tmp_path):
    a=Agent(tmp_path,PROJECT);c=config();j=a.create(c)
    try:
        check_stage_budget(a.store,j,c,'observe_collection','one',1000,1000)
        tiny=config(budgets={**optimization()['budgets'],'collection_analysis':{'tokens':1,'requests':1,'amount':'1'}})
        with pytest.raises(NeedsInput,match='independent budget'):check_stage_budget(a.store,j,tiny,'observe_collection','one',1000,1000)
        check_stage_budget(a.store,j,tiny,'synthesize','distill',1000,1000)
        before=budget_version(a.store,j)
        result=increase_stage_budget(a.store,j,'collection_analysis',{'tokens':950000,'requests':160,'amount':'11'},reason='measured retries',operator='test',remaining_work='20 images')
        assert result['before_version_id']==before and result['budget_version_id']!=before
        assert a.store.job(j)['config']['learning_optimization']['budgets']['distill']==c.learning_optimization.budgets['distill'].model_dump()
        assert a.store.get(j,'model_budget_versions',before)
        held=config(eval_product_ids=['held'],eval_source_hashes=['abc'])
        with pytest.raises(AgentError,match='holdout'):assert_training_isolation(held,{'product':{'id':'held'}})
        with pytest.raises(AgentError,match='holdout'):assert_training_isolation(held,{'frames':[{'source_sha256':'abc'}]})
    finally:a.close()


def test_stage_retry_rate_needs_minimum_sample_before_pausing(tmp_path):
    from visual_style_agent.learning_optimization import RETRY_RATE_MIN_REQUESTS
    a=Agent(tmp_path,PROJECT);c=config();j=a.create(c);ledger=ModelLedger(a.store)
    def call(ident,key,attempt):
        ledger.reserve(j,ident,key,'mock-style-v1',10,10,policy(),Limits())
        ledger.settle(j,ident,{'model':'mock-style-v1','prompt_tokens':10,'completion_tokens':10})
        annotate(a.store,j,ident,budget_stage='collection_analysis',sub_stage=key,attempt=attempt)
    try:
        assert RETRY_RATE_MIN_REQUESTS==10
        # One early retry (1/2=50%) must not pause a large collection stage.
        call('c0','img-0',1);call('r0','img-0',2)
        check_stage_budget(a.store,j,c,'observe_collection','img-1',100,100)
        for i in range(1,8):call(f'c{i}',f'img-{i}',1)
        call('r1','img-1',2)                                   # 2/10 = 20%: allowed
        check_stage_budget(a.store,j,c,'observe_collection','img-8',100,100)
        call('r2','img-2',2)                                   # 3/11 > 20%: pause
        with pytest.raises(NeedsInput,match='retry rate'):check_stage_budget(a.store,j,c,'observe_collection','img-9',100,100)
    finally:a.close()


def test_reviewed_retry_rate_retains_history_caps_and_blocks_any_new_correction(tmp_path):
    from visual_style_agent.learning_optimization import review_retry_rate
    a=Agent(tmp_path,PROJECT);c=config();j=a.create(c);ledger=ModelLedger(a.store)
    try:
        for i in range(11):
            ident=f'call-{i}';ledger.reserve(j,ident,ident,'mock-style-v1',10,10,policy(),Limits())
            ledger.settle(j,ident,{'model':'mock-style-v1','prompt_tokens':10,'completion_tokens':10})
            annotate(a.store,j,ident,budget_stage='collection_analysis',sub_stage=ident,attempt=2 if i<3 else 1)
        with pytest.raises(NeedsInput,match='retry rate'):check_stage_budget(a.store,j,c,'observe_collection','new',100,100)
        with pytest.raises(AgentError,match='paused incident'):review_retry_rate(a.store,j,'collection_analysis',reason='Explicit user approval after contract fix',operator='user')
        a.store.status(j,'waiting_input','stage_retry_rate');before=ledger.snapshot(j);frozen=a.store.job(j)['config']
        review=review_retry_rate(a.store,j,'collection_analysis',reason='Explicit user approval after contract fix',operator='user')
        assert review['requests']==11 and review['retry_calls']==3 and review['additional_retries_allowed']==0
        assert ledger.snapshot(j)==before and a.store.job(j)['config']==frozen
        check_stage_budget(a.store,j,c,'observe_collection','new',100,100)
        with pytest.raises(NeedsInput,match='another protocol correction'):check_stage_budget(a.store,j,c,'observe_collection','new',100,100,attempt=2)
        # A later explicit approval may cover exactly one known failed answer.
        a.store.stage_started(j,'new','frozen','observe_collection')
        ledger.reserve(j,'known','new','mock-style-v1',10,10,policy(),Limits())
        ledger.settle(j,'known',{'model':'mock-style-v1','prompt_tokens':10,'completion_tokens':10})
        annotate(a.store,j,'known',budget_stage='collection_analysis',sub_stage='new',attempt=1,validation_result='failed')
        a.store.put(j,'model_request_inputs','known',{'payload':{'quality_contract':{'output_count':1,'aspects':['markings','text']}}})
        a.store.put(j,'model_validation_feedback','new',{'status':'pending','input_hash':'frozen','feedback':{'error':'Missing coverage','previous_result':{'checks':[]}}})
        grant=review_retry_rate(a.store,j,'collection_analysis',reason='Explicit approval for this answer only',operator='user',correction_stage='new')
        assert grant['parent_call_id']=='known' and grant['attempt']==2 and grant['additional_retries_allowed']==1
        refined=a.store.get(j,'model_validation_feedback','new')['feedback']['error']
        assert 'Missing required check pairs:' in refined and 'markings' in refined and 'text' in refined
        assert len(a.store.records(j,'model_validation_feedback_history'))==1
        check_stage_budget(a.store,j,c,'observe_collection','new',100,100,attempt=2)
        with pytest.raises(NeedsInput,match='another protocol correction'):check_stage_budget(a.store,j,c,'observe_collection','other',100,100,attempt=2)
        ledger.reserve(j,'corrected','new','mock-style-v1',10,10,policy(),Limits())
        ledger.settle(j,'corrected',{'model':'mock-style-v1','prompt_tokens':10,'completion_tokens':10})
        annotate(a.store,j,'corrected',budget_stage='collection_analysis',sub_stage='new',attempt=2,parent_call_id='known')
        check_stage_budget(a.store,j,c,'observe_collection','next',100,100)
        with pytest.raises(NeedsInput,match='another protocol correction'):check_stage_budget(a.store,j,c,'observe_collection','other',100,100,attempt=2)
    finally:a.close()


def test_quality_issue_object_normalization_preserves_every_defect_field():
    issue={'category':'layout','description':'Visible wrong seam','repair':'Retain seam','severity':'high'}
    original={'issues':[issue,'Existing defect'],'passed':False}
    repaired,changes,failed=local_repair('evaluate',original,{})
    assert json.loads(repaired['issues'][0])==issue and repaired['issues'][1]=='Existing defect'
    assert not repaired['passed'] and original['issues'][0]==issue and not failed
    assert changes==[{'field':'issues:0','action':'serialize_issue_object_losslessly'}]


@pytest.mark.parametrize('fault',[None,'color','duplicate','foreign_asset','unknown_aspect'])
def test_authorized_missing_checks_policy_covers_only_markings_text_with_valid_existing_evidence(tmp_path,fault):
    from test_quality import evidence
    from visual_style_agent.learning_optimization import authorize_missing_checks,grant_known_missing_checks
    assets,contract,response=evidence(tmp_path);response['is_mock']=True
    response['checks']=[r for r in response['checks'] if r['aspect'] not in {'markings','text'}]
    if fault=='color':response['checks']=[r for r in response['checks'] if r['aspect']!='color']
    elif fault=='duplicate':response['checks'].append(deepcopy(response['checks'][0]))
    elif fault=='foreign_asset':response['checks'][0]['output_asset_ids']=['foreign']
    elif fault=='unknown_aspect':response['checks'][0]['aspect']='unknown'
    a=Agent(tmp_path/'data',PROJECT);c=AgentConfig(image_set_version=1,model_budget=policy());j=a.create(c,target=assets[0]['path']);stage='known-failed'
    ledger=ModelLedger(a.store);ledger.reserve(j,'known',stage,'mock-style-v1',1000,100,c.model_budget,c.limits);ledger.settle(j,'known',{'model':'mock-style-v1','prompt_tokens':10,'completion_tokens':10})
    annotate(a.store,j,'known',task='evaluate',budget_stage='eval',sub_stage=stage,attempt=1,validation_result='failed')
    a.store.stage_started(j,stage,'frozen','evaluate');a.store.put(j,'model_request_inputs','known',{'input_hash':'frozen','payload':{'plan':{'count':1,'rule_ids':[]},'quality_contract':contract}})
    a.store.put(j,'model_validation_feedback',stage,{'input_hash':'frozen','status':'pending','feedback':{'error':'Missing coverage','previous_result':response}})
    a.store.put(j,'stage_retry_rate_reviews','eval',{'requests':11,'retry_calls':3});a.store.status(j,'waiting_input','stage_retry_rate')
    try:
        assert grant_known_missing_checks(a.store,j,'evaluate',stage) is None
        before=ledger.snapshot(j);authorize_missing_checks(a.store,j,reason='Explicit user approval for marking/text omissions only',operator='user')
        result=grant_known_missing_checks(a.store,j,'evaluate',stage)
        if fault:assert result is None and not a.store.records(j,'stage_retry_correction_grants')
        else:
            assert result['attempt']==2 and result['parent_call_id']=='known' and result['missing_checks']==[[0,'markings'],[0,'text']]
            assert grant_known_missing_checks(a.store,j,'evaluate',stage)==result
            assert 'Missing required check pairs:' in a.store.get(j,'model_validation_feedback',stage)['feedback']['error']
        assert ledger.snapshot(j)==before and a.store.job(j)['config']['total_token_limit']==c.total_token_limit
    finally:a.close()


def test_l1_repairs_drop_foreign_duplicates_default_arrangement_and_l2_missing():
    row={'asset_id':'a','role':'closeup','scene':'studio','colors':[],'detail_scope':'unknown','shared_colors':[],'evidence':'visible','uncertain':[]}
    response={'is_mock':True,'frames':[row,row.copy(),row|{'asset_id':'foreign'}]}
    fixed,repairs,missing=local_repair('observe_collection',response,{'frames':[{'asset_id':'a'},{'asset_id':'b'}]})
    assert len(fixed['frames'])==1 and fixed['frames'][0]['role']=='detail' and fixed['frames'][0]['arrangement']==''
    assert len(repairs)==4 and missing==['b']


def test_l1_repairs_remove_unsupported_color_and_preserve_reported_font_fields():
    from visual_style_agent.collection_design import conservative_sharing,validate_collection_observation

    row={'asset_id':'seed@26','role':'information','scene':'promotion','product_scope':'other_product',
        'is_color_card':True,'colors':['white','blue'],'detail_scope':'shared_explicit',
        'shared_colors':['white','blue'],'evidence':'a different product','uncertain':[]}
    payload={'frames':[{'asset_id':row['asset_id']}]}
    fixed,repairs,missing=local_repair('observe_collection',{'is_mock':False,'frames':[row]},payload)
    frame=validate_collection_observation(conservative_sharing(fixed,payload),payload)['frames'][0]
    assert not missing and repairs==[{'asset_id':'seed@26','action':'discard_non_target_color_claim'}]
    assert not frame['colors'] and not frame['is_color_card'] and frame['uncertain']
    assert row['colors']==['white','blue'] and row['is_color_card']

    original={'presentation':[{'asset_id':'seed:1','labels':[{'font_weight':'italic'},{'font_weight':'bold'}]}]}
    fixed,repairs,missing=local_repair('observe',original,{})
    assert fixed==original
    assert not missing and not repairs


def test_compiler_requires_explicit_missing_fields_without_changing_model_rules(tmp_path):
    from visual_style_agent.pi_runtime import PiRuntime

    effective=config()
    a=Agent(tmp_path,PROJECT);j=a.create(effective)
    runtime=PiRuntime(a.store,j,effective,PROJECT,None)
    candidate=style()
    candidate['rules']=[r for r in candidate['rules'] if r['dimension']=='layout']
    payload={'style':candidate,'optimization_chunk':'layout'}
    try:
        with pytest.raises(NeedsInput,match='missing_dimensions.*missing_layers') as error:
            runtime.validate_result('synthesize',candidate,payload)
        assert error.value.reason=='learning_incomplete'
        incomplete=candidate|{'rules':[{'id':'layout'}]}
        with pytest.raises(NeedsInput,match=r'rules\[0\].dimension.*rules\[0\].layer'):
            runtime.validate_result('synthesize',incomplete,payload)
        candidate.update(missing_layers=['category','task_recipe'],missing_dimensions=['detail','lighting','outfit','product'])
        fixed=runtime.validate_result('synthesize',candidate,payload)
        assert fixed['rules']==candidate['rules']
        assert fixed['missing_layers']==['category','task_recipe']
        assert fixed['missing_dimensions']==['detail','lighting','outfit','product']
        assert not a.store.records(j,'compiled_style_normalizations')
        with pytest.raises(AgentError,match='another dimension'):
            runtime.validate_result('synthesize',candidate,payload|{'optimization_chunk':'lighting'})
    finally:a.close()


def test_optimized_learning_runs_chunks_quality_report_and_stops_before_unverified_promotion(tmp_path,monkeypatch):
    install_collection(monkeypatch);monkeypatch.delenv('VSA_RELAY_LIVE_ENABLED',raising=False)
    a=Agent(tmp_path,PROJECT);j=a.create(config())
    try:
        summary=a.run(j)
        assert summary['reason']=='learning_evaluation'
        artifact=a.store.records(j,'skill_artifacts')[0]
        from visual_style_agent.skills import load_skill
        loaded=load_skill(artifact)
        assert loaded['quality']['passed'] and len(loaded['style']['rules'])==10
        assert all(f'## {i}.' in loaded['instructions'] for i in range(1,7))
        assert len([r for r in a.store.db.execute("SELECT * FROM stages WHERE job=? AND key LIKE 'style-synthesize-chunk-%'",(j,))])==5
        audit=report(a.store,j);assert audit['reconciliation']['ok'] and audit['calls']
        assert all('idempotency_key' in r for r in audit['calls'])
        before=a.store.counters(j)['model_requests'];a.run(j)
        assert a.store.counters(j)['model_requests']==before
        assert not a.store.records(j,'learning_reviews')
    finally:a.close()


def test_baseline_replay_actual_supplier_cost_explains_entire_difference():
    from pathlib import Path
    from visual_style_agent.model_audit import billed_amount
    rows=json.loads((Path(__file__).parent/'fixtures/production/baseline-calls.json').read_text())
    settled=[r for r in rows if r['receipt']]
    actual=sum(billed_amount(json.loads(r['reservation']),json.loads(r['receipt'])) for r in settled)
    old=sum(billed_amount(json.loads(r['reservation']),json.loads(r['receipt']),legacy=True) for r in settled)
    assert len(rows)==375 and len(settled)==374
    assert old==6022360320 and actual==2973505000 and old-actual==3048855320
    assert sum(json.loads(r['receipt'])['prompt_tokens'] for r in settled)==2334972
    assert sum(json.loads(r['receipt'])['completion_tokens'] for r in settled)==706254


def test_rev4_fixture_is_blocked_and_single_product_rules_are_explicit():
    from pathlib import Path
    s=json.loads((Path(__file__).parent/'fixtures/production/rev4-style.json').read_text())
    result=quality_report(s,s['support_products'])
    assert not result['passed'] and result['dimensions']['layout']==14
    assert result['max_dimension_share']==14/19
    single=[r['id'] for r in s['rules'] if len(r['evidence'])==1]
    assert single==['R06','R07','R08','R09','R15']
    # Legacy rules have no explicit type/scope. Never silently claim that they
    # already satisfy the new schema by assigning inferred defaults.
    assert any(i['error']=='missing_type_or_scope' for i in result['issues'])


def test_relook_quota_and_exact_reason_are_required(tmp_path):
    from visual_style_agent.learning_optimization import authorize_relook
    a=Agent(tmp_path,PROJECT);c=config();j=a.create(c)
    try:
        with pytest.raises(AgentError,match='Re-look needs'):authorize_relook(a.store,j,c,'x',{})
        payload={'re_look_reason':'unreadable label','re_look_asset_ids':['a'],'re_look_scope_asset_ids':list('abcdefghij'),
            're_look_stage':'palette','source_previews':[{'asset_id':'a'}]}
        a.store.put(j,'model_call_details','parent',{'call_id':'parent','sub_stage':'palette'})
        a.store.put(j,'model_request_inputs','parent',{'payload':{'frames':[{'asset_id':i} for i in 'abcdefghij']}})
        authorize_relook(a.store,j,c,'a',payload);authorize_relook(a.store,j,c,'a',payload)
        with pytest.raises(NeedsInput,match='quota exhausted'):
            authorize_relook(a.store,j,c,'b',payload|{'re_look_asset_ids':['b'],'source_previews':[{'asset_id':'b'}]})
    finally:a.close()


def test_optimized_single_source_cache_binds_content_and_schema(tmp_path,monkeypatch):
    from test_collection_design import album
    from visual_style_agent.collection_design import freeze_collection,visual_batch
    from visual_style_agent.pi_runtime import PiRuntime
    from visual_style_agent.adapters import Tools
    c=config();a=Agent(tmp_path/'data',PROJECT);j=a.create(c);tools=Tools(a.store,j,c)
    runtime=PiRuntime(a.store,j,c,PROJECT,tools)
    try:
        snapshot=freeze_collection(album(tmp_path/'images'))
        payload=visual_batch(snapshot,snapshot['assets'][:1],tmp_path/'previews');payload.pop('product_reference',None)
        result=runtime.run('observation-a','observe_collection',payload)
        count=a.store.counters(j)['model_requests']
        renamed=deepcopy(payload);renamed['frames'][0]['asset_id']='same-product@renamed'
        renamed['source_previews'][0]['asset_id']='same-product@renamed'
        second=runtime.run('observation-b','observe_collection',renamed)
        assert second['frames'][0]['asset_id']=='same-product@renamed'
        assert a.store.counters(j)['model_requests']==count
        from visual_style_agent import learning_optimization
        original=learning_optimization.response_schema
        monkeypatch.setattr(learning_optimization,'response_schema',lambda task:original(task)|{'description':'new observation version'})
        runtime.run('observation-c','observe_collection',renamed)
        assert a.store.counters(j)['model_requests']==count+1
    finally:runtime.close();a.close()


def test_missing_compiler_coverage_is_returned_to_model_once_then_pauses(tmp_path,monkeypatch):
    from visual_style_agent.pi_runtime import PiRuntime

    monkeypatch.setenv('VSA_RELAY_LIVE_ENABLED','1')
    monkeypatch.setenv('VSA_RELAY_API_KEY','OFFLINE_FIXTURE')
    provider=tmp_path/'missing-coverage.mjs'
    adapter=(PROJECT/'services/pi-runner/providers/relay-chat.mjs').as_uri()
    provider.write_text('import {createStream as relay} from '+json.dumps(adapter)+';'+'''
export function createStream(args){return relay(args,async(_url,options)=>{
    const body=JSON.parse(options.body);
    const content=JSON.stringify({is_mock:false,rules:[{id:'layout'}]});
    const message={role:'assistant',content};
    return Response.json({model:body.model,choices:[{index:0,finish_reason:'stop',message}],
        usage:{prompt_tokens:40,completion_tokens:20,total_tokens:60}});
});}
''')
    profile={'model_id':'mock-style-v1','provider_module':str(provider),'model_location':'local'}
    effective=AgentConfig(execution='custom',learning_only=True,image_adapter='disabled',text_model=profile,vision_model=profile,
                          model_budget=policy(),limits=Limits(image_calls=0),learning_optimization=optimization())
    agent=Agent(tmp_path/'data',PROJECT);job=agent.create(effective)
    from visual_style_agent.adapters import Tools
    from visual_style_agent.model_budget import ModelLedger
    runtime=PiRuntime(agent.store,job,effective,PROJECT,Tools(agent.store,job,effective))
    payload={'optimization_chunk':'layout','compilation_contract':{'dimension':'layout'},'style':style()}
    try:
        with pytest.raises(NeedsInput) as paused:runtime.run('incomplete-layout','synthesize',payload)
        assert paused.value.reason=='learning_incomplete'
        for field in ('missing_dimensions','missing_layers','rules[0].dimension','rules[0].layer'):
            assert field in str(paused.value)
        assert len(ModelLedger(agent.store).snapshot(job)['calls'])==2
        assert [e['type'] for e in agent.store.events(job)].count('model_validation_retry')==1
        assert not agent.store.records(job,'compiled_style_normalizations')
    finally:runtime.close();agent.close()


def test_collection_repair_preserves_labels_and_narrows_layout_once():
    from visual_style_agent.learning_optimization import narrow_payload
    from test_presentation import frame
    presentation=frame('a')
    label=presentation['labels'][0]
    label['kind']='infographic'
    row={'asset_id':'a','role':'detail','scene':'studio','colors':[],'arrangement':'',
         'detail_scope':'unknown','shared_colors':[],'evidence':'visible','uncertain':[],'presentation':presentation}
    payload={'frames':[{'asset_id':'a'},{'asset_id':'b'}], 'carousel_layout_assets':['a','b'],
             'source_previews':[{'asset_id':'a'},{'asset_id':'b'}]}
    result,repairs,failed=local_repair('observe_collection',{'frames':[row]},payload)
    assert result['frames'][0]['presentation']['labels']==[label|{'kind':'other'}]
    assert label['kind']=='infographic' and repairs[0]['original']=='infographic' and failed==['b']
    partial=narrow_payload(payload,failed)
    assert partial['carousel_layout_assets']==['b'] and partial['source_previews']==partial['frames']==[{'asset_id':'b'}]
    with pytest.raises(NeedsInput,match='局部修复'):
        narrow_payload(partial,failed)


def test_pilot_rule_retry_is_bound_to_one_settled_parent_and_stage(tmp_path):
    from visual_style_agent.model_recovery import authorize_rule_evidence_retry
    from test_v4_learning import usage
    agent=Agent(tmp_path,PROJECT)
    try:
        stage='round-1-revise-delta'
        settings=config(stages={'refine_style':{'max_retries':1}})
        job=agent.create(settings,request_extra={'pilot_admission':{'platform':'vip','manifest_sha256':'fixture'}})
        store=agent.store
        ledger=ModelLedger(store)
        store.stage_started(job,stage,'input','refine_style')
        for call in ('first','second'):
            ledger.reserve(job,call,stage,settings.model_id,10,100,settings.model_budget,settings.limits)
            ledger.settle(job,call,usage())
        note='One evidence-only retry'
        error='Refinement cites unknown evidence'
        store.status(job,'failed',error)
        store.put(job,'model_validation_feedback',stage,{'status':'pending','input_hash':'input','feedback':{'error':error}})
        store.put(job,'model_request_inputs','second',{'input_hash':'input','payload':{'compilation_contract':{'purpose':'round_style_delta'},
                  'observations':[{'product_id':'seed'},{'product_id':'current'}]}})
        grant=authorize_rule_evidence_retry(store,job,stage,note)
        assert grant['product_ids']==['seed','current'] and grant['parent_call_id']=='second'
        assert authorize_rule_evidence_retry(store,job,stage,note)==grant
        check_stage_budget(store,job,settings,'refine_style',stage,10,100,attempt=3)
        for key,attempt in ((stage,4),('round-2-revise-delta',3)):
            with pytest.raises(NeedsInput,match='retry count'):
                check_stage_budget(store,job,settings,'refine_style',key,10,100,attempt=attempt)
        ledger.reserve(job,'third',stage,settings.model_id,10,100,settings.model_budget,settings.limits)
        with pytest.raises(NeedsInput,match='retry count'):
            check_stage_budget(store,job,settings,'refine_style',stage,10,100,attempt=3)
    finally:
        agent.close()
