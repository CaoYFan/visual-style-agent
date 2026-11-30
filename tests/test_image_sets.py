"""Image-set contracts and receipt checks; all pixels are synthetic fixtures."""
from copy import deepcopy
from pathlib import Path

from PIL import Image
import pytest

from visual_style_agent.domain import AgentConfig,AgentError
from visual_style_agent.engine import Agent
from visual_style_agent.image_sets import validate_plan,record_slot,overview,validate_group,transferable_recipes
from visual_style_agent.storage import file_hash

PROJECT=Path(__file__).resolve().parents[1]


def loaded():
    return {'collections':{'products':[{'product_id':'seed','design':{'sequence':[{'occurrence_id':f'seed#{i}','asset_id':'t'} for i in range(1,4)]}}]},
        'presentation':{'templates':[{'asset_id':'t'}]},'recipes':[{'id':'r','source_asset_id':'t','rule_ids':['r1']}],
        'style':{'rules':[{'id':'r1','scope':'general'}]}}


def plan():
    return {'is_mock':True,'source_product_id':'seed','slots':[{'id':f's{i}','position':i,'title':'fixture','source_occurrence_ids':[f'seed#{i}'],
        'template_asset_id':'t','recipe_id':'r','brief':'fixture front garment only','required_target_views':['front'],'blocked_reason':'','adaptation':'single target color'} for i in range(1,4)]}


def test_complete_plan_keeps_source_order_and_unknown_target_back_is_blocked():
    p=plan();p['slots'][1]['required_target_views']=['back']
    fixed=validate_plan(p,loaded())
    assert fixed['slots'][1]['blocked_reason'] and len(fixed['slots'])==3
    assert not fixed['slots'][0]['blocked_reason']


@pytest.mark.parametrize('fault',['missing','duplicate','order','template','recipe','positions'])
def test_set_plan_does_not_silently_drop_slots_or_change_evidence(fault):
    p=plan()
    if fault=='missing':p['slots'].pop()
    elif fault=='duplicate':p['slots'][1]['source_occurrence_ids']=['seed#1']
    elif fault=='order':p['slots'][0]['source_occurrence_ids'],p['slots'][1]['source_occurrence_ids']=p['slots'][1]['source_occurrence_ids'],p['slots'][0]['source_occurrence_ids']
    elif fault=='template':p['slots'][0]['template_asset_id']='foreign'
    elif fault=='recipe':p['slots'][0]['recipe_id']='foreign'
    else:p['slots'][0]['position']=9
    with pytest.raises(AgentError):validate_plan(p,loaded())


def test_chunk_contract_covers_only_its_frozen_contiguous_source_slice():
    p=plan();p['slots']=p['slots'][:2]
    assert len(validate_plan(p,loaded(),['seed#1','seed#2'])['slots'])==2
    with pytest.raises(AgentError):validate_plan(p,loaded(),['seed#1','seed#3'])


def test_only_exact_platform_notice_can_be_excluded_and_it_remains_accounted_for():
    from visual_style_agent.tmall_browser import PLATFORM_NOTICE_IMAGE
    source=loaded();sequence=source['collections']['products'][0]['design']['sequence']
    sequence.append({'occurrence_id':'seed#4','source_role':'notice','source_url':'https://img.alicdn.com/'+PLATFORM_NOTICE_IMAGE+'.png'})
    p=plan();p['excluded_platform_occurrences']=['seed#4']
    assert validate_plan(p,source)['excluded_platform_occurrences']==['seed#4']
    with pytest.raises(AgentError):validate_plan(plan(),source)
    with pytest.raises(AgentError):validate_plan(p|{'excluded_platform_occurrences':['seed#3','seed#4']},source)
    sequence[-1]['source_role']='detail'
    with pytest.raises(AgentError):validate_plan(p,source)


def test_real_slots_require_layouts_adapted_to_the_target_and_exact_template():
    data=loaded();frame=data['presentation']['templates'][0]
    frame.update(garments=[{'x':0.2,'y':0.1,'width':0.5,'height':0.8}],models=[],labels=[],classification={'image_role':'worn'})
    value=plan();value['is_mock']=False
    for slot in value['slots']:
        slot['presentation']={'source_asset_id':'t','garments':[{'x':0.25,'y':0.4,'width':0.3,'height':0.5}],
            'models':[],'labels':[],'adaptations':['Adapt upper-body framing to the natural lower-body target garment.']}
    fixed=validate_plan(value,data)
    assert fixed['slots'][0]['presentation']['garments']!=frame['garments']
    missing=deepcopy(value);missing['slots'][0]['presentation']=None
    with pytest.raises(AgentError,match='adapted output presentation'):validate_plan(missing,data)
    wrong=deepcopy(value);wrong['slots'][0]['presentation']['source_asset_id']='foreign'
    with pytest.raises(AgentError):validate_plan(wrong,data)


