import copy
import json
from pathlib import Path

from PIL import Image
import pytest

from visual_style_agent.collection_design import (
    apply_collection_review,compile_collection,conservative_sharing,conservative_structure,distill_collection,freeze_collection,organize_collection,
    validate_collection_observation,validate_collection_structure,visual_batch,
    canonical_color_map,compile_variant_relationships,qualify_collections,validate_palette,
)
from visual_style_agent.domain import AgentConfig,AgentError
from visual_style_agent.engine import Agent
from visual_style_agent.storage import Store,digest,file_hash,write_json


def album(root,ident='seed',native=True):
    root.mkdir(parents=True,exist_ok=True)
    gallery=[]
    for i,color in enumerate(['red','blue','white']):
        p=root/(ident+('' if i==0 else '-'+str(i))+'.png')
        Image.new('RGB',(100,160),(color if ident=='seed' else ['green','purple','gray'][i])).save(p)
        gallery.append({'path':str(p.resolve()),'sha256':file_hash(p),'width':100,'height':160,
            'source_url':f'https://img.alicdn.com/{ident}-{i}.png','role':['main','detail','notice'][i]})
    url='https://detail.tmall.com/item.htm?id='+('100' if ident=='seed' else '200')
    product={'id':ident,'brand':'Test','category':'coat','series':'test','source_url':url,
        'asset':gallery[0]['path'],'sha256':gallery[0]['sha256'],'is_mock':True}
    occurrences=[{'source_order':i+1,'source_url':gallery[j]['source_url'],
        'role':role,'order_evidence':'dom'} for i,(j,role) in enumerate([(0,'main'),(1,'detail'),(0,'detail'),(2,'notice')])]
    cap=Path(product['asset']).with_suffix('.capture.json')
    write_json(cap,{'product':{'source_url':url,'images':[{'url':r['source_url'],'role':r['role']} for r in occurrences]}})
    data={'brand':'Test','category':'coat','source_url':url,'collection_status':'complete','media_scope':'full',
        'gallery':gallery,'page_sha256':file_hash(cap),'duplicate_sources':[],
        'missing_media':[],'truncated_media':0,'missing_modules':[]}
    if native:data['media_occurrences']=occurrences
    write_json(Path(product['asset']).with_suffix('.source.json'),data)
    return product


def observation(snapshot):
    frames=[]
    for i,asset in enumerate(snapshot['assets']):
        frames.append({'asset_id':asset['asset_id'],'role':['flatlay','detail','platform_notice'][i],
            'scene':'studio','colors':['黑色','白色'] if i<2 else [],
            'arrangement':'左侧黑色，右侧白色' if i<2 else '',
            'detail_scope':'shared_explicit' if i==1 else 'not_applicable',
            'shared_colors':['黑色','白色'] if i==1 else [],
            'evidence':'图中明确标注黑白两色共用该细节' if i==1 else '可见左右两色',
            'uncertain':[]})
    return {'is_mock':True,'frames':frames}


def test_counts_occurrences_multi_color_and_shared_details_are_separate(tmp_path):
    snapshot=freeze_collection(album(tmp_path))
    design=compile_collection(snapshot,[observation(snapshot)])
    assert design['counts']=={'unique_files':3,'display_occurrences':4,'product_occurrences':3,
        'platform_notice_occurrences':1,'observed_assets':3,'detail_regions':None,'planned_outputs':None}
    assert [r['asset_id'] for r in design['sequence']]==['seed@1','seed@2','seed@1','seed@3']
    assert design['role_counts']=={'flatlay':2,'detail':1,'platform_notice':1}
    assert design['color_appearances']['黑色']==['seed#1','seed#2','seed#3']
    assert len(design['multi_color_frames'])==2
    assert len(design['shared_details'])==1  # Shared detail is not duplicated for each color.
    assert design['counts']['planned_outputs'] is None  # Never invent a production count.


def test_legacy_capture_restores_saved_order_without_inventing_discarded_dom_repetitions(tmp_path):
    snapshot=freeze_collection(album(tmp_path,native=False))
    assert len(snapshot['occurrences'])==4
    assert snapshot['order_basis']=='legacy_normalized_capture'
    assert snapshot['uncertain']
    Path(snapshot['inputs'][1]['path']).write_text('{}')
    with pytest.raises(AgentError,match='evidence changed'):compile_collection(snapshot,[])


