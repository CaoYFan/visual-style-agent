"""Workflow tests use labeled synthetic fixtures, never claim visual acceptance."""
import copy
import json
from pathlib import Path

from PIL import Image
import pytest

from visual_style_agent.collection_design import freeze_collection,validate_collection_observation
from visual_style_agent.collection_refinement import analyze_collection,build_collection,verify_refinement
from visual_style_agent.domain import AgentConfig,AgentError,Cancelled,NeedsInput
from visual_style_agent.engine import Agent
from visual_style_agent.pi_runtime import PiRuntime
from visual_style_agent.storage import digest,file_hash,write_json

NAMES=['鲑鱼粉','水桃粉','黑色']


def full_album(product):
    root=Path(product['asset']).parent;rows=[]
    for n in range(1,11):
        path=Path(product['asset']) if n==1 else root/(product['id']+'-album-'+str(n)+'.png')
        if n!=1:Image.new('RGB',(100,180),(n*20,int(digest(product['id'])[:2],16),int(digest(product['id'])[2:4],16))).save(path)
        with Image.open(path) as im:w,h=im.size
        rows.append({'path':str(path.resolve()),'sha256':file_hash(path),'width':w,'height':h,
            'source_url':f'https://img.alicdn.com/{product["id"]}/{n}.png','role':'main' if n==1 else 'gallery' if n==2 else 'notice' if n==10 else 'detail'})
    order=list(range(10));order.insert(5,4)  # Same model file appears twice, not another file/SKC.
    occurrences=[{'source_order':i+1,'source_url':rows[n]['source_url'],'role':rows[n]['role'],'order_evidence':'dom'} for i,n in enumerate(order)]
    write_json(Path(product['asset']).with_suffix('.source.json'),{'collection_status':'complete','media_scope':'full',
        'brand':product['brand'],'category':product['category'],'source_url':product['source_url'],
        'gallery':rows,'media_occurrences':occurrences,'missing_media':[],'missing_modules':[],'truncated_media':0})
    return product


def collection_response(payload,no_cards=False):
    roles=['hero','information','information','separator','worn','worn','worn','flatlay','detail','platform_notice']
    frames=[]
    for a in payload['frames']:
        n=int(a['asset_id'].rsplit('@',1)[1]);card=n in {2,3} and not no_cards
        colors=(NAMES[:2] if n==2 else NAMES[2:]) if card else ['黑色'] if n==7 else ['粉色'] if n in {1,5,6,8} else ['灰色'] if n==9 else []
        frames.append({'asset_id':a['asset_id'],'role':roles[n-1],'scene':'fixture','colors':colors,
            'arrangement':'左鲑鱼粉、右水桃粉' if card and n==2 else '',
            'detail_scope':'unknown' if n==9 else 'not_applicable','shared_colors':[],
            'evidence':'模特区标题' if n==4 else 'MOCK labeled fixture, not pixel recognition','uncertain':[],
            'is_color_card':card,'product_scope':'target_product' if card else 'non_product' if n in {4,10} else 'unknown',
            'multiple_variants':len(colors)>1})
    return validate_collection_observation({'is_mock':True,'frames':frames},payload)


def palette_response(payload,unknown=False,mixed=False):
    frames=[];groups=[]
    for a in payload['frames']:
        n=int(a['asset_id'].rsplit('@',1)[1]);card=n in {2,3};colors=(NAMES[:2] if n==2 else NAMES[2:]) if card else []
        target='yes' if n not in {4,10} else 'no'
        match=[] if card or n in {4,10} else [NAMES[0] if n in {1,5} else NAMES[2] if n==7 else NAMES[1]]
        if unknown and n==9:target='uncertain';match=[]
        if mixed and n==1:target='uncertain';match=[]
        frames.append({'asset_id':a['asset_id'],'is_color_card':card,'belongs_to_target':target,'colors':colors,
            'matched_variants':match,'arrangement':'左鲑鱼粉、右水桃粉' if n==2 else 'MOCK fixture position',
            'evidence':'MOCK explicit fixture label','uncertain':['无法确认'] if target=='uncertain' else []})
        for c in colors:groups.append({'color':c,'aliases':[c],'color_card_asset_ids':[a['asset_id']],'reason':'MOCK visible fixture label'})
    return {'is_mock':True,'frames':frames,'variants':groups,'uncertain':[]}


