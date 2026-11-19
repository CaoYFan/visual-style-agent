import copy
import subprocess
from pathlib import Path

import pytest
from PIL import Image

from visual_style_agent.domain import AgentConfig,AgentError
from visual_style_agent.engine import Agent
from visual_style_agent.quality import contract,view_bytes
from visual_style_agent.storage import file_hash
from visual_style_agent.validation import validate_evaluation


def test_node_stage_evidence_and_budget_contracts():
    project=Path(__file__).resolve().parents[1]
    result=subprocess.run(['node','--test','services/pi-runner/stage-contract.test.mjs'],cwd=project,
                          capture_output=True,text=True,timeout=20)
    assert result.returncode==0,result.stdout+result.stderr


def evidence(tmp_path):
    assets=[]
    for name,color in [('target','gray'),('output','silver')]:
        path=tmp_path/f'{name}.png';Image.new('RGB',(120,160),color).save(path)
        assets.append({'path':str(path),'sha256':file_hash(path)})
    frozen=contract(assets[0],assets[1:])
    checks=[{'aspect':aspect,'status':'match','output_index':0,
             'target_observation':'Visible target detail','output_observation':'Matching output detail',
             'target_asset_ids':[frozen['views'][0]['asset_id']],
             'output_asset_ids':[frozen['views'][3]['asset_id']],'repair':''} for aspect in frozen['aspects']]
    return assets,frozen,{'passed':True,'issues':[],'findings':[],'checks':checks,'is_mock':False}


def test_positive_prose_is_not_a_failure_and_contradiction_is_rejected(tmp_path):
    _,frozen,result=evidence(tmp_path)
    assert validate_evaluation(result,{'count':1,'rule_ids':[]},frozen)['passed']
    result.update(passed=False,issues=['Background is clean and garment is preserved'])
    with pytest.raises(AgentError,match='contradict'):validate_evaluation(result,{'count':1,'rule_ids':[]},frozen)


@pytest.mark.parametrize('fault',[None,'nonempty','unbound','identity','output'])
def test_empty_layout_uses_exact_frozen_plan_and_still_requires_output_pixels(tmp_path,fault):
    from visual_style_agent.quality import planned_layout_scope
    assets,_,result=evidence(tmp_path)
    plan={'count':1,'rule_ids':[],'presentation':{'garments':[],'models':[],'labels':[]}}
    frozen=contract(assets[0],assets[1:],presentation=plan['presentation'])
    result['presentation']=[{'asset_id':frozen['views'][3]['asset_id'],'frame_type':'detail','garments':[],'models':[],'labels':[],'uncertain':[]}]
    for kind in ('garments','models','labels'):
        result['checks'].append({'aspect':'layout:'+kind,'status':'match','output_index':0,
            'target_observation':'Frozen plan declares no '+kind,'output_observation':'No '+kind+' observed in output',
            'target_asset_ids':[],
            'output_asset_ids':[frozen['views'][3]['asset_id']],'repair':''})
    if fault=='nonempty':plan['presentation']['models']=[{'pose':'front'}]
    elif fault=='unbound':frozen['requirements'][-2]['instruction']='Unbound plan'
    elif fault=='identity':result['checks'][0]['target_asset_ids']=[]
    elif fault=='output':result['checks'][-1]['output_asset_ids']=[]
    if fault:
        with pytest.raises((AgentError,ValueError)):validate_evaluation(result,plan,frozen)
    else:
        assert planned_layout_scope(plan,frozen)['aspects']==['layout:garments','layout:models','layout:labels']
        assert validate_evaluation(result,plan,frozen)['checks']==result['checks']