def test_distinct_target_uses_only_general_rules_and_visible_garment_templates():
    data=loaded();data['is_mock']=False
    data['presentation']['templates'][0].update(garments=[{'x':0.1,'y':0.1,'width':0.5,'height':0.8}],classification={'image_role':'worn'})
    data['style']['rules'].append({'id':'specific','scope':'product_specific'})
    data['recipes'][0]['rule_ids'].append('specific')
    data['recipes'].append({'id':'specific-only','source_asset_id':'t','rule_ids':['specific']})
    original=deepcopy(data);selected=transferable_recipes(data)
    assert len(selected)==1 and selected[0]['rule_ids']==['r1']
    assert selected[0]['excluded_product_specific_rule_ids']==['specific'] and data==original
    data['presentation']['templates'][0]['classification']['image_role']='information'
    assert transferable_recipes(data)==[]
    assert transferable_recipes(data|{'is_mock':True})==data['recipes']


def test_skill_main_figures_bind_distinct_recipe_purposes_and_render_learned_rules():
    from visual_style_agent.image_sets import generation_plan,main_image_candidates,validate_main_plan
    box={'x':.2,'y':.1,'width':.5,'height':.8}
    def frame(asset,role,labels=()):
        return {'asset_id':asset,'product_id':'seed','classification':{'image_role':role},
                'garments':[box],'models':[],'labels':list(labels)}
    frames=[frame('cover','hero'),frame('occupancy','hero',[{'kind':'selling_point'}]),
            frame('feature','detail'),frame('information','infographic')]
    data={'is_mock':False,'presentation':{'templates':frames},
          'style':{'rules':[{'id':'rule','scope':'general','instruction':'保持软侧光与冷灰色背景'}]},
          'recipes':[{'id':f['asset_id'],'source_asset_id':f['asset_id'],'rule_ids':['rule'],
                      'fixed_relationships':{'label_alignment':'left_vertical_stack'} if f['labels'] else {}} for f in frames]}
    sequence=main_image_candidates(data)
    assert [r['role'] for r in sequence]==['hero','occupancy','feature']
    slots=[{'id':f'slot-{i}','position':i,'title':source['title'],'source_occurrence_ids':[source['occurrence_id']],
            'template_asset_id':source['template_asset_id'],'recipe_id':source['recipe_id'],'required_target_views':['front'],
            'brief':f"按 {source['title']} 展示可见的灰色 Polo 衫",'adaptation':'只迁移版式并保留原图领口结构',
            'presentation':{'source_asset_id':source['template_asset_id'],'garments':[box],'models':[],
                            'labels':[],'adaptations':['沿用构图，源商品文案位置保留为空']}}
           for i,source in enumerate(sequence,1)]
    proposal={'is_mock':False,'source_product_id':'seed','slots':slots}
    planned=validate_main_plan(proposal,data,sequence)
    bad=deepcopy(proposal)
    bad['slots'][1]['template_asset_id']='cover'
    with pytest.raises(AgentError,match='changed its approved template'):
        validate_main_plan(bad,data,sequence)
    bounded=data|{'presentation':{'templates':[frames[1]]},'recipes':[data['recipes'][1]]}
    prompt=generation_plan(bounded,planned['slots'][1],{'facts':['格纹翻领']},1024,1024)['prompt']
    assert all(text in prompt for text in ('品牌占位图','left_vertical_stack','保持软侧光与冷灰色背景','格纹翻领'))