def structure_response(payload):
    d=payload['design']
    return {'is_mock':True,'sections':[{'title':'MOCK full album','occurrence_ids':[o['occurrence_id'] for o in d['sequence']],
        'scope':'common','colors':[],'reason':'MOCK exact source order'}],
        'color_roles':[{'color':c,'role':'unknown','evidence_asset_ids':[f['asset_id'] for f in d['frames'] if c in f['colors']],
            'reason':'MOCK fixture evidence'} for c in d['color_appearances']],
        'shared_modules':[],'uncertain':[]}


class Model:
    def __init__(self,*,fail=None,no_cards=False,unknown=False,mixed=False):
        self.calls=[];self.fail=fail;self.no_cards=no_cards;self.unknown=unknown;self.mixed=mixed
    def __call__(self,key,task,payload):
        phase='observation' if task=='observe_collection' else 'structure' if task=='organize_collection' else 'palette' if all(int(f['asset_id'].rsplit('@',1)[1]) in {2,3} for f in payload['frames']) else 'photos'
        self.calls.append((key,task,phase,copy.deepcopy(payload)))
        if self.fail==phase:self.fail=None;raise NeedsInput('model_budget_exceeded','Offline budget interruption fixture')
        if task=='observe_collection':return collection_response(payload,self.no_cards)
        if task=='observe_palette':return palette_response(payload,self.unknown,self.mixed)
        return structure_response(payload)


@pytest.fixture
def prepared(tmp_path):
    from visual_style_agent.adapters import MockPlatform
    p=full_album(MockPlatform(tmp_path/'assets').collect('seed'));agent=Agent(tmp_path/'data');job=agent.create(AgentConfig())
    yield agent,job,p
    agent.close()


def test_default_small_batches_preserve_colour_files_repeated_occurrences_and_common_details(prepared):
    a,j,p=prepared;model=Model();d=build_collection(a.store,j,p,model)
    assert d['variants']==NAMES
    assert d['counts']['unique_files']==10 and d['counts']['display_occurrences']==11
    assert d['counts']['planned_outputs'] is None
    rel=d['variant_relationships']
    assert {k:len(v) for k,v in rel['model_files_by_variant'].items()}==dict.fromkeys(NAMES,1)
    assert len(rel['model_display_occurrences_by_variant'][NAMES[0]])==2
    assert rel['representative_details'][0]['asset_ids']==['seed@8','seed@9']
    assert rel['representative_details'][0]['sample_color']==NAMES[1]
    assert all(not b['property_sharing_verified'] for b in rel['representative_details'])
    assert any(m['sample_color']==NAMES[1] for m in d['shared_presentation_modules'])
    phases={x['phase'] for x in a.store.records(j,'collection_refinement_steps')}
    assert phases=={'palette','models','details','relations','roles','structure'}
    for _,task,_,payload in model.calls:
        if task=='observe_palette':
            assert len(payload['frames'])<=8 and len(payload['source_previews'])==len(payload['frames'])
            assert 'expected_counts' not in payload and payload['product_reference']['asset_id']=='seed@1'
    assert not d['refinement']['user_accepted']
    count=len(model.calls);assert build_collection(a.store,j,p,model)==d and len(model.calls)==count


def test_role_recheck_corrects_unmanned_product_and_flags_source_fragment(prepared):
    a,j,p=prepared;meta=Path(p['asset']).with_suffix('.source.json');source=json.loads(meta.read_text())
    asset=source['gallery'][8];path=Path(asset['path'])
    Image.new('RGB',(750,20),'gray').save(path);asset.update(width=750,height=20,sha256=file_hash(path));write_json(meta,source)
    ordinary=Model();seen=[]
    def model(key,task,payload):
        result=ordinary(key,task,payload)
        if task=='observe_collection' and payload.get('quality_focus'):
            seen.extend(f['asset_id'] for f in payload['frames'])
            for row in result['frames']:
                if row['asset_id']=='seed@5':row.update(role='flatlay',evidence='MOCK: no person, suspended garment')
                if row['asset_id']=='seed@9':row.update(role='other',uncertain=['MOCK: possible continuation of preceding image'])
        return result
    design=build_collection(a.store,j,p,model);frames={f['asset_id']:f for f in design['frames']}
    assert frames['seed@5']['role']=='flatlay' and frames['seed@9']['role']=='unknown'
    assert not frames['seed@9']['colors']
    assert {'seed@8','seed@9','seed@10'}<=set(seen)
    assert any('极窄' in u for u in frames['seed@9']['uncertain'])
    assert design['counts']['display_occurrences']==11 and design['counts']['planned_outputs'] is None
    assert any(r['asset_id']=='seed@9' for r in design['unresolved_relations'])
    assert design['refinement']['role_review_version']==2
    before=len(ordinary.calls);assert build_collection(a.store,j,p,model)==design and len(ordinary.calls)==before