def test_new_variant_inventory_preserves_binding_without_adding_display_slots(tmp_path):
    from visual_style_agent.collection_bundle import bundle_collections,validate_collections
    from visual_style_agent.image_sets import product_sequence

    product=album(tmp_path/'album')
    source=Path(product['asset']).with_suffix('.source.json');data=json.loads(source.read_text())
    image={k:data['gallery'][1][k] for k in ('path','sha256','source_url')}
    data['media_occurrences'].append({'source_order':5,'source_url':image['source_url'],
        'role':'sku','order_evidence':'variant_binding'})
    data.update(collection_dataset_version=1,variants={'source_observed':True,'source_truncated':False,'selected_sku_id':'10',
        'skus':[{'sku_id':'10','skc_id':None,'skc_binding_conflict':False,'images':[image],
                 'missing_image':False,'unarchived_image_urls':[]}],'skcs':[]})
    write_json(source,data)
    snapshot=freeze_collection(product);design=compile_collection(snapshot,[observation(snapshot)])
    store=Store(tmp_path/'data')
    try:
        store.put('job','collection_snapshots',snapshot['sha256'],snapshot)
        store.put('job','collection_designs',snapshot['sha256'],design)
        bundle,files=bundle_collections(store,'job',[product])
        row=bundle['products'][0];inventory=row['variant_inventory']
        assert inventory['skus'][0]['asset_ids']==['seed@2'] and inventory['skcs']==[]
        assert inventory['supplemental_occurrence_ids']==['seed#5']
        assert len(row['occurrences'])==5 and [o['occurrence_id'] for o in product_sequence(row)[0]]==['seed#1','seed#2','seed#3','seed#4']
        inventory['skus'][0]['asset_ids']=['foreign@1']
        with pytest.raises(AgentError,match='unarchived image'):
            validate_collections(bundle,[product],files.__getitem__)
    finally:store.close()


@pytest.mark.parametrize('change',['file','order','foreign','missing','scope'])
def test_collection_rejects_changed_or_incomplete_evidence(tmp_path,change):
    product=album(tmp_path);path=Path(product['asset']).with_suffix('.source.json')
    data=json.loads(path.read_text())
    if change=='file':Path(data['gallery'][1]['path']).write_bytes(b'changed')
    if change=='order':data['media_occurrences'][1]['source_order']=9
    if change=='foreign':data['media_occurrences'][1]['source_url']='https://img.alicdn.com/foreign.png'
    if change=='missing':data['missing_modules']=['detail_images']
    if change=='scope':data['media_scope']='main'
    write_json(path,data)
    with pytest.raises(AgentError):freeze_collection(product)


def test_no_implicit_all_color_sharing_and_complete_visual_coverage(tmp_path):
    snapshot=freeze_collection(album(tmp_path));seen=observation(snapshot)
    frame=seen['frames'][1];frame.update(detail_scope='unknown',shared_colors=[])
    design=compile_collection(snapshot,[seen])
    assert not design['shared_details']
    assert design['unresolved_relations'][0]['asset_id']=='seed@2'
    partial=compile_collection(snapshot,[seen|{'frames':seen['frames'][:1]}])
    assert partial['missing_asset_ids']==['seed@2','seed@3']
    assert partial['status']=='needs_review'
    with pytest.raises(AgentError,match='foreign'):compile_collection(snapshot,[seen|{'frames':[frame|{'asset_id':'other@1'}]}])


@pytest.mark.parametrize('change',['duplicate','omitted','shared','layout'])
def test_visual_contract_rejects_false_relations(tmp_path,change):
    snapshot=freeze_collection(album(tmp_path));value=observation(snapshot)
    payload={'frames':snapshot['assets']}
    if change=='duplicate':value['frames'][1]=copy.deepcopy(value['frames'][0])
    if change=='omitted':value['frames'].pop()
    if change=='shared':value['frames'][1]['shared_colors']=[]
    if change=='layout':value['frames'][0]['arrangement']=''
    with pytest.raises(AgentError):validate_collection_observation(value,payload)


