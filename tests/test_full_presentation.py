import copy
import hashlib
import json
import zipfile
from io import BytesIO
from pathlib import Path

import pytest
from PIL import Image

from visual_style_agent.domain import AgentConfig,AgentError
from visual_style_agent.engine import Agent
from visual_style_agent.adapters import Tools,MockPlatform
from visual_style_agent.learning_inputs import prepare_inputs,validate_inputs
from visual_style_agent.pi_runtime import PiRuntime
from visual_style_agent.presentation import compile_presentation,map_box,validate_frames,validate_plan
from visual_style_agent.skills import load_skill
from visual_style_agent.service import Service
from visual_style_agent.storage import canonical
from test_presentation import frame,planned
from test_v4_learning import install_collection


def classification(scene='plain_studio',role='worn'):
    return {'image_role':role,'scene':scene,'palette':'neutral','rendering':'photo',
            'reason':'Offline annotation fixture','core':['garment_scale','model_placement','label_system'],'exceptions':['Pose is per-frame, not universal']}


def test_crop_coordinates_round_trip_without_mistaking_local_occupancy_for_global():
    box={'x':.1,'y':.2,'width':.5,'height':.4};size=[220,1200];crop=[0,435,220,765]
    source=map_box(box,size,crop)
    assert source['height']==pytest.approx(.11) and source['y']==pytest.approx(.4175)
    assert map_box(source,size,crop,to_source=False)==pytest.approx(box)
    with pytest.raises(AgentError,match='beyond'):map_box({'x':0,'y':0,'width':1,'height':1},size,crop,False)


def test_full_previews_are_source_verified_and_distinct_from_long_page_crops(tmp_path,monkeypatch):
    install_collection(monkeypatch);a=Agent(tmp_path/'data')
    try:
        j=a.create(AgentConfig(learning_only=True,learning_images=True,limits={'image_calls':0}))
        p=MockPlatform(tmp_path/'assets').collect('seed');selection,root=prepare_inputs(a.store,j,p)
        assert selection['view_version']==2
        runtime=PiRuntime(a.store,j,AgentConfig.model_validate(a.store.job(j)['config']),a.project,Tools(a.store,j,AgentConfig.model_validate(a.store.job(j)['config'])))
        images,resources=runtime.image_inputs('observe',{'product':p})
        assert len(images)==6 and [r['view'] for r in resources]==['full']*4+['detail']*2
        for index,row in enumerate(selection['images']):
            assert resources[index]['crop']==[0,0,*row['source_size']]
            assert resources[index]['preview_sha256']==row['full_preview_sha256']
        with Image.open(root/selection['images'][2]['full_preview']) as whole,Image.open(root/selection['images'][2]['preview']) as detail:
            assert whole.height/whole.width>detail.height/detail.width
        row=selection['images'][2];(root/row['full_preview']).write_bytes(b'changed')
        with pytest.raises(AgentError,match='Full-frame'):validate_inputs(selection,lambda name:(root/name).read_bytes())
    finally:a.close()


def test_legacy_frozen_views_do_not_gain_unobserved_full_frames(tmp_path,monkeypatch):
    install_collection(monkeypatch);a=Agent(tmp_path/'data')
    try:
        config=AgentConfig(learning_only=True,learning_images=True,presentation_learning_version=1,limits={'image_calls':0})
        j=a.create(config);p=MockPlatform(tmp_path/'assets').collect('seed');selection,root=prepare_inputs(a.store,j,p)
        assert 'view_version' not in selection
        runtime=PiRuntime(a.store,j,config,a.project,Tools(a.store,j,config))
        assert len(runtime.image_inputs('observe',{'product':p})[0])==4
        assert prepare_inputs(a.store,j,p)[0]==selection
    finally:a.close()


def test_substyles_do_not_average_incompatible_scenes_or_duplicate_product_support():
    def receipt(ids):return {'view_version':2,'images':[{'asset_id':i,'source_sha256':'s','preview_sha256':'p','full_preview_sha256':'f',
        'source_size':[100,200],'crop':[0,20,100,150],'source_order':n+1} for n,i in enumerate(ids)]}
    frames=[frame('seed:1'),frame('seed:2'),frame('other:1')]
    for n,f in enumerate(frames):f['classification']=classification('snow' if n==2 else 'plain_studio')
    evidence={'seed':{'observation':{'product_id':'seed','presentation':frames[:2]}},
       'rounds':[{'observation':{'product_id':'other','presentation':frames[2:]}}],
       'visual_inputs':{'seed':receipt(['seed:1','seed:2']),'other':receipt(['other:1'])}}
    result=compile_presentation(evidence)
    assert result['version']==2 and len(result['groups'])==2
    assert all(g['independent_products']==1 for g in result['groups'])
    assert len(next(g for g in result['groups'] if 'plain_studio' in g['id'])['asset_ids'])==2
    assert all(t['coordinate_space']=='source_normalized' for t in result['templates'])
    bad=copy.deepcopy(frames[0]);bad['classification']=None
    with pytest.raises(AgentError,match='classification'):validate_frames([bad],receipt(['seed:1']))
    bad=copy.deepcopy(frames[0]);bad['classification']['image_role']='care'
    with pytest.raises(AgentError,match='Information'):validate_plan(planned(),{'templates':[bad]},[])