def test_legacy_completed_color_pass_upgrades_roles_without_repeating_color_calls(prepared):
    a,j,p=prepared;model=Model();old=build_collection(a.store,j,p,model)
    old['refinement'].pop('role_review_version');old['sha256']=digest({k:v for k,v in old.items() if k!='sha256'})
    key=old['snapshot_sha256'];receipt=a.store.get(j,'collection_refinements',key)
    receipt.update(result_sha256=old['sha256'],refinement=old['refinement'])
    a.store.put(j,'collection_designs',key,old);a.store.put(j,'collection_refinements',key,receipt)
    tasks=[]
    def upgrade(key,task,payload):
        tasks.append(task)
        assert task!='observe_palette','Verified colors must not be paid again for a role-only upgrade'
        return model(key,task,payload)
    new=build_collection(a.store,j,p,upgrade,analysis_id='role-upgrade',parent_design=old)
    assert 'observe_collection' in tasks and new['refinement']['role_review_version']==2
    assert new['palette']==old['palette']
    assert new['variant_relationships']==old['variant_relationships']


def test_complete_role_receipt_recovers_layout_without_new_image_calls(prepared):
    a,j,p=prepared;model=Model();old=build_collection(a.store,j,p,model)
    old['refinement']['role_review_version']=1
    old['frames'][4]['arrangement']='Stale layout from before the independent role review'
    old['sha256']=digest({k:v for k,v in old.items() if k!='sha256'})
    key=old['snapshot_sha256'];receipt=a.store.get(j,'collection_refinements',key)
    receipt.update(result_sha256=old['sha256'],refinement=old['refinement'])
    a.store.put(j,'collection_designs',key,old);a.store.put(j,'collection_refinements',key,receipt)
    tasks=[]
    def recovery(key,task,payload):
        tasks.append(task)
        assert task=='organize_collection','Paid visual receipts must be reused'
        return model(key,task,payload)
    new=build_collection(a.store,j,p,recovery,analysis_id='role-layout-recovery',parent_design=old)
    assert new['frames'][4]['arrangement']=='' and tasks==['organize_collection']
    assert new['refinement']['role_review_version']==2 and new['palette']==old['palette']


def test_model_display_group_keeps_closeup_insert_and_later_color(prepared):
    from visual_style_agent.collection_design import compile_variant_relationships
    a,j,p=prepared;design=build_collection(a.store,j,p,Model());frames={f['asset_id']:f for f in design['frames']}
    frames['seed@6'].update(role='detail',colors=frames['seed@5']['colors'])
    relation=compile_variant_relationships(design)
    assert relation['model_zone']['end_asset_id']=='seed@7'
    assert relation['model_zone_insets']==['seed@6']
    assert relation['model_files_by_variant'][frames['seed@5']['colors'][0]]==['seed@5','seed@6']
    assert relation['model_files_by_variant'][NAMES[2]]==['seed@7']
    assert relation['representative_details'][0]['asset_ids']==['seed@8','seed@9']
    legacy=copy.deepcopy(design);legacy.pop('variant_relationship_version')
    assert compile_variant_relationships(legacy)['model_zone']['end_asset_id']=='seed@5'
    frames['seed@6']['colors']=[]
    assert 'model_zone_insets' not in compile_variant_relationships(design)


@pytest.mark.parametrize('phase',['palette','photos','structure'])
def test_interruption_resumes_completed_batches_without_repeating_requests(prepared,phase):
    a,j,p=prepared;model=Model(fail=phase)
    with pytest.raises(NeedsInput):build_collection(a.store,j,p,model)
    assert a.store.records(j,'collection_refinement_progress')[0]['state']=='waiting_input'
    before=[x for x in model.calls[:-1]]
    d=build_collection(a.store,j,p,model)
    for key,_,_,_ in before:assert sum(k==key for k,_,_,_ in model.calls)==1
    assert d['refinement']['state']=='completed' and verify_refinement(a.store,j,d)==d