def test_real_pi_mock_path_exports_and_replays_without_more_calls(tmp_path):
    products=[album(tmp_path/'assets'),album(tmp_path/'assets','second')]
    manifest=tmp_path/'assets'/'reference-set.json';write_json(manifest,{'status':'collected','products':products})
    agent=Agent(tmp_path/'data')
    try:
        job=agent.create(AgentConfig(learning_only=True,limits={'image_calls':0}))
        for p in products:agent.store.put(job,'products',p['id'],p)
        result=agent.collection_design(job,manifest,tmp_path/'result',batch_size=2)
        assert len(result['products'])==2
        assert all(p['counts']['observed_assets']==3 for p in result['products'])
        assert (tmp_path/'result'/'report.md').is_file()
        count=agent.store.counters(job)
        result2=agent.collection_design(job,manifest,tmp_path/'result',batch_size=2)
        assert result==result2
        assert agent.store.counters(job)==count
        assert agent.store.job(job)['status']=='created'  # No original review/checkpoint mutation.
        from visual_style_agent.pi_runtime import PiRuntime
        from visual_style_agent.adapters import Tools
        config=AgentConfig()
        pi=PiRuntime(agent.store,job,config,agent.project,Tools(agent.store,job,config))
        payload=visual_batch(freeze_collection(products[0]),freeze_collection(products[0])['assets'][:1],tmp_path/'preview')
        images,resources=pi.image_inputs('observe_collection',payload)
        assert images[0]['type']=='image' and resources[0]['asset_id']=='seed@1'
        assert resources[0]['role']=='collection_source'
        Path(payload['source_previews'][0]['path']).write_bytes(b'changed')
        with pytest.raises(AgentError,match='preview changed'):pi.image_inputs('observe_collection',payload)
    finally:agent.close()


def test_interruption_persists_partial_coverage_and_cancel_is_honored(tmp_path):
    product=album(tmp_path/'assets');snapshot=freeze_collection(product)
    store=Store(tmp_path/'data');agent=Agent(store.root)
    try:
        job=agent.create(AgentConfig(learning_only=True,limits={'image_calls':0}))
        def model(key,task,payload):
            if payload['frames'][0]['asset_id']=='seed@2':raise RuntimeError('interrupted')
            return observation(snapshot)|{'frames':observation(snapshot)['frames'][:1]}
        with pytest.raises(RuntimeError,match='interrupted'):
            distill_collection(store,job,product,model,batch_size=1)
        design=store.get(job,'collection_designs',snapshot['sha256'])
        assert design['counts']['observed_assets']==1 and len(design['missing_asset_ids'])==2
        store.request_cancel(job)
        from visual_style_agent.domain import Cancelled
        with pytest.raises(Cancelled):distill_collection(store,job,product,model)
    finally:store.close();agent.close()


def test_browser_keeps_dom_repetitions_without_inventing_network_positions():
    from visual_style_agent.tmall_browser import parse_snapshot
    url='https://detail.tmall.com/item.htm?id=100'
    a='https://img.alicdn.com/a.png';b='https://img.alicdn.com/b.png'
    result=parse_snapshot(url,{'url':url,'product_title':'Test coat','properties':{'品牌':'Test','品类':'coat'},
        'images':[{'url':a,'role':'main'},{'url':a,'role':'gallery'},{'url':b,'role':'detail'}]},
        [{'id':'100','images':[a,b]}])
    assert len(result['images'])==2
    assert [r['role'] for r in result['media_occurrences']]==['main','gallery','detail']
    assert [r['source_order'] for r in result['media_occurrences']]==[1,2,3]


def test_collector_hash_dedup_keeps_every_occurrence_and_freezes_it(tmp_path):
    from io import BytesIO
    from visual_style_agent.tmall import TmallPlatform
    image=BytesIO();Image.new('RGB',(40,60),'red').save(image,'PNG')
    a='https://img.alicdn.com/a.png';b='https://img.alicdn.com/b.png'
    info={'id':'100','brand':'Test','category':'coat','source_url':'https://detail.tmall.com/item.htm?id=100',
        'images':[{'url':a,'role':'main'},{'url':b,'role':'detail'}]}
    adapter=TmallPlatform({'asset_directory':str(tmp_path)})
    product=adapter._save_product('seed',info,b'capture',lambda _:image.getvalue())
    snapshot=freeze_collection(product)
    assert len(snapshot['assets'])==1 and len(snapshot['occurrences'])==2
    assert snapshot['occurrences'][0]['asset_id']==snapshot['occurrences'][1]['asset_id']


