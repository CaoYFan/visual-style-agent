"""Store Skill v2 contracts, including the typography conflict from the six-album pilot."""
import json
from copy import deepcopy
import subprocess
import sys

import pytest
from pydantic import ValidationError

from visual_style_agent.domain import NeedsInput, Rule
from visual_style_agent.storage import Store
from visual_style_agent.store_skill_quality import (
    lint_store_skill, parameter_choices, prepare_style, rule_groups, rule_issues,
)
from visual_style_agent.store_skill_render import render_store_skill


def rule(ident, text, **fields):
    return dict(id=ident,instruction=text,dimension='layout',layer='brand_visual',
                scope='general',type='visual_style',evidence=['A01','A02'],exceptions=[]) | fields


def test_historical_pilot_excerpts_and_new_rule_intervals():
    old = [rule('layout_typography_hierarchy','主文案加粗、字高比0.03-0.08'),
           rule('product_recipe_label_hierarchy','primary卖点为粗体（字号比0.04–0.08）',dimension='product'),
           rule('photo','seed款在雪地用反光板，货号921839，藏青/橙红',dimension='lighting')]
    sources = {'seed':{'properties':{'货号':'921839','颜色':['藏青','橙红']}}}
    assert {i['code'] for i in rule_issues(old,sources)} == {'duplicate','parameter_conflict','camera_operation','source_fact'}
    assert parameter_choices(old[:2]) == ({'primary_font_ratio':[.04,.08]},[])
    assert parameter_choices([old[0]|{'evidence':['A01','A02','A03']},old[1]])[0]['primary_font_ratio']==[.03,.08]
    assert 'topic' not in Rule.model_validate(old[0]).model_dump()
    for invalid in ([.2,.1],[1],[0,float('nan')]):
        with pytest.raises(ValidationError):
            Rule.model_validate(old[0] | {'params':{'size':invalid}})
    valid = old[0] | {'topic':'typography','params':{'primary_font_ratio':[.03,.08]}}
    assert Rule.model_validate(valid).model_dump()['params']==valid['params']
    assert not rule_issues([valid],sources,require_topics=True)


def test_context_preserves_distinct_slots_conditions_and_product_specific_support():
    base = rule('r','字号随图位调整',topic='typography',slot_role='hero',condition='棚拍')
    cases = [base,base|{'id':'r2','slot_role':'information'},base|{'id':'r3','condition':'雪景'},
             base|{'id':'r4','scope':'product_specific'},base|{'id':'r5','scope':'product_specific','evidence':['A03']}]
    assert not rule_groups(cases)
    assert len(rule_groups([*cases,base|{'id':'r6','dimension':'detail'}]))==1


def frame(ident, facing):
    return {'asset_id':ident,'product_id':'A01','classification':{'image_role':'worn'},
            'models':[{'facing':facing,'box':{'x':.1,'y':.1,'width':.3,'height':.7}}],
            'garments':[],'labels':[]}


def rendering():
    frames = [frame('selected-front','front'),frame('selected-back','back')]
    def collection(ident, facings):
        ids = [ident+str(i) for i in range(len(facings))]
        return {'product_id':ident,'design':{
            'frames':[{'asset_id':i,'presentation':frame(i,v)} for i,v in zip(ids,facings)],
            'sequence':[{'occurrence_id':i,'asset_id':i,'role':'worn'} for i in ids],
            'structure':{'sections':[{'occurrence_ids':ids}]}}}
    loaded = {'reference_index':[{'id':i,'category':c} for i,c in [('A01','外套'),('A02','羽绒服'),('A03','背心')]],
              'collections':{'products':[collection('A01',['front','back','back']),collection('A02',['front'])]},
              'presentation':{'templates':frames},'is_mock':False,
              'recipes':[{'id':'front','source_asset_id':'selected-front','rule_ids':['r']},
                         {'id':'back','source_asset_id':'selected-back','rule_ids':['r']}]}
    rules = [rule('r','使用浅灰背景',layer='shared',topic='scene_lighting',dimension='lighting',
                  certainty='确定',categories=['外套','羽绒服'],evidence=[1,2]),
             rule('r2','细节图说明置于下方',layer='category',topic='detail_closeup',dimension='detail',
                  certainty='确定',categories=['外套'],evidence=[1,2])]
    portable = [{k:r[k] for k in ('id','rule_ids')} for r in loaded['recipes']]
    fields={'name':'demo','metadata':{'source_shop':'示例','display_name':'示例店铺'}}
    files, albums = render_store_skill(loaded, {'A01':1,'A02':2,'A03':3}, rules, portable, [], [], [], fields)
    return files,rules,albums