def test_front_replacements_preserve_original_order_bindings_and_replay_without_calls(tmp_path):
    from visual_style_agent.image_sets import request_front_adaptation,adapt_blocked_plan
    from visual_style_agent.storage import digest
    target=tmp_path/'target.png';Image.new('RGB',(40,60),'gray').save(target)
    a=Agent(tmp_path/'data',PROJECT);c=AgentConfig(image_set_version=1);j=a.create(c,target=str(target))
    original=validate_plan(plan(),loaded());original['slots'][1]['blocked_reason']='No observed back view'
    data=loaded()|{'is_mock':True,'sha256':'a'*64};frozen=deepcopy(original)
    a.store.put(j,'image_set_plans','base',{'plan':original})
    calls=[]
    def model(key,task,payload):
        calls.append(payload)
        assert payload['occurrence_ids']==['seed#2'] and payload['adaptation_request']['replacement_scope']=='front_visible_only'
        replacement=deepcopy(original['slots'][1]);replacement.update(position=1,blocked_reason='',title='Visible front seam',adaptation='User authorized a front seam replacement')
        return original|{'slots':[replacement]}
    try:
        request=request_front_adaptation(a.store,j,'Use front-visible modules in the same order')
        asset={'path':a.store.job(j)['request']['target'],'sha256':a.store.job(j)['request']['target_hash']}
        result=adapt_blocked_plan(a.store,j,data,original,model,{'facts':['Visible seams']},asset,c)
        assert original==frozen and result['slots'][0]==original['slots'][0] and result['slots'][2]==original['slots'][2]
        assert result['slots'][1]['id']=='s2' and result['slots'][1]['source_occurrence_ids']==['seed#2']
        assert not result['slots'][1]['blocked_reason'] and len(calls)==1
        assert adapt_blocked_plan(a.store,j,data,result,model,{},asset,c)==result and len(calls)==1
        receipt=a.store.records(j,'image_set_plan_adaptations')[0]
        assert receipt['request_sha256']==digest(request) and receipt['changes'][0]['before']==original['slots'][1]
        with pytest.raises(AgentError,match='different target'):adapt_blocked_plan(a.store,j,data,result,model,{},asset|{'sha256':'b'*64},c)
        with pytest.raises(AgentError,match='request changed'):request_front_adaptation(a.store,j,'Different instruction')
    finally:a.close()


@pytest.mark.parametrize('case',['eligible','no_evidence','paid'])
def test_front_pocket_pose_normalization_versions_the_plan_and_preserves_paid_slots(tmp_path,case):
    from visual_style_agent.image_sets import request_front_adaptation,normalize_front_pocket_plan,registered_plan
    from visual_style_agent.storage import digest
    target=tmp_path/'target.png';Image.new('RGB',(40,60),'gray').save(target)
    a=Agent(tmp_path/'data',PROJECT);j=a.create(AgentConfig(image_set_version=1),target=str(target));data=loaded()|{'is_mock':True,'sha256':'a'*64}
    frame=data['presentation']['templates'][0];frame.update(garments=[{'x':.2,'y':.1,'width':.5,'height':.8}],models=[],labels=[])
    base=plan();slot=base['slots'][1];slot.update(brief='展示可见侧口袋的局部',presentation={'source_asset_id':'t','garments':frame['garments'],
        'models':[{'box':{'x':.1,'y':.1,'width':.8,'height':.8},'facing':'side','pose':'侧向入镜，单手插入侧口袋'}],'labels':[],'adaptations':['fixture local detail']})
    base['slots'][2]['blocked_reason']='Unproven source module';base=validate_plan(base,data)
    a.store.put(j,'image_set_plans','base',{'plan':base});request=request_front_adaptation(a.store,j,'Use only front-visible replacement modules')
    parent=deepcopy(base);parent['slots'][2].update(blocked_reason='',title='Front replacement');parent=validate_plan(parent,data)
    receipt={'request':request,'request_sha256':digest(request),'source_plan_sha256':digest(base),'output_plan_sha256':digest(parent),'plan':parent,
        'changes':[{'slot_id':s['id'],'before':s,'after':next(r for r in parent['slots'] if r['id']==s['id'])} for s in base['slots'] if s['blocked_reason']]}
    a.store.put(j,'image_set_plan_adaptations',digest(request),receipt);frozen=deepcopy(parent)
    analysis={'facts':[] if case=='no_evidence' else ['The model has hands in the side pockets.']}
    if case=='paid':a.store.put(j,'image_operations','paid',{'stage':'generation-1-attempt-0-slot-s2-image'})
    try:
        before=a.store.counters(j).copy()
        if case=='paid':
            with pytest.raises(AgentError,match='paid image slot'):normalize_front_pocket_plan(a.store,j,data,parent,analysis)
        else:
            result=normalize_front_pocket_plan(a.store,j,data,parent,analysis)
            if case=='no_evidence':assert result==parent
            else:
                assert not result['slots'][1]['blocked_reason'] and result['slots'][1]['presentation']['models'][0]['facing']=='front'
                assert result['slots'][0]==parent['slots'][0] and result['slots'][2]==parent['slots'][2]
                assert registered_plan(a.store,j,digest(result))==result
                assert normalize_front_pocket_plan(a.store,j,data,parent,analysis)==result
                assert len(a.store.records(j,'image_set_plan_adaptations'))==2
        assert parent==frozen and a.store.counters(j)==before
    finally:a.close()


