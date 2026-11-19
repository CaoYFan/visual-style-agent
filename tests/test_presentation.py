import copy
import json
import zipfile

import pytest
from pydantic import ValidationError

from visual_style_agent.domain import AgentConfig, AgentError, FrameBox
from visual_style_agent.engine import Agent
from visual_style_agent.presentation import compile_presentation,validate_frames,validate_plan,bind_prompt,geometry_findings
from visual_style_agent.quality import contract
from visual_style_agent.skills import load_skill
from visual_style_agent.validation import validate_observation,validate_evaluation


def frame(asset='seed:1'):
    return {'asset_id':asset,'frame_type':'model','garments':[{'x':.3,'y':.25,'width':.4,'height':.6}],
            'models':[{'box':{'x':.25,'y':.05,'width':.5,'height':.9},'facing':'front','pose':'standing, arms relaxed'}],
            'labels':[{'box':{'x':.02,'y':.1,'width':.2,'height':.1},'kind':'selling_point','text':'Source claim',
                       'legibility':'readable','foreground':'white','background':'blue','shape':'rectangle',
                       'alignment':'left','hierarchy':'primary','font_weight':'bold','font_height_ratio':.04}],
            'uncertain':[]}


def selection():
    return {'images':[{'asset_id':'seed:1','source_sha256':'source-hash','preview_sha256':'preview-hash','crop':[0,120,300,570],'source_order':8}]}


def templates():return {'version':1,'templates':[frame()]}


def planned():
    f=frame();return {'source_asset_id':'seed:1','garments':f['garments'],'models':f['models'],'labels':[],
                     'adaptations':['No-copy task; omit source promotional labels']}


@pytest.mark.parametrize('box',[{'x':.8,'y':0,'width':.3,'height':.3},{'x':0,'y':0,'width':0,'height':.3},
                               {'x':float('nan'),'y':0,'width':.2,'height':.3}])
def test_invalid_or_out_of_canvas_geometry_rejected(box):
    with pytest.raises(ValidationError):FrameBox.model_validate(box)


def test_crop_relative_geometry_and_unknown_label_text_are_explicit():
    f=frame();assert validate_frames([f],selection())[0]['asset_id']=='seed:1'
    for invalid in ([],[f,f],[frame('other:1')]):
        with pytest.raises(AgentError):validate_frames(invalid,selection())
    f['labels'][0]['legibility']='unreadable'
    with pytest.raises(AgentError,match='unknown'):validate_frames([f],selection())
    f['labels'][0]['text']=None;assert validate_frames([f],selection())


def test_legacy_observation_keeps_original_shape():
    o={'product_id':'seed','facts':['Visible garment'],'asset_ids':['seed'],'is_mock':False}
    assert validate_observation(o,{'id':'seed'})==o


def test_plan_cannot_silently_shrink_product_or_copy_source_claims():
    p=planned();assert validate_plan(p,templates(),[])==p
    p['garments'][0]['height']=.4;p['adaptations']=[]
    with pytest.raises(AgentError,match='adaptation'):validate_plan(p,templates(),[])
    p=planned();p['labels']=frame()['labels']
    with pytest.raises(AgentError,match='user-provided'):validate_plan(p,templates(),[])
    p['labels'][0]['text']='Own verified label'
    valid=validate_plan(p,templates(),['Own verified label'])
    prompt=bind_prompt({'prompt':'Keep target appearance','presentation':valid})['prompt']
    assert 'garment_metrics' in prompt and '0.6' in prompt and 'Own verified label' in prompt
    assert 'Source claim' not in prompt


def test_compilation_keeps_per_image_evidence_and_uses_refreshed_observations():
    o={'product_id':'seed','presentation':[frame()]};e={'seed':{'observation':o},'rounds':[], 'visual_inputs':{'seed':selection()}}
    compiled=compile_presentation(e);t=compiled['templates'][0]
    assert t['coordinate_space']=='selected_preview_normalized' and t['source_order']==8
    assert t['garment_metrics'][0]['bounding_area_ratio']==.24
    revised=copy.deepcopy(o);revised['presentation'][0]['garments'][0]['height']=.5
    e['revisions']=[{'refreshed':True,'observations':[revised]}]
    assert compile_presentation(e)['templates'][0]['garments'][0]['height']==.5
    e['seed']['observation'].pop('presentation')
    assert compile_presentation(e)['templates'][0]['garments'][0]['height']==.5


def test_qc_measures_output_not_source_and_rejects_false_positive(tmp_path):
    from PIL import Image
    from visual_style_agent.storage import file_hash
    assets=[]
    for name in ('target','output'):
        path=tmp_path/f'{name}.png';Image.new('RGB',(100,100),'gray').save(path)
        assets.append({'path':str(path),'sha256':file_hash(path)})
    plan={'count':1,'rule_ids':[],'presentation':planned()}
    qc=contract(assets[0],assets[1:],presentation=plan['presentation'])
    assert 'layout:garments' in qc['aspects']
    observed=frame(next(v['asset_id'] for v in qc['views'] if v['role']=='output' and v['view']=='full'))
    observed['labels']=[]
    assert geometry_findings(plan,[observed],qc)==[]
    observed['garments'][0]['height']=.35
    issues=geometry_findings(plan,[observed],qc);assert issues[0]['category']=='layout'
    checks=[{'aspect':a,'status':'match','output_index':0,'target_observation':'planned','output_observation':'visible',
             'target_asset_ids':[qc['views'][0]['asset_id']],'output_asset_ids':[observed['asset_id']],'repair':''} for a in qc['aspects']]
    value={'is_mock':False,'passed':True,'issues':[],'checks':checks,'presentation':[observed]}
    with pytest.raises(AgentError,match='contradict'):validate_evaluation(value,plan,qc)
    value['passed']=False;assert not validate_evaluation(value,plan,qc)['passed']
    observed['asset_id']='seed:1'
    with pytest.raises(AgentError,match='outputs'):geometry_findings(plan,[observed],qc)


def test_multi_image_archive_contains_verified_presentation_and_reuse_plan(tmp_path,monkeypatch):
    from test_v4_learning import install_collection
    install_collection(monkeypatch)
    a=Agent(tmp_path/'learn')
    try:
        j=a.create(AgentConfig(learning_only=True,learning_images=True,limits={'image_calls':0}))
        result=a.run(j);assert result['reason']=='learning_review'
        artifact=result['waiting']['artifact'];loaded=load_skill(artifact)
        assert len(loaded['presentation']['templates'])==24
        assert len({r['asset_id'] for r in loaded['presentation']['templates']})==24
        with zipfile.ZipFile(artifact['archive']) as z:assert 'references/presentation.json' in z.namelist()
    finally:a.close()
    b=Agent(tmp_path/'reuse')
    try:
        j=b.create(AgentConfig(learning_images=True),skill_archive=artifact['archive'],skill_hash=artifact['sha256'],demo_target=True)
        result=b.run(j);assert result['status']=='waiting_confirmation'
        run=b.store.records(j,'generation_runs')[0]
        assert run['plan']['presentation']['source_asset_id'] in {r['asset_id'] for r in loaded['presentation']['templates']}
        assert 'PRESENTATION REQUIREMENTS' in run['plan']['prompt']
        assert run['quality_contract']['version']==5
    finally:b.close()
