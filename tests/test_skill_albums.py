import base64
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageFont
import pytest

from visual_style_agent.domain import AgentError
from visual_style_agent.skill_albums import albums, choose_album
from visual_style_agent.skill_layers import confirm_detected_copy, fill_layers, frozen_asset, render_layers
from visual_style_agent.storage import Store, digest


BOX = {'x':.10,'y':.16,'width':.55,'height':.15}


def test_album_uses_source_region_order_repeated_assets_and_exact_measurements():
    assets = [{'asset_id':f'a-{i}','sha256':digest(i),'preview_sha256':digest([i]),
               'resource':f'assets/collections/{i}.jpg','size':[100,100]} for i in range(8)]
    frames = [{'asset_id':a['asset_id']} for a in assets]
    frames[0]['presentation'] = {'asset_id':'a-0','classification':{'image_role':'hero'},
                                 'garments':[BOX],'models':[],'labels':[]}
    sequence = [{'occurrence_id':f'p#{i}','order':i,'asset_id':f'a-{j}',
                 'source_role':'detail' if i==9 else 'gallery','role':'hero' if j==0 else 'detail'}
                for i,j in enumerate([0,0,1,2,3,4,5,6,7],1)]
    product = {'product_id':'p','assets':assets,'design_sha256':digest('design'),
               'design':{'sequence':sequence,'frames':frames}}
    skill = {'reference_index':[{'id':'p','category':'Polo'}],'is_mock':False,'recipes':[],
             'style':{'rules':[{'id':'layout','scope':'general','dimension':'layout','evidence':['p']}]},
             'presentation':{'version':2,'templates':[]},'collections':{'products':[product]}}
    selected = choose_album(albums(skill),'阔腿裤')
    assert [row['occurrence_id'] for row in selected['slots']]==[f'p#{i}' for i in range(1,9)]
    assert [row['source_order'] for row in selected['slots']]==list(range(1,9))
    assert [row['template_asset_id'] for row in selected['slots'][:2]]==['a-0','a-0']
    assert all(row['blocked_reason'] for row in selected['slots'][2:])


def label(kind,box,**overrides):
    return {'kind':kind,'box':box,'text':None,'foreground':'black','background':'white',
            'shape':'rounded_rectangle','opacity':.5,'corner_radius_ratio':.2,'hierarchy':'primary',
            'alignment':'left','font_weight':'normal','font_height_ratio':.035,**overrides}


def image_data(rgba):
    out=BytesIO()
    Image.new('RGBA',(16,16),rgba).save(out,format='PNG')
    return base64.b64encode(out.getvalue()).decode()


def test_five_overlay_types_render_from_target_inputs_and_receipt(tmp_path):
    try:
        font_path=ImageFont.truetype('DejaVuSans.ttf',12).path
    except OSError:
        font_path='/System/Library/Fonts/STHeiti Medium.ttc'
        if not Path(font_path).is_file():pytest.skip('No local font available')
    logo=frozen_asset(tmp_path,image_data((20,210,90,255)))
    red=frozen_asset(tmp_path,image_data((205,40,40,255)))
    frame={'labels':[label('selling_point',BOX,image_box={'x':.73,'y':.16,'width':.16,'height':.15}),
                     label('brand',{'x':.72,'y':.38,'width':.16,'height':.13}),
                     label('swatch',{'x':.15,'y':.65,'width':.39,'height':.1},swatch_capacity=4)]}
    request={'target_sha256':digest('target'),'colors':['red'],'overlays':
             {'font':frozen_asset(tmp_path,font_path,font=True),'logo':logo,'illustration':red,'selling_points':['Target benefit'],
              'swatches':[{'name':'red','asset':red},{'name':'unbound','asset':logo}],'use_detected':True}}
    layers=fill_layers(frame,request,{})
    assert [r['kind'] for r in layers]==['shape','image','text','logo','swatch']
    assert len(layers[-1]['colors'])==1
    output,receipt=render_layers(Image.new('RGB',(512,512),'grey'),layers)
    assert output.getpixel((400,120))[:3]==(205,40,40)
    assert [r['kind'] for r in receipt]==[r['kind'] for r in layers]
    assert receipt[2]['content']=={'text':'Target benefit','source':'provided'}
    Path(logo['path']).write_bytes(b'changed')
    with pytest.raises(AgentError,match='叠加素材已变更'):
        render_layers(Image.new('RGB',(512,512)),layers)


def test_missing_card_is_hidden_and_observed_copy_preserves_the_evidence():
    frame={'labels':[label('selling_point',BOX,text='来源防水宣传')]}
    request={'colors':[],'target_sha256':digest('target'),
             'overlays':{'selling_points':[],'swatches':[],'use_detected':True}}
    assert fill_layers(frame,request,{})==[]
    layers=fill_layers(frame,request,{'visible_selling_points':[{'text':'防泼水','box':BOX}]})
    assert layers[-1]['content']=={'text':'防泼水','source':'recognized','asset_sha256':request['target_sha256'],'box':BOX}
    assert layers[1]['diagram']=='water_drops'
    assert fill_layers(frame,request|{'overlays':request['overlays']|{'disabled':['p#4:0']}},
                       {'visible_selling_points':[{'text':'防泼水','box':BOX}]},occurrence='p#4')==[]


def test_copy_edits_and_settled_quality_failure_preserve_evidence(tmp_path):
    from visual_style_agent.skill_albums import failed_fidelity_evidence
    preview={'hash':'plan','points':[{'text':'保留','box':BOX},{'text':'旧文字','box':BOX},{'text':'删除','box':BOX}]}
    assert confirm_detected_copy(preview,{'hash':'plan','points':['保留','用户改写',None]})==(
        [{'text':'保留','box':BOX}],['用户改写'])
    store=Store(tmp_path)
    try:
        store.put('job','model_validation_feedback','qa',{'status':'pending','feedback':{'error':'missing checks'}})
        with store.transaction():
            for call,status in [('a','settled'),('b','unknown')]:
                store.db.execute('INSERT INTO model_calls(job,id,stage,model,status,reservation,receipt) VALUES(?,?,?,?,?,?,?)',
                                 ('job',call,'qa','mock',status,'{}','{}'))
                store.put('job','model_call_details',call,{'validation_result':'failed'})
        assert failed_fidelity_evidence(store,'job','qa',True) is None
        store.db.execute("UPDATE model_calls SET status='settled' WHERE id='b'")
        result=failed_fidelity_evidence(store,'job','qa',True)
        assert result['passed'] is False and result['checks']==[] and result['call_ids']==['a','b']
    finally:store.close()