def test_set_style_contract_failure_stays_failed_and_reuses_settled_receipts(tmp_path):
    from visual_style_agent.image_sets import check_slot_style,slot_passed
    from visual_style_agent.model_budget import ModelLedger
    from visual_style_agent.domain import NeedsInput
    from test_v4_learning import policy,usage
    a=Agent(tmp_path/'data',PROJECT);c=AgentConfig(model_budget=policy());j=a.create(c);stage='slot-style';payload={'actual':'frozen pixels'}
    ledger=ModelLedger(a.store)
    for i in (1,2):
        ident=f'qa-{i}';ledger.reserve(j,ident,stage,'mock-style-v1',1000,100,c.model_budget,c.limits);ledger.settle(j,ident,usage())
        a.store.put(j,'model_call_details',ident,{'validation_result':'failed'})
        a.store.put(j,'model_request_inputs',ident,{'payload':payload})
        a.store.put(j,'provider_responses',ident,{'text':'{"findings":[],"is_mock":true}','stop_reason':'stop'})
    a.store.put(j,'model_validation_feedback',stage,{'status':'pending'})
    def forbidden(*args):raise AssertionError('An exhausted style check must not submit again')
    try:
        before=ledger.snapshot(j);value,error=check_slot_style(a.store,j,stage,payload,forbidden)
        assert value is None and error['reason']=='model_contract_invalid' and error['call_ids']==['qa-1','qa-2']
        assert not slot_passed({'evaluation':{'passed':True},'style_evaluation':value})
        assert check_slot_style(a.store,j,stage,payload,forbidden)==(value,error) and ledger.snapshot(j)==before
        with pytest.raises(AgentError,match='input changed'):check_slot_style(a.store,j,stage,{'actual':'different'},forbidden)
    finally:a.close()


def test_new_style_cards_check_absence_of_labels_and_paid_cards_keep_exact_inputs(tmp_path):
    from visual_style_agent.image_sets import freeze_slot_style_payload
    from visual_style_agent.model_budget import ModelLedger
    from test_v4_learning import policy,usage
    a=Agent(tmp_path/'data',PROJECT);c=AgentConfig(model_budget=policy());j=a.create(c);new={'reference_asset':{'sha256':'a'*64},'outputs':[],
        'style_card':{'weights':{'composition':80,'labels':20},'label_policy':'No source labels'},'presentation':{}}
    try:
        assert freeze_slot_style_payload(a.store,j,'fresh',new)==new
        assert a.store.get(j,'image_set_style_payloads','fresh')['version']==2
        old=deepcopy(new);old['style_card'].pop('label_policy');old['style_card']['weights'].pop('labels')
        ledger=ModelLedger(a.store);ledger.reserve(j,'paid','old','mock-style-v1',1000,100,c.model_budget,c.limits);ledger.settle(j,'paid',usage())
        a.store.put(j,'model_request_inputs','paid',{'payload':old})
        assert freeze_slot_style_payload(a.store,j,'old',new)==old
        assert a.store.get(j,'image_set_style_payloads','old')['version']==1
        with pytest.raises(AgentError,match='evidence changed'):freeze_slot_style_payload(a.store,j,'old',new|{'reference_asset':{'sha256':'b'*64}})
    finally:a.close()


def test_missing_style_repair_is_retained_as_failed_without_another_model_correction(tmp_path):
    from visual_style_agent.image_sets import check_slot_style,slot_passed
    from visual_style_agent.model_budget import ModelLedger
    from test_v4_learning import policy,usage
    a=Agent(tmp_path/'data',PROJECT);c=AgentConfig(model_budget=policy());j=a.create(c);stage='style';payload={'style_card':{'weights':{'model':100}}}
    ledger=ModelLedger(a.store);ledger.reserve(j,'paid',stage,'mock-style-v1',1000,100,c.model_budget,c.limits);ledger.settle(j,'paid',usage())
    response={'is_mock':True,'findings':[{'dimension':'model','status':'mismatch','reference_observation':'Observed standing model','output_observation':'Observed seated model'}]}
    a.store.put(j,'model_request_inputs','paid',{'payload':payload});a.store.put(j,'provider_responses','paid',{'text':__import__('json').dumps(response)})
    a.store.put(j,'model_validation_feedback',stage,{'status':'pending','feedback':{'error':'Style mismatch requires a repair','previous_result':response}})
    def forbidden(*args):raise AssertionError('Do not buy a repair recommendation for an already failed comparison')
    try:
        before=ledger.snapshot(j);result,error=check_slot_style(a.store,j,stage,payload,forbidden)
        assert result is None and error['correction_declined'] and error['raw_response']['text']
        assert not slot_passed({'evaluation':{'passed':True},'style_evaluation':result}) and ledger.snapshot(j)==before
    finally:a.close()