def test_unproven_sharing_and_ambiguous_colors_are_quarantined_without_false_coverage(tmp_path):
    snapshot=freeze_collection(album(tmp_path));raw=observation(snapshot)
    raw['frames'][0]['arrangement']=''
    raw['frames']=raw['frames'][:2]
    cleaned=conservative_sharing(raw,{'frames':snapshot['assets']})
    assert cleaned['frames'][0]['colors']==[]
    assert cleaned['frames'][1]['shared_colors']==[]
    assert cleaned['missing_asset_ids']==['seed@3']
    validate_collection_observation(cleaned,{'frames':snapshot['assets']})
    result=compile_collection(snapshot,[cleaned])
    assert result['counts']['observed_assets']==2 and result['missing_asset_ids']==['seed@3']
    assert not result['shared_details']


@pytest.mark.parametrize('fault',[None,'order','color','notice','property'])
def test_full_structure_preserves_sequence_and_separates_presentation_from_properties(tmp_path,fault):
    snapshot=freeze_collection(album(tmp_path));design=compile_collection(snapshot,[observation(snapshot)])
    structure={'is_mock':True,'sections':[{'title':'全册','occurrence_ids':['seed#1','seed#2','seed#3','seed#4'],
        'scope':'common','colors':[],'reason':'保留原顺序'}],
        'color_roles':[{'color':color,'role':'unknown','evidence_asset_ids':['seed@1'],'reason':'可见该色'} for color in ['黑色','白色']],
        'shared_modules':[{'occurrence_ids':['seed#2'],'colors':['黑色','白色'],'scope':'presentation_only','reason':'商品共用详情模块只出现一次'}],
        'uncertain':[]}
    if fault=='order':structure['sections'][0]['occurrence_ids'].reverse()
    if fault=='color':structure['color_roles'][0]['color']='红色'
    if fault=='notice':structure['shared_modules'][0]['occurrence_ids']=['seed#4']
    if fault=='property':structure['shared_modules'][0]['scope']='all_colors_same_material'
    if fault:
        with pytest.raises((AgentError,ValueError)):validate_collection_structure(structure,design)
    else:
        value=validate_collection_structure(structure,design)
        assert value['shared_modules'][0]['scope']=='presentation_only'


def test_paid_collection_recovery_requires_exact_identity_and_unchanged_pixels(tmp_path):
    from visual_style_agent.adapters import Tools
    from visual_style_agent.pi_runtime import PiRuntime
    from visual_style_agent.storage import canonical
    product=album(tmp_path/'assets');snapshot=freeze_collection(product)
    payload=visual_batch(snapshot,snapshot['assets'],tmp_path/'preview')
    agent=Agent(tmp_path/'data')
    try:
        config=AgentConfig();job=agent.create(config);pi=PiRuntime(agent.store,job,config,agent.project,Tools(agent.store,job,config))
        agent.store.stage_started(job,'paid-stage','original-input','observe_collection')
        with agent.store.db:
            agent.store.db.execute('INSERT INTO model_calls VALUES(?,?,?,?,?,?,?)',(
                job,'paid-call','paid-stage',config.model_id,'settled','{}',canonical({'prompt_tokens':1,'completion_tokens':1})))
        agent.store.put(job,'provider_responses','paid-call',{'stage':'paid-stage','model':config.model_id,
            'stop_reason':'stop','text':canonical(observation(snapshot))})
        before=agent.store.counters(job)
        assert pi._paid_collection_response('paid-stage',payload,'different-input',config.model_id) is None
        value=pi._paid_collection_response('paid-stage',payload,'original-input',config.model_id)
        assert not value['frames'][1]['shared_colors'] and pi.process is None
        assert agent.store.counters(job)==before
        Path(payload['source_previews'][0]['path']).write_bytes(b'changed')
        with pytest.raises(AgentError,match='evidence changed'):
            pi._paid_collection_response('paid-stage',payload,'original-input',config.model_id)
    finally:agent.close()