def test_planned_layout_does_not_override_conflicting_output_geometry(tmp_path):
    import json
    assets,_,result=evidence(tmp_path)
    box={'x':0.2,'y':0.18,'width':0.6,'height':0.6}
    plan={'count':1,'rule_ids':[],'presentation':{'garments':[box],'models':[],'labels':[]}}
    frozen=contract(assets[0],assets[1:],presentation=plan['presentation'])
    plan=json.loads(json.dumps(plan,sort_keys=True))  # Saved plans may reorder JSON object keys.
    result['presentation']=[{'asset_id':frozen['views'][3]['asset_id'],'frame_type':'detail','garments':[box|{'height':1.0,'y':0.0}],'models':[],'labels':[],'uncertain':[]}]
    for kind in ('garments','models','labels'):
        result['checks'].append({'aspect':'layout:'+kind,'status':'match','output_index':0,
            'target_observation':'Frozen planned layout','output_observation':'Claimed match',
            'target_asset_ids':[],'output_asset_ids':[frozen['views'][3]['asset_id']],'repair':''})
    with pytest.raises(AgentError,match='contradict'):validate_evaluation(result,plan,frozen)


@pytest.mark.parametrize('fault',['missing','duplicate','target','other_output','unknown','not_applicable','repair'])
def test_checks_cannot_skip_or_borrow_evidence(tmp_path,fault):
    _,frozen,result=evidence(tmp_path)
    if fault=='missing':result['checks'].pop()
    elif fault=='duplicate':result['checks'].append(copy.deepcopy(result['checks'][0]))
    elif fault=='target':result['checks'][0]['target_asset_ids']=result['checks'][0]['output_asset_ids']
    elif fault=='other_output':frozen['views'][3]['output_index']=1
    elif fault=='unknown':result['checks'][0]['output_asset_ids']=['guessed-id']
    elif fault=='not_applicable':result['checks'][0]['status']='not_applicable'
    elif fault=='repair':result['checks'][0]['status']='mismatch';result['passed']=False
    with pytest.raises(AgentError):validate_evaluation(result,{'count':1,'rule_ids':[]},frozen)


def lower_leg_quality(tmp_path):
    assets,_,result=evidence(tmp_path)
    frozen=contract(assets[0],assets[1:],preserve=['High-waist fit','Belt loops'])
    for index in (0,1):
        result['checks'].append({'aspect':f'preserve:{index}','status':'not_applicable','output_index':0,
            'target_observation':'Target waist feature is visible in the original',
            'output_observation':'Waist is outside the planned lower-leg crop',
            'target_asset_ids':[frozen['views'][0]['asset_id']],'output_asset_ids':[frozen['views'][3]['asset_id']],'repair':''})
    return assets,frozen,result,{'count':1,'rule_ids':[],'prompt':'裤脚特写，取景仅含小腿至裤脚局部。'}


def test_declared_single_leg_detail_excludes_off_frame_waist(tmp_path):
    _,frozen,result,plan=lower_leg_quality(tmp_path)
    plan['prompt']='结构特写图：聚焦裤腿正面竖向拼缝，取景仅含单腿局部，不出现面部与模特。'
    assert validate_evaluation(result,plan,frozen,allow_planned_crops=True)['passed']


@pytest.mark.parametrize('fault',[None,'full_body','occluded','identity','color'])
def test_only_declared_detail_crops_exclude_off_frame_preserve_features(tmp_path,fault):
    from visual_style_agent.quality import planned_crop_scope
    _,frozen,result,plan=lower_leg_quality(tmp_path)
    with pytest.raises(AgentError,match='cannot be skipped'):validate_evaluation(result,plan,frozen)
    if fault=='full_body':plan['prompt']='全身展示，站立正面展示完整裤装。'
    elif fault=='occluded':result['checks'][-1]['output_observation']='Waist is obscured by a hand'
    elif fault in {'identity','color'}:next(r for r in result['checks'] if r['aspect']==fault)['status']='not_applicable'
    if fault:
        with pytest.raises(AgentError,match='cannot be skipped'):validate_evaluation(result,plan,frozen,allow_planned_crops=True)
    else:
        assert validate_evaluation(result,plan,frozen,allow_planned_crops=True)['passed']
        assert planned_crop_scope(plan,frozen)['excluded_preserve_ids']==['preserve:0','preserve:1']