def test_render_has_source_bound_slots_single_rule_owner_and_working_scripts(tmp_path):
    files,rules,albums=rendering()
    assert [i['code'] for i in lint_store_skill(files,rules,{})]==['rule_count']
    assert not {'references/qa-feedback.md','references/naming-examples.json','references/category-02.md'} & files.keys()
    assert 'references/evidence/albums.json' in files and len(albums)==2
    assert all('使用浅灰背景' not in data.decode() for name,data in files.items() if name.startswith('references/category-'))
    assert '使用浅灰背景' in files['references/design-language.md'].decode()
    assert '背心' in files['SKILL.md'].decode()
    blue=json.loads(files['references/slots.json'])['slots']
    assert [(s['count_range'],s['support'],s['certainty']) for s in blue]==[([1,1],[1,2],'确定'),([0,2],[1],'不确定')]
    assert all(s['wireframe'] in files and s['recipe_ids'] for s in blue)
    for name,data in files.items():
        dest=tmp_path/name
        dest.parent.mkdir(exist_ok=True,parents=True)
        dest.write_bytes(data)
    run=subprocess.run([sys.executable,str(tmp_path/'scripts/check_missing_angles.py'),'--confirmed','front'],
                       capture_output=True,text=True,check=True)
    assert [r['status'] for r in json.loads(run.stdout)]==['ready','skip']
    files['references/slots.md']=b''
    assert 'broken_link' in {i['code'] for i in lint_store_skill(files,rules,{})}


def test_wireframe_filename_accepts_all_supported_roles():
    import re
    from visual_style_agent.store_skill_slots import ROLE_LABELS,wireframe_path
    paths=[wireframe_path('detail-'+role+'-front') for role in ROLE_LABELS]
    assert len(set(paths))==len(paths)
    assert all(re.fullmatch(r'assets/wireframes/[a-z0-9-]+\.svg',path) for path in paths)


def test_pre_author_merge_receipt_and_autofix_budget(tmp_path):
    store=Store(tmp_path)
    products=[{'id':i,'sha256':i} for i in ('A01','A02')]
    base=rule('r1','主文案字号比0.03–0.08',topic='typography',params={'primary_font_ratio':[.03,.08]})
    style={'rules':[base,base|{'id':'r2','instruction':'主文案字号比0.04–0.08','params':{'primary_font_ratio':[.04,.08]}}],
           'support_products':['A01','A02'],'validation_status':'unvalidated','is_mock':False,
           'missing_dimensions':['detail','lighting','outfit','product'],'missing_layers':['category','task_recipe']}
    def patch(key,task,payload):
        fid=payload['feedback_items'][0]['feedback_id']
        assert task=='patch_style'
        if 'consolidation_groups' in payload:
            return {'is_mock':False,'operations':[
                {'op':'modify','feedback_id':fid,'rule_id':'r1','field':'instruction','value':'主文案字号比0.04–0.08'},
                {'op':'modify','feedback_id':fid,'rule_id':'r1','field':'params','value':{'primary_font_ratio':[.04,.08]}},
                {'op':'delete','feedback_id':fid,'rule_id':'r2','reason':'同图位同主题'}]}
        return {'is_mock':False,'operations':[{'op':'modify','feedback_id':fid,'rule_id':'r1','field':'instruction',
                                               'value':'主文案字号比0.03–0.08，采用柔和阴影'}]}
    try:
        clean,records=prepare_style(store,'job',style,products,patch,1,2)
        assert len(clean['rules'])==1 and len(store.records('job','consolidation_receipt'))==1
        assert records[0]['receipt']['output_sha256']
        assert prepare_style(store,'job',style,products,patch,1,2)==(clean,records)
        dirty=deepcopy(style);dirty['rules']=[base|{'instruction':base['instruction']+'，用反光板'}]
        repaired,records=prepare_style(store,'job',dirty,products,patch,2,2)
        assert not rule_issues(repaired['rules'],{}) and len(records)==1
        assert store.records('job','auto_revisions') and not store.records('job','learning_revisions')
        def reject(key,task,payload):
            return {'is_mock':False,'operations':[{'op':'reject','feedback_id':f['feedback_id'],'reason':'证据不足'} for f in payload['feedback_items']]}
        with pytest.raises(NeedsInput) as exc:
            prepare_style(store,'job',dirty,products,reject,3,2)
        assert exc.value.reason=='store_skill_quality'
        assert len([r for r in store.records('job','auto_revisions') if r['revision']==3])==2
        assert store.get('job','store_skill_lint','3')['errors']==1
    finally:
        store.close()