def test_semantic_groups_cannot_reorder_or_remove_source_occurrences(tmp_path):
    snapshot=freeze_collection(album(tmp_path));design=compile_collection(snapshot,[observation(snapshot)])
    raw={'is_mock':True,'sections':[
        {'title':'非连续同类图','occurrence_ids':['seed#3','seed#1'],'scope':'common','colors':[],'reason':'语义归类'},
        {'title':'说明','occurrence_ids':['seed#4'],'scope':'common','colors':[],'reason':'平台说明'}],
        'color_roles':[{'color':color,'role':'unknown','evidence_asset_ids':['seed@1'],'reason':'可见该色'} for color in ['黑色','白色']],
        'shared_modules':[{'occurrence_ids':['seed#2','seed#4'],'colors':[], 'scope':'presentation_only','reason':'未经确认的通用材质断言'}],
        'uncertain':[]}
    result=conservative_structure(raw,design)
    assert [i for s in result['sections'] for i in s['occurrence_ids']]==['seed#1','seed#2','seed#3','seed#4']
    assert result['sections'][1]['scope']=='unknown'
    assert result['shared_modules'][0]['occurrence_ids']==['seed#2']
    assert result['shared_modules'][0]['colors']==[]
    assert '材质断言' not in result['shared_modules'][0]['reason']
    validate_collection_structure(result,design)
    assert conservative_structure(result,design)==result
    # A foreign evidence id is never silently dropped; the error names the valid ids so the model can correct itself.
    for foreign in (['seed@1','seed@9'],['seed@9']):
        raw['color_roles'][0]['evidence_asset_ids']=foreign
        with pytest.raises(AgentError,match=r'seed@9.*valid evidence_asset_ids for this color: seed@1'):
            validate_collection_structure(conservative_structure(raw,design),design)


def test_unsupported_color_card_claim_is_fatal_and_names_the_image(tmp_path):
    snapshot=freeze_collection(album(tmp_path))
    payload=visual_batch(snapshot,snapshot['assets'],tmp_path/'previews')
    raw=observation(snapshot);raw['frames'][2].update(is_color_card=True,colors=[],product_scope='other_product')
    with pytest.raises(AgentError,match='Color card needs visible target garment option evidence: '+raw['frames'][2]['asset_id']):
        validate_collection_observation(conservative_sharing(raw,payload),payload)


def test_explicit_visual_review_is_hash_bound_idempotent_and_never_user_approval(tmp_path):
    product=album(tmp_path/'assets');snapshot=freeze_collection(product)
    observed=observation(snapshot)
    for frame in observed['frames']:
        frame.update(detail_scope='not_applicable',shared_colors=[])
    design=compile_collection(snapshot,[observed]);agent=Agent(tmp_path/'data')
    try:
        job=agent.create(AgentConfig())
        agent.store.put(job,'collection_snapshots',snapshot['sha256'],snapshot)
        agent.store.put(job,'collection_designs',snapshot['sha256'],design)
        frames=[f|{'source_sha256':a['sha256']} for f,a in zip(observed['frames'],snapshot['assets'],strict=True)]
        structure={'is_mock':True,'sections':[{'title':'全册','occurrence_ids':[r['occurrence_id'] for r in snapshot['occurrences']],
            'scope':'common','colors':[],'reason':'原图复核'}],
            'color_roles':[{'color':color,'role':'unknown','evidence_asset_ids':['seed@1'],'reason':'原图颜色'} for color in ['黑色','白色']],
            'shared_modules':[{'occurrence_ids':['seed#2'],'colors':[],'scope':'presentation_only','reason':'一次集中展示','sample_color':'黑色'}],
            'uncertain':[]}
        row={'snapshot_sha256':snapshot['sha256'],'base_design_sha256':design['sha256'],
            'frames':frames,'structure':structure,'variants':['黑色','白色'],'notes':['explicit fixture review']}
        review={'version':1,'reviewer':'fixture reviewer, not user approval','products':[row]}
        before=agent.store.counters(job)
        invalid=copy.deepcopy(review);invalid['products'][0]['frames'][0]['source_sha256']='0'*64
        with pytest.raises(AgentError,match='source hash'):apply_collection_review(agent.store,job,invalid)
        assert not agent.store.records(job,'collection_reviews')
        result=apply_collection_review(agent.store,job,review)[0]
        assert not result['review']['user_accepted'] and not result['property_sharing_verified']
        assert apply_collection_review(agent.store,job,review)==[result]
        def no_model(*_):raise AssertionError('Accepted review must not be silently replaced by another model pass')
        assert distill_collection(agent.store,job,product,no_model)==result
        assert organize_collection(agent.store,job,result,no_model)==result
        assert agent.store.counters(job)==before
        assert not agent.store.records(job,'accepted_learning')
        stale=copy.deepcopy(review);stale['products'][0]['notes']=['changed review']
        with pytest.raises(AgentError,match='superseded'):apply_collection_review(agent.store,job,stale)
    finally:agent.close()