@pytest.mark.parametrize('change',['source','preview','result','step'])
def test_changed_pixels_or_receipts_cannot_replay_as_a_completed_blueprint(prepared,change):
    a,j,p=prepared;model=Model();d=build_collection(a.store,j,p,model)
    if change=='source':Path(p['asset']).write_bytes(b'changed')
    elif change=='result':
        d['variants']=['invented'];a.store.put(j,'collection_designs',d['snapshot_sha256'],d)
    else:
        key=d['refinement']['step_keys'][0];saved=a.store.get(j,'collection_refinement_steps',key)
        if change=='preview':Path(saved['payload']['source_previews'][0]['path']).write_bytes(b'changed')
        else:saved['result']['uncertain'].append('tampered');a.store.put(j,'collection_refinement_steps',key,saved)
    count=len(model.calls)
    with pytest.raises(AgentError):build_collection(a.store,j,p,model)
    assert len(model.calls)==count


def test_no_readable_card_and_ambiguous_photos_remain_unknown(prepared):
    a,j,p=prepared;d=build_collection(a.store,j,p,Model(no_cards=True))
    # A fallback candidate is reviewed, but cannot assert a card if the model finds none.
    assert d['refinement']['state']=='completed'
    assert d['status']=='needs_review'
    assert d['variants']==[] and not d['variant_relationships']['model_files_by_variant']


def test_uncertain_detail_and_mixed_advert_do_not_keep_old_guessed_colours(prepared):
    a,j,p=prepared;d=build_collection(a.store,j,p,Model(unknown=True,mixed=True));by={f['asset_id']:f for f in d['frames']}
    assert by['seed@9']['colors']==[] and by['seed@9']['uncertain']
    assert by['seed@1']['colors']==[] and by['seed@1']['product_scope']=='unknown'
    block=d['variant_relationships']['representative_details'][0]
    assert block['file_count']==2 and block['unconfirmed_color_assets']==['seed@9']


def test_more_than_four_card_sources_are_split_without_dropping_colours(prepared):
    a,j,p=prepared;names=['粉A','粉B','黑色|100','黑色|200','灰色','米白色'];calls=[]
    def model(key,task,payload):
        calls.append((task,payload))
        if task=='observe_collection':
            result=collection_response(payload)
            for f in result['frames']:
                n=int(f['asset_id'].rsplit('@',1)[1])
                if 2<=n<=7:f.update(role='information',is_color_card=True,colors=[names[n-2]],multiple_variants=False,product_scope='target_product')
                elif n in {1,8,9}:f['colors']=[names[-1]]
            return result
        if task=='organize_collection':return structure_response(payload)
        frames=[];groups=[]
        visible={names[int(f['asset_id'].rsplit('@',1)[1])-2] for f in payload['frames'] if 2<=int(f['asset_id'].rsplit('@',1)[1])<=7}
        for f in payload['frames']:
            n=int(f['asset_id'].rsplit('@',1)[1]);card=2<=n<=7
            colors=[names[n-2]] if card else []
            frames.append({'asset_id':f['asset_id'],'is_color_card':card,'belongs_to_target':'yes','colors':colors,
                'matched_variants':[] if card or names[-1] not in visible else [names[-1]],
                'arrangement':'MOCK fixture','evidence':'MOCK fixture','uncertain':[]})
            for c in colors:groups.append({'color':c,'aliases':[c],'color_card_asset_ids':[f['asset_id']],'reason':'MOCK fixture'})
        return {'is_mock':True,'frames':frames,'variants':groups,'uncertain':[]}
    d=build_collection(a.store,j,p,model)
    assert d['variants']==names and len(d['palette']['variants'])==6
    assert all(len(p['frames'])<=8 for task,p in calls if task=='observe_palette')
    assert next(f for f in d['frames'] if f['asset_id']=='seed@9')['colors']==[names[-1]]