def test_frozen_six_album_pilot_blocks_old_content_without_changing_reviewed_export(tmp_path):
    from pathlib import Path
    from visual_style_agent.codex_skill import export_store_skill
    from visual_style_agent.storage import file_hash
    project=Path(__file__).resolve().parents[1]
    job='pilot-6b30307f5b11e0dcf789c265'
    sha='587bcfe727d3bd45fae0f0aa0a813d152d5876676ae49c495edd12e3b71c1317'
    jobs=project/'.agent-data'/'platform-pilot-runs'/job/'jobs'/job
    archive=jobs/'skills'/sha/'visual-style.zip'
    if not archive.is_file():
        pytest.skip('本机未安装冻结的六册试采归档；可移植样本见上方回归')
    artifact={'sha256':sha,'archive':str(archive)}
    store=Store(tmp_path)
    try:
        store.create(job,{}, {})
        with pytest.raises(NeedsInput):
            export_store_skill(store,job,artifact,renderer_version=1)
        historical=jobs/'store-skills'/sha/'jingdiantaidi-meigong.zip'
        prior={'archive':str(historical),'sha256':file_hash(historical),'name':'jingdiantaidi-meigong'}
        store.put(job,'store_skill_exports',sha,prior)
        assert export_store_skill(store,job,artifact,renderer_version=1)==prior
        with pytest.raises(NeedsInput) as exc:
            export_store_skill(store,job,artifact,renderer_version=2)
        assert exc.value.reason=='store_skill_quality'
        lint=store.get(job,'store_skill_lint',sha+'/r2')
        codes={row['code'] for row in lint['issues']}
        assert {'source_fact','camera_operation','duplicate','parameter_conflict'}<=codes
        assert store.get(job,'store_skill_exports',sha)==prior
        assert file_hash(Path(prior['archive']))==prior['sha256'] and file_hash(archive)==sha
        assert not store.get(job,'store_skill_exports',sha+'/r2')
    finally:
        store.close()