def test_paid_crop_response_is_revalidated_without_rebilling_or_changing_observations(tmp_path):
    import json
    from visual_style_agent.adapters import Tools
    from visual_style_agent.domain import Limits
    from visual_style_agent.model_budget import ModelLedger
    from visual_style_agent.pi_runtime import PiRuntime
    from test_v4_learning import policy,usage
    from test_production_learning import optimization
    assets,frozen,response,plan=lower_leg_quality(tmp_path)
    color=next(r for r in response['checks'] if r['aspect']=='color');color.update(status='mismatch',repair='Match the observed target color')
    response.update(passed=False,issues=[{'message':'Visible color differs','repair':'Match the target color'}])
    module=tmp_path/'offline.mjs';module.write_text('export function createStream(){throw Error("Offline only")}')
    c=AgentConfig(execution='custom',learning_only=True,image_adapter='disabled',image_set_version=1,
        provider_module=str(module),model_location='local',model_budget=policy(),limits=Limits(image_calls=0),learning_optimization=optimization())
    project=Path(__file__).resolve().parents[1];a=Agent(tmp_path/'data',project);j=a.create(c);runtime=PiRuntime(a.store,j,c,project,Tools(a.store,j,c))
    ledger=ModelLedger(a.store);key='crop-qa';a.store.stage_started(j,key,'frozen','evaluate')
    ledger.reserve(j,'paid',key,'mock-style-v1',1000,500,c.model_budget,c.limits);ledger.settle(j,'paid',usage())
    raw={'stage':key,'model':'mock-style-v1','stop_reason':'stop','text':json.dumps(response)}
    a.store.put(j,'provider_responses','paid',raw);payload={'plan':plan,'quality_contract':frozen}
    try:
        before=ledger.snapshot(j);result=runtime._paid_collection_response(key,payload,'frozen','mock-style-v1','evaluate')
        assert result and not result['passed'] and len(result['checks'])==8
        assert [r['status'] for r in result['checks'][-2:]]==['not_applicable','not_applicable']
        assert a.store.get(j,'provider_responses','paid')==raw and ledger.snapshot(j)==before and runtime.process is None
        assert a.store.records(j,'quality_scope_receipts') and a.store.get(j,'paid_response_normalizations','paid')
    finally:runtime.close();a.close()


def test_waist_crop_keeps_waist_features_required_and_only_excludes_unseen_legs(tmp_path):
    from visual_style_agent.quality import planned_crop_scope
    assets,_,result=evidence(tmp_path)
    frozen=contract(assets[0],assets[1:],preserve=['Wide-leg silhouette','Vertical front panel seams','High-waist fit','Belt loops'])
    for index in range(4):
        result['checks'].append({'aspect':f'preserve:{index}','status':'not_applicable' if index<2 else 'match','output_index':0,
            'target_observation':'Visible target feature','output_observation':'Legs outside waist-only crop' if index<2 else 'Visible matching waist feature',
            'target_asset_ids':[frozen['views'][0]['asset_id']],'output_asset_ids':[frozen['views'][3]['asset_id']],'repair':''})
    plan={'count':1,'rule_ids':[],'prompt':'腰头特写，取景仅含腰头局部。'}
    assert planned_crop_scope(plan,frozen)['excluded_preserve_ids']==['preserve:0','preserve:1']
    assert validate_evaluation(result,plan,frozen,allow_planned_crops=True)['passed']
    result['checks'][-1]['status']='not_applicable'
    with pytest.raises(AgentError,match='cannot be skipped'):validate_evaluation(result,plan,frozen,allow_planned_crops=True)