def test_individual_image_resources_cannot_shift_when_a_contact_tile_is_ambiguous(tmp_path):
    from visual_style_agent.pi_runtime import PiRuntime
    from visual_style_agent.adapters import Tools
    product=album(tmp_path/'assets');snapshot=freeze_collection(product)
    payload=visual_batch(snapshot,snapshot['assets'],tmp_path/'previews')
    agent=Agent(tmp_path/'data')
    try:
        config=AgentConfig();job=agent.create(config)
        pi=PiRuntime(agent.store,job,config,agent.project,Tools(agent.store,job,config))
        images,resources=pi.image_inputs('observe_collection',payload)
        assert len(images)==len(resources)==3
        assert [r['asset_id'] for r in resources]==['seed@1','seed@2','seed@3']
        assert [r['source_sha256'] for r in resources]==[a['sha256'] for a in snapshot['assets']]
        altered=copy.deepcopy(payload);altered['source_previews'][1]['asset_id']='seed@1'
        with pytest.raises(AgentError,match='bindings differ'):pi.image_inputs('observe_collection',altered)
    finally:agent.close()


def test_thin_divider_image_keeps_a_visible_contact_tile(tmp_path):
    product=album(tmp_path)
    source=Path(product['asset']).with_suffix('.source.json');data=json.loads(source.read_text())
    divider=Path(data['gallery'][1]['path']);Image.new('RGB',(1000,2),'gray').save(divider)
    data['gallery'][1].update(sha256=file_hash(divider),width=1000,height=2);write_json(source,data)
    snapshot=freeze_collection(product)
    payload=visual_batch(snapshot,snapshot['assets'],tmp_path/'previews')
    assert len(payload['source_previews'])==3
    with Image.open(payload['source_previews'][1]['path']) as preview:assert min(preview.size)>=32


def test_color_specific_detail_preserves_its_scope_without_shared_claims(tmp_path):
    snapshot=freeze_collection(album(tmp_path))
    raw=observation(snapshot)
    frame=raw['frames'][0]
    frame.update(detail_scope='color_specific',shared_colors=['粉红'])
    payload={'frames':snapshot['assets']}
    with pytest.raises(AgentError,match='cannot assert shared'):
        validate_collection_observation(raw,payload)
    checked=validate_collection_observation(conservative_sharing(raw,payload),payload)['frames'][0]
    assert checked['detail_scope']=='color_specific' and not checked['shared_colors']
    assert checked['colors']==frame['colors'] and '粉红' in checked['uncertain'][-1] and frame['shared_colors']==['粉红']


def test_identity_anchor_is_not_a_source_slot_and_arbitrary_foreign_ids_still_fail(tmp_path):
    snapshot=freeze_collection(album(tmp_path))
    payload=visual_batch(snapshot,snapshot['assets'][1:2],tmp_path/'previews')
    raw=observation(snapshot);raw['frames']=raw['frames'][:2]
    result=conservative_sharing(raw,payload)
    assert [f['asset_id'] for f in result['frames']]==['seed@2']
    validate_collection_observation(result,payload)
    raw['frames'][0]['asset_id']='foreign@1'
    with pytest.raises(AgentError):validate_collection_observation(conservative_sharing(raw,payload),payload)


def test_variant_groups_require_real_color_card_evidence_and_unique_aliases(tmp_path):
    snapshot=freeze_collection(album(tmp_path));raw=observation(snapshot)
    raw['frames'][0]['is_color_card']=True
    design=compile_collection(snapshot,[raw])
    structure={'is_mock':True,'sections':[{'title':'全册','occurrence_ids':[r['occurrence_id'] for r in design['sequence']],
        'scope':'common','colors':[],'reason':'source sequence'}],
        'color_roles':[{'color':c,'role':'unknown','evidence_asset_ids':['seed@1'],'reason':'source'} for c in ['黑色','白色']],
        'shared_modules':[],'uncertain':[],
        'variant_groups':[{'color':c,'aliases':[c],'color_card_asset_ids':['seed@1'],'reason':'visible card'} for c in ['黑色','白色']]}
    assert len(validate_collection_structure(structure,design)['variant_groups'])==2
    from copy import deepcopy
    proposal=deepcopy(structure)
    proposal['variant_groups'][0]['aliases'].append('未经证实的别名')
    with pytest.raises(AgentError,match='invents colors'):
        validate_collection_structure(proposal,design)
    checked=validate_collection_structure(conservative_structure(proposal,design),design)
    assert checked['variant_groups'][0]['aliases']==['黑色'] and '未经证实的别名' in checked['uncertain'][-1]
    assert proposal['variant_groups'][0]['aliases']==['黑色','未经证实的别名']
    proposal['variant_groups'][0]['color_card_asset_ids']=['foreign']
    with pytest.raises(AgentError):
        validate_collection_structure(conservative_structure(proposal,design),design)
    structure['variant_groups'][1]['aliases']=['黑色']
    with pytest.raises(AgentError,match='duplicate'):validate_collection_structure(structure,design)