def test_one_model_file_without_a_named_heading_does_not_require_a_two_file_quota(prepared):
    a,j,p=prepared;original=Model()
    def model(key,task,payload):
        result=original(key,task,payload)
        if task=='observe_collection':
            for f in result['frames']:
                if f['asset_id'] in {'seed@6','seed@7'}:f.update(role='information',colors=[])
                if f['asset_id']=='seed@4':f['evidence']='MOCK plain separator'
        return result
    d=build_collection(a.store,j,p,model)
    assert d['variant_relationships']['model_files_by_variant'][NAMES[0]]==['seed@5']


def test_explicit_pixel_recheck_can_correct_a_false_first_pass_single_colour_flag(prepared):
    a,j,p=prepared;original=Model()
    def model(key,task,payload):
        result=original(key,task,payload)
        if task=='observe_palette':
            for f in result['frames']:
                if f['asset_id']=='seed@1':f.update(matched_variants=NAMES[:2],arrangement='左鲑鱼粉、右水桃粉')
        return result
    d=build_collection(a.store,j,p,model)
    assert next(f for f in d['multi_color_frames'] if f['asset_id']=='seed@1')['colors']==NAMES[:2]


def test_cancel_before_completion_keeps_paid_steps_without_publishing_a_finished_result(prepared):
    a,j,p=prepared;model=Model()
    def cancel(key,task,payload):
        value=model(key,task,payload)
        if task=='organize_collection':a.store.request_cancel(j)
        return value
    with pytest.raises(Cancelled):build_collection(a.store,j,p,cancel)
    assert a.store.records(j,'collection_refinement_steps')
    assert not a.store.records(j,'collection_refinements')


def test_new_default_and_legacy_frozen_configuration_are_distinct(prepared,monkeypatch):
    a,j,p=prepared;assert AgentConfig().collection_design_version==2
    assert a.store.job(j)['config']['collection_design_version']==2
    old=Agent(a.root.parent/'legacy')
    try:
        ident=old.create(AgentConfig(collection_design_version=None));assert old.store.job(ident)['config']['collection_design_version'] is None
    finally:old.close()
    real=p|{'is_mock':False,'asset':str(Path(p['asset']).parent/'missing.png')}
    with pytest.raises(NeedsInput,match='完整图册'):analyze_collection(a.store,j,real,Model())
    assert analyze_collection(a.store,j,real,Model(),version=None) is None


def test_incomplete_real_album_pauses_before_any_model_call(prepared):
    import json
    a,j,p=prepared;path=Path(p['asset']).with_suffix('.source.json')
    data=json.loads(path.read_text());data['missing_modules']=['detail_images'];write_json(path,data)
    model=Model()
    with pytest.raises(NeedsInput,match='全册采集尚不完整'):analyze_collection(a.store,j,p|{'is_mock':False},model)
    assert model.calls==[]


def test_queue_deserialization_and_materialization_do_not_upgrade_missing_legacy_field(tmp_path):
    import json
    from visual_style_agent.scheduler import Scheduler
    from visual_style_agent.worker import Worker
    from visual_style_agent.storage import canonical
    queue=Scheduler(tmp_path/'queue');worker=Worker(queue.store.root);agent=Agent(queue.store.root)
    try:
        batch=queue.intake.submit({'items':['mock://catalog/A/footwear/a']})
        ident=queue.batch(batch)['runs'][0]['id'];assert queue.run(ident)['config']['collection_design_version']==2
        row=queue.store.db.execute('SELECT config FROM runs WHERE id=?',(ident,)).fetchone()
        config=json.loads(row['config']);config.pop('collection_design_version')
        with queue.store.db:queue.store.db.execute('UPDATE runs SET config=? WHERE id=?',(canonical(config),ident))
        run=queue.run(ident);assert run['config']['collection_design_version'] is None
        run=queue.claim(worker.owner);assert run['config']['collection_design_version'] is None
        worker.materialize(agent,run)
        assert agent.store.job(ident)['config']['collection_design_version'] is None
        raw=queue.store.db.execute('SELECT config FROM runs WHERE id=?',(ident,)).fetchone()['config']
        assert 'collection_design_version' not in json.loads(raw)
    finally:agent.close();worker.close();queue.close()