def test_single_image_success_cannot_replace_whole_set_coverage_or_order():
    payload={'rows':[{'slot_id':'s1'},{'slot_id':'s2'}],'issues':[]}
    checks=[{'slot_id':ident,'aspect':aspect,'status':'match','evidence_asset_ids':[ident],'observation':'fixture actual tile'}
        for ident in ('s1','s2') for aspect in ('coverage','order','style_consistency','product_consistency')]
    result={'is_mock':True,'passed':True,'checks':checks}
    assert validate_group(result,payload)['passed']
    with pytest.raises(AgentError):validate_group(result,payload|{'issues':[{'slot_id':'s3','reason':'missing target back'}]})
    with pytest.raises(AgentError):validate_group(result|{'checks':checks[:-1]},payload)
    bad=deepcopy(result);bad['checks'][0]['evidence_asset_ids']=['TARGET']
    with pytest.raises(AgentError):validate_group(bad,payload)


def test_slot_requires_successful_tool_receipt_and_rechecks_actual_pixels(tmp_path):
    target=tmp_path/'target.png';Image.new('RGB',(32,48),'gray').save(target)
    a=Agent(tmp_path/'data',PROJECT);j=a.create(AgentConfig(),target=str(target));request=a.store.job(j)['request']
    path=tmp_path/'out.png';Image.new('RGB',(32,48),'green').save(path);asset={'path':str(path),'sha256':file_hash(path),'is_mock':True}
    p=plan();slot=p['slots'][0]
    run={'id':'generation-1-attempt-0-slot-s1','skill_hash':'a'*64,'outputs':[asset],
        'evaluation':{'passed':True},'style_evaluation':{'findings':[{'status':'match'}]}}
    try:
        with pytest.raises(AgentError,match='tool receipt'):record_slot(a.store,j,slot,run)
        a.store.put(j,'generation_runs',run['id'],run)
        a.store.put(j,'image_operations',run['id']+'-image',{'status':'succeeded','result':{'outputs':[asset]},
            'payload':{'loaded_hash':'a'*64,'target_asset':{'sha256':request['target_hash']}}})
        record_slot(a.store,j,slot,run);record_slot(a.store,j,slot,run)
        summary=overview(a.store,j,p,{'path':request['target'],'sha256':request['target_hash']})
        assert len(summary['rows'])==1 and len(summary['issues'])==2
        assert file_hash(Path(summary['sheet']['path']))==summary['sheet']['sha256']
        path.write_bytes(b'changed')
        with pytest.raises(AgentError,match='pixels changed'):overview(a.store,j,p,{'path':request['target'],'sha256':request['target_hash']})
    finally:a.close()