def palette_fixture(names):
    card={'asset_id':'card','is_color_card':True,'belongs_to_target':'yes','colors':names,
        'matched_variants':[],'arrangement':'从左向右','evidence':'可见文字色卡','uncertain':[]}
    photo=card|{'asset_id':'photo','is_color_card':False,'colors':[],'matched_variants':[names[0]]}
    groups=[{'color':c,'aliases':[],'color_card_asset_ids':['card'],'reason':'visible label'} for c in names]
    return {'is_mock':True,'frames':[card,photo],'variants':groups,'uncertain':[]},{'frames':[{'asset_id':'card'},{'asset_id':'photo'}]}


def test_palette_empty_aliases_and_unique_code_removal_preserve_actual_label():
    raw,payload=palette_fixture(['燕麦色|7185','黑色|8056'])
    raw['variants'][0]['color']='燕麦色'
    result=validate_palette(raw,payload)
    assert result['variants'][0]['aliases']==['燕麦色|7185','燕麦色']
    assert result['frames'][1]['matched_variants']==['燕麦色']
    assert result['variants'][1]['aliases']==['黑色|8056']
    assert validate_palette(result,payload)==result


def test_two_labelled_pinks_cannot_be_merged_by_a_generic_alias():
    raw,payload=palette_fixture(['鲑鱼粉','水桃粉','黑色'])
    raw['variants'][0]['aliases']=['粉色'];raw['variants'][1]['aliases']=['粉色']
    result=validate_palette(raw,payload)
    assert all('粉色' not in g['aliases'] for g in result['variants'])
    result['variants'][0]['aliases'].append('粉色')  # Even one careless generic alias cannot select a pink.
    mapping=canonical_color_map(result['variants'],['粉色','蓝色','黑'])
    assert '粉色' not in mapping and mapping['黑']=='黑色'
    assert len(result['variants'])==3


def test_exact_code_labels_stay_distinct_when_their_short_name_is_identical():
    raw,payload=palette_fixture(['灰色|100','灰色|200'])
    result=validate_palette(raw,payload)
    assert result['frames'][1]['matched_variants']==['灰色|100']
    assert '灰色' not in canonical_color_map(result['variants'],['灰色'])


@pytest.mark.parametrize('fault',['invented','non_card','foreign_card','ambiguous_code','unknown_match'])
def test_palette_rejects_unproved_options_and_ambiguous_matches(fault):
    raw,payload=palette_fixture(['灰色|100','灰色|200'])
    if fault=='invented':raw['variants'][0]['color']='红色'
    if fault=='non_card':raw['frames'][0]['is_color_card']=False
    if fault=='foreign_card':raw['variants'][0]['color_card_asset_ids']=['other']
    if fault=='ambiguous_code':raw['frames'][1]['matched_variants']=['灰色']
    if fault=='unknown_match':raw['frames'][1]['matched_variants']=['红色']
    with pytest.raises(AgentError):validate_palette(raw,payload)


def test_non_target_palette_matches_are_quarantined_without_inventing_coverage():
    raw,payload=palette_fixture(['黑色','白色']);raw['frames'][1]['belongs_to_target']='uncertain'
    result=validate_palette(raw,payload)
    assert result['frames'][1]['matched_variants']==[]
    assert result['frames'][1]['uncertain']
    assert raw['frames'][1]['matched_variants']==['黑色']  # Paid response remains untouched.


def test_colour_match_with_explicit_ambiguity_is_not_counted_as_a_confirmed_skc():
    raw,payload=palette_fixture(['鲑鱼粉','水桃粉'])
    raw['frames'][1].update(matched_variants=['水桃粉'],uncertain=['存在鲑鱼粉这一相似选项，保留不确定性'])
    result=validate_palette(raw,payload)
    assert result['frames'][1]['matched_variants']==[] and result['frames'][1]['uncertain']
    assert raw['frames'][1]['matched_variants']==['水桃粉']