@pytest.mark.parametrize('version',['default',None,'missing'])
def test_new_learning_workflow_builds_all_reference_blueprints_before_skill_review(tmp_path,monkeypatch,version):
    from visual_style_agent.adapters import MockPlatform
    original_collect=MockPlatform.collect;original_run=PiRuntime.run;model=Model()
    def collect(self,identity):return full_album(original_collect(self,identity))
    def run(self,key,task,payload):
        if task in {'observe_collection','observe_palette','organize_collection'}:return model(key,task,payload)
        return original_run(self,key,task,payload)
    monkeypatch.setattr(MockPlatform,'collect',collect);monkeypatch.setattr(PiRuntime,'run',run)
    agent=Agent(tmp_path/'data')
    try:
        options={} if version=='default' else {'collection_design_version':None}
        j=agent.create(AgentConfig(reference_count=1,learning_only=True,learning_images=True,limits={'image_calls':0},**options))
        if version=='missing':
            from visual_style_agent.storage import canonical
            config=agent.store.job(j)['config'];config.pop('collection_design_version')
            with agent.store.db:agent.store.db.execute('UPDATE jobs SET config=? WHERE id=?',(canonical(config),j))
        result=agent.run(j);assert result['reason']=='learning_review'
        designs=agent.store.records(j,'collection_designs');assert len(designs)==(2 if version=='default' else 0)
        assert len(result['collection_designs'])==len(designs)
        assert all(d['refinement']['state']=='completed' and d['variants']==NAMES for d in designs)
        assert agent.store.records(j,'skill_artifacts')
        count=len(model.calls);agent.run(j);assert len(model.calls)==count
    finally:agent.close()


def test_similar_colour_contrast_corrects_initial_match_without_imposing_a_photo_quota(prepared):
    a,j,p=prepared;original=Model();contrast=[]
    def model(key,task,payload):
        result=original(key,task,payload)
        if task=='observe_palette':
            if payload.get('source_crops'):contrast.append(payload)
            for f in result['frames']:
                if f['asset_id'] in {'seed@5','seed@6'}:
                    f['matched_variants']=[NAMES[0] if payload.get('source_crops') and f['asset_id']=='seed@5' else NAMES[1]]
        return result
    d=build_collection(a.store,j,p,model)
    assert contrast and d['variant_relationships']['model_files_by_variant'][NAMES[0]]==['seed@5']
    assert d['variant_relationships']['model_files_by_variant'][NAMES[1]]==['seed@6']
    assert d['counts']['unique_files']==10 and all('expected_counts' not in x for x in contrast)


def test_named_recheck_keeps_active_blueprint_and_recovers_without_model_calls(prepared):
    a,j,p=prepared;model=Model();base=build_collection(a.store,j,p,model);n=len(model.calls)
    child=build_collection(a.store,j,p,model,analysis_id='recheck1',parent_design=base)
    assert len(model.calls)==n and child['refinement']['source_design_sha256']==base['sha256']
    assert a.store.get(j,'collection_designs',base['snapshot_sha256'])==base
    assert build_collection(a.store,j,p,model,analysis_id='recheck1',parent_design=base)==child
    assert len(model.calls)==n


@pytest.mark.parametrize('change',[None,'source','crop'])
def test_detail_views_bind_original_source_without_becoming_new_album_files(prepared,tmp_path,change):
    from visual_style_agent.collection_design import visual_batch
    from visual_style_agent.adapters import Tools
    a,j,p=prepared;snapshot=freeze_collection(p)
    payload=visual_batch(snapshot,[snapshot['assets'][1]],tmp_path/'details',detail_asset_ids=['seed@2'])
    assert payload['source_crops']
    if change=='source':payload['source_crops'][0]['source_path']=p['asset']
    if change=='crop':payload['source_crops'][0]['crop']=[0,0,9999,9999]
    config=AgentConfig();pi=PiRuntime(a.store,j,config,a.project,Tools(a.store,j,config))
    try:
        if change:
            with pytest.raises(AgentError):pi.image_inputs('observe_palette',payload)
        else:
            images,resources=pi.image_inputs('observe_palette',payload)
            assert len(images)==len(resources)>len(payload['frames'])==1
            assert {r['asset_id'] for r in resources if r['role']=='collection_source_detail'}=={'seed@2'}
            assert snapshot['assets'][1]['sha256']==payload['source_crops'][0]['source_sha256']
    finally:pi.close()