def test_paid_revalidation_preserves_failed_response_and_refreshes_only_error(tmp_path):
    import json
    from visual_style_agent.adapters import Tools
    from visual_style_agent.model_budget import ModelLedger
    from visual_style_agent.pi_runtime import PiRuntime
    from test_v4_learning import policy,usage
    _,frozen,response,plan=lower_leg_quality(tmp_path)
    response['checks'][0]['target_asset_ids']=[]
    c=AgentConfig(image_set_version=1,model_budget=policy());project=Path(__file__).resolve().parents[1]
    a=Agent(tmp_path/'data',project);j=a.create(c);runtime=PiRuntime(a.store,j,c,project,Tools(a.store,j,c));ledger=ModelLedger(a.store)
    key='failed-qa';a.store.stage_started(j,key,'frozen','evaluate');ledger.reserve(j,'paid',key,c.model_id,1000,500,c.model_budget,c.limits);ledger.settle(j,'paid',usage())
    raw={'stage':key,'model':c.model_id,'stop_reason':'stop','text':json.dumps(response)};a.store.put(j,'provider_responses','paid',raw)
    pending={'input_hash':'frozen','status':'pending','feedback':{'error':'Old scope error','previous_result':response}};a.store.put(j,'model_validation_feedback',key,pending)
    try:
        before=ledger.snapshot(j)
        assert runtime._paid_collection_response(key,{'plan':plan,'quality_contract':frozen},'frozen',c.model_id,'evaluate') is None
        refreshed=a.store.get(j,'model_validation_feedback',key)
        assert refreshed['feedback']['error']=='Quality check needs target evidence'
        assert refreshed['feedback']['previous_result']==response and a.store.records(j,'model_validation_feedback_history')==[pending]
        assert a.store.get(j,'provider_responses','paid')==raw and ledger.snapshot(j)==before and runtime.process is None
        assert runtime._paid_collection_response(key,{'plan':plan,'quality_contract':frozen},'frozen',c.model_id,'evaluate') is None
        assert len(a.store.records(j,'model_validation_feedback_history'))==1
    finally:runtime.close();a.close()


def test_product_qa_context_scopes_identity_and_unauthorized_captions_without_changing_skill():
    from visual_style_agent.quality import product_evaluation_context
    original={'loaded':{'style':{'rules':[{'id':'caption','instruction':'Use a bottom-left caption','exceptions':['Source facts do not transfer']}]}},'plan':{'presentation':{'labels':[]}}}
    before=copy.deepcopy(original);projected=product_evaluation_context(original,[])
    assert original==before and projected['target_product_policy']['version']==1
    assert projected['target_product_policy']['approved_labels']==[]
    assert projected['loaded']['style']['rules'][0]['instruction']==original['loaded']['style']['rules'][0]['instruction']
    assert len(projected['loaded']['style']['rules'][0]['exceptions'])==2
    assert product_evaluation_context(original,['Approved copy'])['loaded']==original['loaded']


@pytest.mark.parametrize('legacy',[True,False])
def test_scoped_qa_keeps_paid_legacy_and_new_context_cache_identities(tmp_path,monkeypatch,legacy):
    from visual_style_agent.adapters import Tools
    from visual_style_agent.model_budget import ModelLedger
    from visual_style_agent.pi_runtime import PiRuntime
    from visual_style_agent.storage import digest
    from test_v4_learning import policy,usage
    c=AgentConfig(image_set_version=1,model_budget=policy());project=Path(__file__).resolve().parents[1];a=Agent(tmp_path/'data',project);j=a.create(c)
    payload={'quality_contract':{'version':4,'requirements':[],'aspects':[],'views':[],'has_target':False,'output_count':1},
        'plan':{'count':1,'width':1024,'height':1024,'rule_ids':[]},'loaded':{'sha256':'a'*64,'style':{'rules':[]}},'outputs':[]}
    identity={'task':'evaluate','payload':payload,'model':c.model_id,'provider':c.provider_module,'execution':c.execution,'workflow_version':4,
        'quality_contract_version':4,'quality_context':'independent_pixels_v1' if legacy else 'independent_target_product_v2'}
    if not legacy:identity['quality_approved_labels']=[]
    key='paid-qa';a.store.stage_started(j,key,digest(identity),'evaluate')
    a.store.stage_done(j,key,{'is_mock':True,'passed':True,'issues':[],'findings':[],'checks':[]})
    ledger=ModelLedger(a.store);ledger.reserve(j,'paid',key,c.model_id,1000,100,c.model_budget,c.limits);ledger.settle(j,'paid',usage())
    a.store.put(j,'model_request_inputs','paid',{'payload':{} if legacy else {'target_product_policy':{'version':1}}})
    runtime=PiRuntime(a.store,j,c,project,Tools(a.store,j,c))
    def forbidden():raise AssertionError('A frozen paid QA context must not call a provider again')
    monkeypatch.setattr(runtime,'start',forbidden)
    try:
        before=ledger.snapshot(j);assert runtime.run(key,'evaluate',payload)['passed']
        assert ledger.snapshot(j)==before and runtime.process is None
    finally:runtime.close();a.close()