def test_variant_allocation_counts_occurrences_separately_and_keeps_one_shared_block():
    rows=[('card','information',['粉A','粉B'],True),('title','information',[],False),
        ('a','worn',['粉A'],False),('b','worn',['粉B'],False),('flat','flatlay',['粉B'],False),('detail','detail',['粉B'],False)]
    frames=[{'asset_id':i,'role':r,'colors':c,'is_color_card':card,'evidence':'模特区标题' if i=='title' else '',
        'arrangement':''} for i,r,c,card in rows]
    design={'frames':frames,'palette':{'variants':[{'color':c} for c in ['粉A','粉B']]},
        'sequence':[{'asset_id':a,'occurrence_id':str(i)} for i,a in enumerate(['card','title','a','b','b','flat','detail','detail'])]}
    result=compile_variant_relationships(design)
    assert result['model_files_by_variant']=={'粉A':['a'],'粉B':['b']}
    assert result['model_display_occurrences_by_variant']=={'粉A':['2'],'粉B':['3','4']}
    assert result['representative_details']==[{'asset_ids':['flat','detail'],'occurrence_ids':['5','6','7'],
        'sample_color':'粉B','file_count':2,'display_count':3,'scope':'presentation_only','property_sharing_verified':False}]
    assert result['uncertain']==[]


@pytest.mark.parametrize('fault',[None,'candidate','receipt','source','evidence'])
def test_automatic_qualification_recovers_without_models_or_user_acceptance(tmp_path,fault):
    product=album(tmp_path/'assets');snapshot=freeze_collection(product);raw=observation(snapshot)
    design=compile_collection(snapshot,[raw])
    structure={'is_mock':True,'sections':[{'title':'全册','occurrence_ids':[o['occurrence_id'] for o in design['sequence']],
        'scope':'common','colors':[],'reason':'source'}],
        'color_roles':[{'color':c,'role':'unknown','evidence_asset_ids':['seed@1'],'reason':'source'} for c in design['color_appearances']],
        'shared_modules':[],'uncertain':[]}
    design.update(structure=validate_collection_structure(structure,design),
        variant_relationships=compile_variant_relationships(design),property_sharing_verified=False,
        revalidation={'run_id':'fixture','reviewer_corrections_applied':False})
    design['sha256']=digest({k:v for k,v in design.items() if k!='sha256'})
    agent=Agent(tmp_path/'data')
    try:
        job=agent.create(AgentConfig());store=agent.store
        store.put(job,'collection_snapshots',snapshot['sha256'],snapshot)
        store.put(job,'collection_designs',snapshot['sha256'],compile_collection(snapshot,[raw]))
        store.put(job,'collection_revalidation_delivery','fixture:seed',design)
        audit=tmp_path/'audit.json';write_json(audit,{'source_checked':True})
        args={'checks':dict.fromkeys(['counts','sequence','multi_color','shared_presentation'],True),
            'evidence':[{'path':str(audit),'sha256':file_hash(audit)}]}
        with pytest.raises(AgentError,match='four'):qualify_collections(store,job,[design],**(args|{'checks':{}}))
        before=store.counters(job)
        qualified=qualify_collections(store,job,[design],**args)[0]
        assert qualify_collections(store,job,[design],**args)==[qualified]
        assert not qualified['qualification']['user_accepted']
        def no_model(*_):raise AssertionError('Qualified recovery must not call a model')
        if fault=='candidate':
            qualified['counts']['unique_files']=999;store.put(job,'collection_designs',snapshot['sha256'],qualified)
        if fault=='receipt':
            key=qualified['qualification']['receipt_sha256'];receipt=store.get(job,'collection_qualifications',key)
            receipt['checks']['counts']=False;store.put(job,'collection_qualifications',key,receipt)
        if fault=='source':Path(product['asset']).write_bytes(b'changed')
        if fault=='evidence':audit.write_text('changed')
        if fault:
            with pytest.raises(AgentError):distill_collection(store,job,product,no_model)
        else:
            assert distill_collection(store,job,product,no_model)==qualified
            assert organize_collection(store,job,qualified,no_model)==qualified
        assert store.counters(job)==before
        assert store.job(job)['status']=='created'
        assert not store.records(job,'accepted_learning')
    finally:agent.close()