@pytest.mark.parametrize('asynchronous,adapt_front,production_v2',[(False,False,False),(True,False,False),(False,True,False),(False,False,True)])
def test_python_agent_runs_every_slot_and_group_quality_without_accepting_mock_results(tmp_path,monkeypatch,asynchronous,adapt_front,production_v2):
    from visual_style_agent.adapters import MockPlatform,MockImageBackend
    from visual_style_agent.domain import Limits,NeedsInput
    from test_collection_refinement import full_album
    from test_v4_learning import policy
    from test_production_learning import optimization
    if adapt_front:
        from visual_style_agent.pi_runtime import PiRuntime
        original_run=PiRuntime.run
        def run(self,key,task,payload):
            value=original_run(self,key,task,payload)
            if task=='plan_set' and not payload.get('adaptation_request'):
                value=deepcopy(value)
                for slot in value['slots']:
                    if 'seed#5' in slot['source_occurrence_ids']:slot['blocked_reason']='Fixture missing back; await front replacement instruction'
            return value
        monkeypatch.setattr(PiRuntime,'run',run)
    original=MockPlatform.collect
    def collect(self,ident):
        product=original(self,ident)
        source=Path(product['asset']).with_suffix('.source.json')
        if not source.exists():
            full_album(product)
            if asynchronous and ident!='seed':
                import json
                from visual_style_agent.storage import write_json
                value=json.loads(source.read_text());value['gallery'][0]['role']='gallery';write_json(source,value)
        return product
    monkeypatch.setattr(MockPlatform,'collect',collect)
    submissions=[];queries=[]
    if asynchronous:
        original_image=MockImageBackend.generate
        def submit(self,payload,directory,context):
            submissions.append(context.operation_id);context.record_external_id(context.operation_id)
            context.record_state({'state':'pending','pollable':True,'wait_reason':'image_pending'})
            raise NeedsInput('image_pending','Fixture async image accepted')
        def query(self,operation,directory):
            queries.append(operation['external_id'])
            return {'status':'succeeded','result':original_image(self,operation['payload'],directory),'external_state':{'state':'completed','pollable':False}}
        monkeypatch.setattr(MockImageBackend,'generate',submit);monkeypatch.setattr(MockImageBackend,'query',query,raising=False)
    target=tmp_path/'own.png';Image.new('RGB',(160,240),'gray').save(target)
    budgets=optimization()['budgets'];budgets['render']={'tokens':900000,'requests':150,'amount':'10'}
    c=AgentConfig(learning_images=True,reference_count=1,max_learning_products=2,image_set_version=1,
        platform_options={'discovery_scope':'same_store'} if asynchronous else {},
        limits=Limits(image_calls=20,model_requests=180,stage_requests=3),total_token_limit=2000000,
        model_budget=policy(per_image_input_tokens=1024),learning_optimization=optimization(budgets=budgets,require_evaluation=False))
    data=c.model_dump()
    if production_v2:data.update(production_workflow_version=2,max_redo_rounds=1)
    for task,cap in [('plan_set',6144),('analyze_target',4096),('plan',4096),('generate',2048),('evaluate',6144),('evaluate_style',4096),('evaluate_set',6144)]:
        data['learning_optimization']['stages'][task]={'max_tokens':cap,'reasoning_effort':'low','max_retries':1,'max_retry_cost':'1','structured_output':'off'}
    c=AgentConfig.model_validate(data);a=Agent(tmp_path/'data',PROJECT);j=a.create(c,target=str(target))
    try:
        result=a.run(j)
        if production_v2:
            import json,zipfile
            assert result['reason']=='learning_review' and not a.store.records(j,'image_operations')
            source=result['waiting']['artifact']
            with pytest.raises(AgentError,match='人工审核'):
                a.create(c,target=str(target),skill_archive=source['archive'],skill_hash=source['sha256'])
            # Image-set decisions downstream of a separately supplied, fixed historical Skill.
            a.close()
            a=Agent(tmp_path/'legacy-image-run',PROJECT)
            j=a.create(c,target=str(target),skill_archive=source['archive'],skill_hash=source['sha256'])
            result=a.run(j)
            assert result['reason']=='image_set_review' and not result['image_set']['complete']
            first=result['waiting'];records={r['slot']['id']:r for r in a.store.records(j,'image_set_outputs')}
            selected=next(iter(records));before=a.store.counters(j)['image_calls']
            with pytest.raises(AgentError,match='stale'):a.decide_image_set(j,first['review_id'],{'action':'approve','hash':'wrong'})
            redo={'action':'changes','hash':first['hash'],'slots':{selected:'保真'},'feedback':'调整口袋结构'}
            result=a.decide_image_set(j,first['review_id'],redo)
            assert result['reason']=='image_set_review' and result['waiting']['review_id']!=first['review_id']
            assert a.store.counters(j)['image_calls']>before
            assert all(a.store.get(j,'image_set_outputs',ident)==row for ident,row in records.items() if ident!=selected)
            with pytest.raises(AgentError,match='Conflicting'):a.decide_image_set(j,first['review_id'],{'action':'approve','hash':first['hash']})
            latest=result['waiting'];result=a.decide_image_set(j,latest['review_id'],{'action':'approve','hash':latest['hash']})
            assert result['status']=='completed' and not result['image_set']['complete']
            delivery=result['image_set_deliveries'][0];assert delivery['human_accepted']
            with zipfile.ZipFile(delivery['path']) as archive:
                manifest=json.loads(archive.read('manifest.json'))
                assert len(manifest['outputs'])==11 and 'qa-verdict.json' in archive.namelist()
                assert all(archive.read(row['file'])==archive.read(row['clean_file']) for row in manifest['outputs'])
            return
        for _ in range(11):
            if result['reason']!='image_pending':break
            pending=[r for r in a.store.records(j,'image_operations') if r['status']=='running']
            assert len(pending)==1
            result=a.reconcile_image(j,pending[0]['stage'])
        if adapt_front:
            assert result['reason']=='image_set_incomplete' and a.store.counters(j)['image_calls']==10
            prior={r['slot']['id']:r for r in a.store.records(j,'image_set_outputs')}
            a.adapt_image_set(j,'Replace blocked modules with front-visible details, retaining order')
            result=a.run(j)
            assert a.store.counters(j)['image_calls']==11
            assert all(a.store.get(j,'image_set_outputs',ident)==row for ident,row in prior.items())
            assert len(result['image_set']['adaptations'])==1
        assert result['reason']=='image_set_incomplete'
        report=result['image_set'];assert report and not report['complete'] and not report['human_accepted']
        assert len(report['ordered_outputs'])==len(report['plan']['slots'])==11
        assert [r['position'] for r in report['ordered_outputs']]==list(range(1,12))
        assert a.store.counters(j)['image_calls']==11
        assert a.store.counters(j)['tool_calls']>=11
        assert not a.store.db.execute("SELECT 1 FROM stages WHERE job=? AND task='generate'",(j,)).fetchone()
        assert not a.store.db.execute("SELECT 1 FROM stages WHERE job=? AND task='plan'",(j,)).fetchone()
        assert all(r['style'] and r['fidelity'] for r in a.store.records(j,'image_set_outputs'))
        before=a.store.counters(j).copy();a.run(j)
        assert a.store.counters(j)==before
        if not asynchronous and not adapt_front:
            import json,zipfile
            delivery=a.export_image_set(j)
            assert delivery['output_count']==11 and not delivery['all_auto_checks_passed'] and not delivery['human_accepted']
            with zipfile.ZipFile(delivery['path']) as archive:
                assert len([n for n in archive.namelist() if n.startswith('images/')])==11
                assert len([n for n in archive.namelist() if n.startswith('qa/')])==11
                assert not json.loads(archive.read('report.json'))['complete']
                assert {'visual-style/SKILL.md','visual-style/references/style.json','manifest.json','usage.json'}<=set(archive.namelist())
            assert a.store.counters(j)==before
        assert not a.store.records(j,'accepted_learning')
        if asynchronous:assert len(submissions)==len(set(submissions))==len(queries)==11
        if asynchronous:assert any(r['version']==3 for r in a.store.records(j,'visual_inputs'))
        from visual_style_agent.model_audit import reconcile
        assert reconcile(a.store,j)['ok']
    finally:a.close()