def test_verified_rejected_patch_uses_only_remaining_autofix_round(tmp_path):
    from visual_style_agent.store_skill_quality import RejectedAutofix
    store=Store(tmp_path)
    products=[{'id':i,'sha256':i} for i in ('A01','A02')]
    base=rule('r1','采用反光板',topic='typography')
    style={'rules':[base],'support_products':['A01','A02'],'validation_status':'unvalidated','is_mock':False,
           'missing_dimensions':['detail','lighting','outfit','product'],'missing_layers':['category','task_recipe']}
    error='Patch modifies a field more than once'
    def model(key,task,payload):
        assert payload['style']==style
        if 'autofix-1-' in key:
            raise RejectedAutofix({'key':key,'call_id':'second-call','error':error})
        assert 'autofix-2-' in key and payload['prior_patch_error']==error
        return {'is_mock':False,'operations':[{'op':'modify','feedback_id':payload['feedback_items'][0]['feedback_id'],
                'rule_id':'r1','field':'instruction','value':'整体呈现柔和阴影'}]}
    try:
        result,records=prepare_style(store,'job',style,products,model,4,2,sources={})
        assert result['rules'][0]['instruction']=='整体呈现柔和阴影'
        assert [r['stage'] for r in records]==['autofix-1','autofix-2'] and records[0]['applied'] is False
        exhausted=[]
        result,records=prepare_style(store,'job',style,products,model,5,1,sources={},on_exhausted=exhausted.extend)
        assert result==style and len(records)==1 and exhausted
    finally:store.close()


def test_paid_autofix_recovery_requires_replayable_settled_correction(tmp_path):
    from visual_style_agent.domain import AgentError
    from visual_style_agent.model_recovery import rejected_autofix,resume_visual_autofix
    from visual_style_agent.scheduler import Scheduler
    from visual_style_agent.storage import canonical,digest
    scheduler=Scheduler(tmp_path)
    store=scheduler.store
    job='job';key='visual-standard-store-autofix-1-4-abc'
    style={'is_mock':False,'support_products':['A01','A02'],'rules':[rule('r','柔和阴影',topic='typography')]}
    feedback=[{'feedback_id':'f','text':'合并条件'}]
    op={'op':'modify','rule_id':'r','field':'instruction','value':'均匀光线','feedback_id':'f'}
    response={'model':'model','stage':key,'stop_reason':'stop','text':canonical({'is_mock':False,'operations':[op,op]})}
    try:
        store.stage_started(job,key,'hash','patch_style')
        for ident in ('original','corrected'):
            store.db.execute('INSERT INTO model_calls VALUES(?,?,?,?,?,?,?)',(job,ident,key,'model','settled','{}','{}'))
        store.put(job,'model_request_inputs','corrected',{'input_hash':'hash','payload':{'style':style,'feedback_items':feedback}})
        store.put(job,'model_call_details','corrected',{'attempt':2,'sub_stage':key,'parent_call_id':'original',
            'validation_result':'failed','validation_error':'Patch modifies a field more than once'})
        store.put(job,'provider_responses','corrected',response)
        assert rejected_autofix(store,job,key)['call_id']=='corrected'
        store.put(job,'provider_responses','corrected',response | {'stop_reason':'length'})
        assert rejected_autofix(store,job,key) is None
        store.put(job,'provider_responses','corrected',response)
        with store.db:store.db.execute("UPDATE model_calls SET status='unknown' WHERE id='corrected'")
        assert rejected_autofix(store,job,key) is None
        # Exercise the public recovery transition on the same receipts. Model costs
        # and token counts are zero in this offline fixture.
        store.put(job,'model_audit','initialized',{'version':1})
        store.db.execute("UPDATE model_calls SET status='settled',receipt=?,reservation=? WHERE job=?",
                         (canonical({'prompt_tokens':0,'completion_tokens':0}),
                          canonical({'prices':{'input_per_million':'1','output_per_million':'1'}}),job))
        insert="INSERT INTO runs(id,task_id,scope_id,batch_id,config,mode,brief,status,reason,created_at,snapshot) VALUES(?,'t','s','b','{}','product_art','','failed',?,?,?)"
        snapshot={'stage_owner':'distill','collection_run':'collection','collection':{'sha256':'sha'}}
        store.db.execute(insert,(job,'Patch modifies a field more than once',1,None))
        with pytest.raises(AgentError,match='需要已在自动修正'):
            resume_visual_autofix(scheduler,job)
        store.db.execute("UPDATE runs SET snapshot=? WHERE id=?",(canonical(snapshot),job))
        store.db.execute(insert,('later','other',2,canonical(snapshot)))
        with pytest.raises(AgentError,match='后续'):
            resume_visual_autofix(scheduler,job)
        store.db.execute("DELETE FROM runs WHERE id='later'")
        store.stage_started(job,'rules','ok','visual_rules')
        store.stage_done(job,'rules',style)
        grant=resume_visual_autofix(scheduler,job)
        assert grant['cached']=={'rules':digest(style)} and scheduler.run(job)['status']=='queued'
        assert resume_visual_autofix(scheduler,job)==grant
        assert store.db.execute("SELECT count(*) FROM events WHERE job=? AND type='visual_autofix_resumed'",(job,)).fetchone()[0]==1
        assert store.db.execute("SELECT count(*) FROM model_calls WHERE job=?",(job,)).fetchone()[0]==2
    finally:scheduler.close()