def test_occluded_detail_is_uncertainty_and_does_not_become_an_invented_defect(tmp_path):
    _,frozen,result=evidence(tmp_path)
    result['checks'][2].update(status='uncertain',target_observation='Collar area partly obscured',
                                output_observation='Three visible buttons; target total cannot be established')
    result['passed']=False
    checked=validate_evaluation(result,{'count':1,'rule_ids':[]},frozen)
    assert checked['findings'][0]['severity']=='warning'
    assert 'obscured' in checked['findings'][0]['message']
    assert checked['findings'][0]['repair']


def test_views_reproduce_source_hash_and_changed_source_is_rejected(tmp_path):
    assets,frozen,_=evidence(tmp_path)
    assert len(frozen['views'])==6
    first=view_bytes(assets[0],frozen['views'][1]);assert first==view_bytes(assets[0],frozen['views'][1])
    Path(assets[0]['path']).write_bytes(b'changed')
    with pytest.raises(AgentError,match='hash'):view_bytes(assets[0],frozen['views'][1])


def test_acceptance_items_cover_occlusion_open_state_and_mark_readability(tmp_path):
    assets,_,_=evidence(tmp_path)
    frozen=contract(assets[0],assets[1:],['真实翻领','现有纽扣数量与位置','门襟','已有胸前小标识'])
    assert len(frozen['requirements'])==7
    text=' '.join(r['instruction'] for r in frozen['requirements'])
    assert '遮挡' in text and '开合' in text and '逐字' in text
    assert set(r['id'] for r in frozen['requirements'])<=set(frozen['aspects'])


def test_uncertainty_routes_to_human_review_without_auto_generation(tmp_path,monkeypatch):
    from visual_style_agent.pi_runtime import PiRuntime
    original=PiRuntime.run
    def model(runtime,key,task,payload):
        result=original(runtime,key,task,payload)
        if task=='evaluate':
            result.update(passed=False,issues=['Unclear small mark'],findings=[{
                'category':'image_slot','severity':'warning','message':'Unclear small mark',
                'repair':'Human comparison required','rule_id':None,'output_index':0}],checks=[{
                'aspect':'markings','status':'uncertain','output_index':0,'target_observation':'Unreadable mark',
                'output_observation':'Unreadable mark','target_asset_ids':[],
                'output_asset_ids':[payload['quality_contract']['views'][-1]['asset_id']],'repair':''}])
        return result
    monkeypatch.setattr(PiRuntime,'run',model)
    agent=Agent(tmp_path/'data')
    try:
        job=agent.create(AgentConfig(max_auto_repairs=2,limits={'image_calls':1}),demo_target=True)
        result=agent.run(job)
        assert result['status']=='waiting_confirmation' and result['usage']['image_calls']==1
        assert not result['review']['bundle']['run']['execution_validated']
    finally:agent.close()