def test_slot_compilation_binds_measured_geometry_and_target_facts_without_source_claims():
    from visual_style_agent.image_sets import generation_plan
    data=loaded();data['is_mock']=True;data['recipes'][0]['rule_ids']=['r1']
    frame=data['presentation']['templates'][0]
    frame.update(garments=[{'x':0.2,'y':0.1,'width':0.5,'height':0.8}],models=[],labels=[{'text':'SOURCE BRAND'}])
    analysis={'facts':['灰绿色阔腿裤'],'preserve':['宽腿轮廓'],'uncertain':['材质未证实'],'is_mock':True}
    result=generation_plan(data,plan()['slots'][0],analysis,1024,1024)
    assert result['presentation']['garments']==frame['garments'] and not result['presentation']['labels']
    assert result['presentation']['source_asset_id']=='t' and result['rule_ids']==['r1']
    assert '灰绿色阔腿裤' in result['prompt'] and '材质未证实' in result['prompt'] and 'SOURCE BRAND' not in result['prompt']


@pytest.mark.parametrize('render_cap',[{'tokens':1000,'requests':2,'amount':'0.5'},{'tokens':1000,'requests':0,'amount':'2'}])
def test_direct_image_tool_obeys_render_stage_before_any_external_work(tmp_path,monkeypatch,render_cap):
    from visual_style_agent.adapters import Tools,MockImageBackend
    from visual_style_agent.domain import NeedsInput
    from test_v4_learning import policy
    from test_production_learning import optimization
    def forbidden(*args,**kwargs):raise AssertionError('A denied image reservation must not reach the provider')
    monkeypatch.setattr(MockImageBackend,'generate',forbidden)
    target=tmp_path/'own.png';Image.new('RGB',(20,30),'gray').save(target)
    budgets=optimization()['budgets'];budgets['render']=render_cap
    config=AgentConfig(model_budget=policy(),image_budget={'model_id':'fixture-image','amount_per_operation':'1'},
        learning_optimization=optimization(budgets=budgets,require_evaluation=False))
    a=Agent(tmp_path/'data',PROJECT);j=a.create(config,target=str(target));request=a.store.job(j)['request']
    a.store.put(j,'load_receipts','fixture',{'sha256':'a'*64})
    payload={'loaded_hash':'a'*64,'target_asset':{'path':request['target'],'sha256':request['target_hash']},'reference_images':[],
        'plan':{'prompt':'fixture','width':1024,'height':1024,'count':1}}
    try:
        with pytest.raises(NeedsInput,match='independent budget'):Tools(a.store,j,config).generate('slot-image',payload)
        assert not a.store.records(j,'image_operations') and not a.store.counters(j)
        assert not a.store.db.execute('SELECT 1 FROM model_calls WHERE job=?',(j,)).fetchone()
    finally:a.close()


def batched_loaded():
    data=loaded()|{'is_mock':True,'sha256':'b'*64,'learning_evidence':{'visual_inputs':{}}}
    roles=['main','gallery','gallery','gallery','gallery','gallery']+['detail']*3
    product=data['collections']['products'][0]
    product['design']={'frames':[],'sequence':[{'occurrence_id':f'seed#{i}','asset_id':'t','source_role':role} for i,role in enumerate(roles,1)]}
    return data