def test_cards_retry_only_invalid_bound_fields():
    from visual_style_agent.source_copy import CopyCheck,policy
    from visual_style_agent.visual_distill import write_cards
    layout={'purpose':'model_display','crop':'knee_up','people':[{}],'subject':{'x':.5,'y':.05,'width':.4,'height':.9},
            'background_kind':'outdoor_snow','light_kind':'natural_soft','labels':[]}
    paths=['references/images/slot-05.jpg','a/slot-06.jpg','b/slot-06.png']
    refs=[{'reference':p,'layout':layout} for p in paths]
    calls=[]
    def model(key,task,payload):
        calls.append(payload)
        return {'is_mock':True,'cards':{'slot-05':{'intent':'待补蒸馏','transfer':'柔软','limits':'全身'},
                'slot-06':{'intent':'不唯一'},paths[1]:{'intent':'看清轮廓','transfer':'保留细节','limits':'仅用于穿着场景'}}}
    exhausted=[]
    cards=write_cards(model,refs,refs,[],CopyCheck(policy(['柔软'])),2,exhausted,[])
    assert len(calls)==3 and set(calls[1]['fields'])=={paths[0],paths[2]}
    assert {e['field'] for e in exhausted}=={'intent','transfer','limits'}
    assert all('需人工补充' in e['message'] for e in exhausted)
    assert cards[0]['intent']=='需人工补充' and cards[1]['intent']=='看清轮廓'
    assert all(c['crop']=='knee_up' and '裁至膝上' in c['arrangement'] for c in cards)


def test_rule_count_repair_preserves_evidence_in_one_round(tmp_path):
    from visual_style_agent.visual_skill_standard import coverage_issues,project_rules
    from visual_style_agent.store_skill_quality import DIMENSIONS
    products=[{'id':'A01','category':'外套'},{'id':'A02','category':'外套'}]
    rules=[rule(f'r{n:02d}','根据画面层次调整留白',topic='hero_composition',condition=f'布局变体{n}',
                dimension=DIMENSIONS[n%5]) for n in range(27)]
    style=dict(is_mock=False,rules=rules,support_products=['A01','A02'],validation_status='unvalidated',
               missing_dimensions=[],missing_layers=['category','task_recipe'])
    def inspect(rows):
        exported,_=project_rules(rows,products)
        return coverage_issues(exported)
    def repair(key,task,payload):
        item,=payload['feedback_items']
        assert task=='patch_style' and item['code']=='rule_count'
        assert all(k in item['text'] for k in ('27','25','合并候选组','r00','r26','证据并集'))
        return {'is_mock':False,'operations':[{'op':'modify','feedback_id':item['feedback_id'],'rule_id':'r00',
                    'field':'condition','value':'布局变体0、25或26'}]+[{'op':'delete','feedback_id':item['feedback_id'],
                    'rule_id':i,'reason':'适用条件已并入 r00'} for i in ('r25','r26')]}
    store=Store(tmp_path)
    try:output,records=prepare_style(store,'job',style,products,repair,1,2,sources={},inspect_export=inspect)
    finally:store.close()
    assert len(records)==1 and len(output['rules'])==25 and not inspect(output['rules'])
    assert output['rules'][0]['evidence']==['A01','A02']