def test_new_protocol_receives_actual_full_and_detail_pixels_through_node(tmp_path,monkeypatch):
    from test_closure import provider_file
    install_collection(monkeypatch)
    provider=provider_file(tmp_path,"""
const parts=context.messages.flatMap(m=>m.content),pixels=parts.filter(p=>p.type==='image');
if(pixels.length!==6)throw Error('Expected four full frames and two detail crops');
const descriptions=parts.filter(p=>p.type==='text').map(p=>p.text).join(' ');
if(!descriptions.includes('view')||!descriptions.includes('full'))throw Error('Missing view labels');
const ids=payload.visual_inputs.images.map(r=>r.asset_id);
const result={product_id:payload.product.id,facts:['Offline pixel fixture'],asset_ids:[ids[0]],is_mock:false,
image_evidence:[{fact_index:0,asset_ids:[ids[0]]}],presentation:ids.map(asset_id=>({asset_id,frame_type:'other',garments:[],models:[],labels:[],
uncertain:['Fixture does not classify real apparel'],classification:{image_role:'unknown',scene:'unknown',palette:'unknown',rendering:'unknown',reason:'Offline only',core:[],exceptions:[]}}))};
""")
    a=Agent(tmp_path/'data')
    try:
        config=AgentConfig(execution='custom',provider_module=str(provider),image_adapter='disabled',learning_only=True,learning_images=True,limits={'image_calls':0})
        j=a.create(config);p=MockPlatform(tmp_path/'assets').collect('seed');runtime=PiRuntime(a.store,j,config,a.project,Tools(a.store,j,config))
        try:result=runtime.run('observe','observe',{'product':p})
        finally:runtime.close()
        assert len(result['presentation'])==4 and result['presentation'][0]['classification']['image_role']=='unknown'
    finally:a.close()


def test_portable_overlays_groups_and_api_assets_are_bound_to_frozen_evidence(tmp_path,monkeypatch):
    install_collection(monkeypatch);a=Agent(tmp_path/'data')
    try:
        j=a.create(AgentConfig(learning_only=True,learning_images=True,limits={'image_calls':0}));s=a.run(j)
        artifact=s['waiting']['artifact'];loaded=load_skill(artifact)
        assert loaded['presentation']['version']==2 and len(loaded['presentation_previews'])==24
        service=Service(a.root)
        try:
            report=service.presentation(j)
            assert report['available'] and report['is_mock'] and not report['effectiveness_validated']
            assert report['groups'][0]['independent_products']==6
            sha=report['templates'][0]['overlay_url'].split('/')[-1]
            assert hashlib.sha256(service.artifact(j,sha).read_bytes()).hexdigest()==sha
            inputs=service.learning_inputs(j);sha=inputs['items'][0]['images'][2]['full_preview_sha256']
            assert service.artifact(j,sha).is_file()
        finally:service.close()
        # Re-signing the manifest cannot make a misleading diagram valid.
        with zipfile.ZipFile(artifact['archive']) as z:files={name:z.read(name) for name in z.namelist()}
        name=loaded['presentation_previews'][0]['resource'];files[name]=files[loaded['presentation_previews'][1]['resource']]
        manifest=json.loads(files['manifest.json']);manifest['files'][name]=hashlib.sha256(files[name]).hexdigest();files['manifest.json']=canonical(manifest).encode()
        forged=tmp_path/'forged.skill'
        with zipfile.ZipFile(forged,'w') as z:
            for name,data in files.items():z.writestr(name,data)
        with pytest.raises(AgentError,match='reproduced'):load_skill(artifact|{'archive':str(forged),'sha256':hashlib.sha256(forged.read_bytes()).hexdigest()})
    finally:a.close()


def test_core_dimension_without_visible_evidence_is_demoted_and_recorded_not_fatal():
    """A product-only image whose model listed model_placement as core: the run continues without that rule."""
    f=frame();f.update(frame_type='product',models=[]);f['classification']=classification('other','hero')
    receipt={'view_version':2,'images':[{'asset_id':'seed:1','source_sha256':'s','preview_sha256':'p','full_preview_sha256':'f',
        'source_size':[100,200],'crop':[0,0,100,200],'source_order':1}]}
    parsed=validate_frames([f],receipt)[0]['classification']
    assert parsed['core']==['garment_scale','label_system']
    assert parsed['exceptions'][-1]=='model_placement removed from core: no visible models in this image'
    assert validate_frames([f],receipt)[0]['classification']['core']==parsed['core']  # input is not mutated
    f['uncertain']=['Model may be cropped out'];kept=validate_frames([f],receipt)[0]['classification']
    assert 'model_placement' in kept['core']  # explicit uncertainty keeps the rule, as before


def test_italic_labels_keep_weight_and_render(tmp_path):
    from visual_style_agent.composition import draw_labels
    from visual_style_agent.domain import LabelLayout
    from visual_style_agent.storage import file_hash

    fonts=(Path('/System/Library/Fonts/Supplemental/Arial.ttf'),Path('/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf'))
    font=next((path for path in fonts if path.is_file()),None)
    if font is None:pytest.skip('A system TrueType font is needed for the rendering assertion')
    label=frame()['labels'][0] | {'font_style':'italic','font_weight':'bold','legibility':'readable',
          'shape':'rectangle','box':{'x':.1,'y':.1,'width':.7,'height':.3},'font_height_ratio':.10}
    parsed=LabelLayout.model_validate(label).model_dump()
    assert parsed['font_style']=='italic' and parsed['font_weight']=='bold'
    selection={'presentation':{'labels':[parsed]},'font':{'path':str(font),'sha256':file_hash(font)}}
    expected=Image.new('RGB',(320,240),'white')
    regular=copy.deepcopy(selection);regular['presentation']['labels'][0]['font_style']='normal'
    draw_labels(expected,regular)
    actual=Image.new('RGB',(320,240),'white')
    assert draw_labels(actual,selection)[0]['font_style']=='italic'
    assert actual.tobytes()!=expected.tobytes()