def batch_model(calls,fault=None):
    def model(key,task,payload):
        calls.append((key,payload))
        slots=[{'id':f'x{i}','position':i,'title':'fixture','source_occurrence_ids':[occurrence],'template_asset_id':'t','recipe_id':'r',
                'brief':'fixture front garment only','required_target_views':['front'],'blocked_reason':'','adaptation':'single target color'}
               for i,occurrence in enumerate(payload['occurrence_ids'],1)]
        if fault=='missing' and len(slots)>1:slots.pop()
        if fault=='duplicate' and len(slots)>1:slots[1]['source_occurrence_ids']=slots[0]['source_occurrence_ids']
        if fault=='order' and len(slots)>1:slots[0]['source_occurrence_ids'],slots[1]['source_occurrence_ids']=slots[1]['source_occurrence_ids'],slots[0]['source_occurrence_ids']
        return {'is_mock':True,'source_product_id':'seed','slots':slots}
    return model


def test_gallery_batch_plans_only_main_images_in_ceil_chunks(tmp_path):
    from visual_style_agent.image_sets import create_plan,plan_batches,current_plan,registered_plan
    from visual_style_agent.storage import digest
    target=tmp_path/'target.png';Image.new('RGB',(40,60),'gray').save(target)
    a=Agent(tmp_path/'data',PROJECT);j=a.create(AgentConfig(image_set_version=1),target=str(target))
    try:
        data=batched_loaded();calls=[]
        assert [len(v) for v in plan_batches(data).values()]==[6,3]
        plan=create_plan(a.store,j,data,batch_model(calls),{},'brief',batch='gallery')
        assert len(calls)==2 and all(p['batch']=='gallery' for _,p in calls)
        assert [i for _,p in calls for i in p['occurrence_ids']]==[f'seed#{i}' for i in range(1,7)]
        assert [s['id'] for s in plan['slots']]==[f'slot-00{i}' for i in range(1,7)]
        assert current_plan(a.store,j)==plan and registered_plan(a.store,j,digest(plan))==plan
        assert create_plan(a.store,j,data,batch_model(calls),{},'brief',batch='gallery')==plan and len(calls)==2
    finally:a.close()


@pytest.mark.parametrize('fault',['missing','duplicate','order'])
def test_each_batch_must_cover_its_slice_exactly_and_in_order(tmp_path,fault):
    from visual_style_agent.image_sets import create_plan
    target=tmp_path/'target.png';Image.new('RGB',(40,60),'gray').save(target)
    a=Agent(tmp_path/'data',PROJECT);j=a.create(AgentConfig(image_set_version=1),target=str(target))
    try:
        with pytest.raises(AgentError):create_plan(a.store,j,batched_loaded(),batch_model([],fault),{},'brief',batch='gallery')
        assert a.store.records(j,'image_set_plans')==[]
    finally:a.close()


def test_detail_batch_continues_numbering_and_whole_set_coverage_is_checked(tmp_path):
    from visual_style_agent.image_sets import create_plan,plan_records,validate_plan as check
    target=tmp_path/'target.png';Image.new('RGB',(40,60),'gray').save(target)
    a=Agent(tmp_path/'data',PROJECT);j=a.create(AgentConfig(image_set_version=1),target=str(target))
    try:
        data=batched_loaded();calls=[]
        with pytest.raises(AgentError,match='earlier image batch'):create_plan(a.store,j,data,batch_model(calls),{},'brief',batch='detail')
        create_plan(a.store,j,data,batch_model(calls),{},'brief',batch='gallery')
        whole=create_plan(a.store,j,data,batch_model(calls),{},'brief',batch='detail')
        assert [s['id'] for s in whole['slots']][6:]==['slot-007','slot-008','slot-009']
        assert [s['position'] for s in whole['slots']]==list(range(1,10))
        assert [i for s in whole['slots'] for i in s['source_occurrence_ids']]==[f'seed#{i}' for i in range(1,10)]
        assert check(whole,data)==whole and plan_records(a.store,j)[-1]==whole
        incomplete=deepcopy(whole);incomplete['slots'].pop()
        with pytest.raises(AgentError):check(incomplete,data)
        row=a.store.get(j,'image_set_plans','image-set-plan-'+'b'*16+'-detail')
        row['plan']['slots'][0]['position']=9;a.store.put(j,'image_set_plans','image-set-plan-'+'b'*16+'-detail',row)
        with pytest.raises(AgentError,match='continue'):plan_records(a.store,j)
    finally:a.close()
