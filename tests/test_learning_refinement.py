"""Incremental learning and portable whole-album skills; all generation is synthetic."""
import copy
import json
import subprocess
import zipfile
from pathlib import Path

import pytest

from visual_style_agent.domain import AgentConfig,AgentError,NeedsInput
from visual_style_agent.engine import Agent
from visual_style_agent.pi_runtime import PiRuntime
from visual_style_agent.skills import load_skill
from visual_style_agent.learning_refinement import apply_delta,normalize_delta_evidence
from visual_style_agent.storage import file_hash
from test_collection_refinement import full_album,Model


@pytest.fixture
def learned(tmp_path,monkeypatch):
    from visual_style_agent.adapters import MockPlatform
    collect=MockPlatform.collect;run=PiRuntime.run;albums=Model();captured=[];refreshes=[]
    monkeypatch.setattr(MockPlatform,'collect',lambda self,ident:full_album(collect(self,ident)))
    def model(self,key,task,payload):
        if task in {'observe_collection','observe_palette','organize_collection'}:return albums(key,task,payload)
        if task=='refine_style':
            captured.append(copy.deepcopy(payload));rule=copy.deepcopy(payload['style']['rules'][0]);rule['instruction']='Changed fixture rule '+str(len(captured))
            return {'is_mock':True,'upsert_rules':[rule],'remove_rules':[],'rationale':'MOCK explicit feedback fixture'}
        result=run(self,key,task,payload)
        if task=='observe' and payload.get('feedback'):
            result=copy.deepcopy(result);result['facts'][0]='LATEST REFRESH '+payload['feedback'];refreshes.append(result['product_id'])
        return result
    monkeypatch.setattr(PiRuntime,'run',model)
    a=Agent(tmp_path/'data')
    j=a.create(AgentConfig(learning_only=True,learning_images=True,reference_count=1,
        max_learning_products=5,limits={'image_calls':0}))
    r=a.run(j);assert r['reason']=='learning_review'
    yield a,j,r,captured,refreshes
    a.close()


def test_three_versions_keep_latest_observations_unchanged_rules_and_blueprint_resources(learned,tmp_path):
    a,j,r,captured,refreshes=learned;first=r['waiting']['artifact'];base=load_skill(first)
    r=a.refine_learning(j,first['sha256'],'refresh lighting',True);assert r['reason']=='learning_review'
    second=r['waiting']['artifact'];middle=load_skill(second)
    r=a.refine_learning(j,second['sha256'],'adjust layout only');assert r['reason']=='learning_review'
    third=r['waiting']['artifact'];latest=load_skill(third)
    assert len(refreshes)==2 and len(captured)==2
    assert [o['facts'] for o in captured[0]['observations']]==[o['facts'] for o in captured[1]['observations']]
    assert captured[1]['style']['rules'][0]['instruction']=='Changed fixture rule 1'
    assert latest['style']['rules'][1:]==base['style']['rules'][1:]
    assert len(latest['collections']['products'])==2
    assert len(latest['learning_evidence']['revisions'])==2
    assert latest['learning_evidence']['revisions'][-1]['lineage']['parent_artifact_sha256']==second['sha256']
    assert load_skill(first)['style']==base['style'] and load_skill(second)['style']==middle['style']
    count=a.store.counters(j);a.run(j);assert a.store.counters(j)==count


def test_exported_blueprint_resources_are_portable(learned,tmp_path):
    a,_,_,_,_=learned
    # A compiled learning task binds authored recipes to measured scene templates.
    portable_agent=Agent(tmp_path/'compiled')
    try:
        job=portable_agent.create(AgentConfig(learning_only=True,learning_images=True,learning_compilation_version=1,
            reference_count=1,max_learning_products=5,limits={'image_calls':0}))
        result=portable_agent.run(job)
        assert result['reason']=='learning_review'
        export=portable_agent.store.records(job,'codex_skill_exports')[0]
    finally:portable_agent.close()
    portable=tmp_path/'portable'
    with zipfile.ZipFile(export['archive']) as z:z.extractall(portable)
    root=portable/'visual-style';contract=json.loads((root/'references/task-contract.json').read_text())
    assert contract['confirm_complete_image_list_before_generation'] and 'target_colors' in contract['required_inputs']
    script=root/'scripts/select_collection.py'
    chosen=subprocess.run(['python3',str(script),'--id','seed'],cwd=tmp_path,capture_output=True,text=True,check=True)
    row=json.loads(chosen.stdout)['blueprint'];assert row['design']['counts']['unique_files']==10
    assert str(a.root) not in (root/'references/collections.json').read_text()
    image=root/row['assets'][0]['resource'];image.write_bytes(b'changed')
    assert subprocess.run(['python3',str(script),'--id','seed'],cwd=tmp_path,capture_output=True).returncode!=0


def test_accepted_version_can_be_refined_without_reaccepting_or_resetting_budget(learned):
    a,j,r,captured,_=learned;w=r['waiting'];first=w['artifact']
    a.decide_learning(j,w['review_id'],{'action':'approve','hash':w['hash']})
    assert a.store.job(j)['status']=='completed'
    before=a.store.counters(j).copy();r=a.refine_learning(j,first['sha256'],'more restrained labels')
    assert r['reason']=='learning_review' and r['waiting']['artifact']['revision']==2
    assert a.store.get(j,'accepted_learning',first['sha256'])
    assert not a.store.get(j,'accepted_learning',r['waiting']['artifact']['sha256'])
    assert a.store.counters(j)['model_requests']>=before['model_requests']
    assert a.store.job(j)['config']['total_token_limit']==1_000_000
    n=len(captured);a.refine_learning(j,first['sha256'],'more restrained labels');assert len(captured)==n


def test_new_reference_extends_evidence_and_preserves_parent_style_after_interruption(learned,monkeypatch):
    a,j,r,captured,_=learned;parent=r['waiting']['artifact'];original=PiRuntime.run;stop=[True]
    def pause(self,key,task,payload):
        if task=='refine_style' and stop[0]:stop[0]=False;raise NeedsInput('model_budget_exceeded','Offline interruption fixture')
        return original(self,key,task,payload)
    monkeypatch.setattr(PiRuntime,'run',pause)
    r=a.refine_learning(j,parent['sha256'],'add another style reference',new_references=['ref02'])
    assert r['reason']=='model_budget_exceeded'
    r=a.refine_learning(j,parent['sha256'],'add another style reference',new_references=['ref02'])
    assert r['reason']=='learning_review'
    latest=load_skill(r['waiting']['artifact']);assert len(latest['reference_index'])==3
    assert len(latest['collections']['products'])==3
    assert len(a.store.rounds(j))==2
    assert latest['learning_evidence']['revisions'][-1]['lineage']['added_products']==['ref02']
    assert latest['style']['rules'][1:]==load_skill(parent)['style']['rules'][1:]


@pytest.mark.parametrize('fault',['unknown_delete','conflict','unknown_evidence'])
def test_patch_rejects_invented_or_conflicting_rule_changes(learned,fault):
    a,j,r,_,_=learned;loaded=load_skill(r['waiting']['artifact']);parent=loaded['style'];rule=copy.deepcopy(parent['rules'][0])
    delta={'is_mock':True,'upsert_rules':[],'remove_rules':[],'rationale':'fixture'}
    if fault=='unknown_delete':delta['remove_rules']=[{'id':'missing','reason':'fixture','evidence':parent['support_products']}]
    if fault=='conflict':delta.update(upsert_rules=[rule],remove_rules=[{'id':rule['id'],'reason':'fixture','evidence':parent['support_products']}])
    if fault=='unknown_evidence':rule['evidence']=['invented'];delta['upsert_rules']=[rule]
    with pytest.raises(AgentError):apply_delta(parent,delta,loaded['reference_index'])


def test_reference_round_retains_previous_product_rules_and_evidence():
    from visual_style_agent.learning_refinement import apply_reference_delta

    rule={'id':'sock-layout','layer':'brand_visual','dimension':'layout','instruction':'Keep sock framing conditional',
          'evidence':['socks'],'type':'visual_style','scope':'product_specific'}
    parent={'rules':[rule],'support_products':['socks'],'validation_status':'unvalidated','is_mock':False,
            'missing_dimensions':['product','lighting','outfit','detail'],'missing_layers':['category','task_recipe']}
    products=[{'id':'socks'},{'id':'pants'}]
    comparison={'product_id':'pants','supported':[]}
    delta={'is_mock':False,'upsert_rules':[rule|{'id':'pants-layout','evidence':['pants']}],
           'remove_rules':[{'id':'sock-layout','reason':'A different category','evidence':['pants']}],
           'rationale':'Separate sock and pants layouts'}
    style,changes=apply_reference_delta(parent,delta,products,comparison)
    assert [r['id'] for r in style['rules']]==['sock-layout','pants-layout']
    assert changes['deferred_removals']==['sock-layout']
    with pytest.raises(AgentError,match='retain previously cited products'):
        apply_reference_delta(parent,delta|{'upsert_rules':[rule|{'evidence':['pants']} ]},products,comparison)


def test_stale_base_does_not_start_more_models(learned):
    a,j,r,captured,_=learned
    with pytest.raises(AgentError,match='stale'):a.refine_learning(j,'0'*64,'change labels')
    assert captured==[]


def test_delta_accepts_exact_image_citations_and_recovers_paid_response(learned):
    from visual_style_agent.adapters import Tools
    from visual_style_agent.storage import canonical,digest
    a,j,r,_,_=learned;loaded=load_skill(r['waiting']['artifact']);config=AgentConfig.model_validate(a.store.job(j)['config'])
    designs=a.store.records(j,'collection_designs');design=designs[0];asset=design['frames'][0]['asset_id']
    rule=copy.deepcopy(loaded['style']['rules'][0]);rule['evidence']=[asset,design['product']['id']]
    delta={'is_mock':True,'upsert_rules':[rule],'remove_rules':[],'rationale':'Exact image citation fixture'}
    observations=[{'product_id':p['id']} for p in loaded['reference_index']]
    payload={'style':loaded['style'],'observations':observations,'collections':[{
        'product_id':d['product']['id'],'counts':d['counts'],'variants':d.get('variants',[]),
        'variant_relationships':d.get('variant_relationships')} for d in designs]}
    pi=PiRuntime(a.store,j,config,a.project,Tools(a.store,j,config));key='paid-delta'
    a.store.stage_started(j,key,'same-frozen-input','refine_style')
    with a.store.db:
        a.store.db.execute('INSERT INTO model_calls VALUES(?,?,?,?,?,?,?)',(
            j,'paid-delta-call',key,config.model_id,'settled','{}',canonical({'prompt_tokens':1,'completion_tokens':1})))
    a.store.put(j,'provider_responses','paid-delta-call',{'stage':key,'model':config.model_id,
        'stop_reason':'stop','text':canonical(delta)})
    before=a.store.counters(j)
    assert pi._paid_collection_response(key,payload,'changed-input',config.model_id,'refine_style') is None
    recovered=pi._paid_collection_response(key,payload,'same-frozen-input',config.model_id,'refine_style')
    assert recovered['upsert_rules'][0]['evidence']==[design['product']['id']]
    assert pi.process is None and a.store.counters(j)==before
    assert a.store.get(j,'provider_responses','paid-delta-call')['text']==canonical(delta)
    assert a.store.get(j,'learning_evidence_aliases',digest(delta))['aliases']=={asset:design['product']['id']}
    for invented in [asset+' extra',asset.rsplit('@',1)[0]+'@99999']:
        bad=copy.deepcopy(delta);bad['upsert_rules'][0]['evidence']=[invented]
        normalized,aliases=normalize_delta_evidence(bad,observations,designs)
        assert not aliases
        with pytest.raises(AgentError,match='unknown evidence'):apply_delta(loaded['style'],normalized,loaded['reference_index'])
    changed=copy.deepcopy(payload);changed['collections'][0]['counts']['unique_files']+=1
    with pytest.raises(AgentError,match='unknown evidence'):pi.validate_result('refine_style',delta,changed)


def test_collection_bundle_loads_without_original_dataset_and_rejects_rehashed_wrong_counts(learned,tmp_path):
    import hashlib
    from visual_style_agent.storage import canonical
    a,j,r,_,_=learned;artifact=r['waiting']['artifact'];loaded=load_skill(artifact)
    for p in a.store.records(j,'products'):
        path=Path(p['asset']).with_suffix('.source.json');path.unlink()
    assert load_skill(artifact)['collections']==loaded['collections']
    with zipfile.ZipFile(artifact['archive']) as z:files={n:z.read(n) for n in z.namelist()}
    manifest=json.loads(files['manifest.json']);bundle=json.loads(files['references/collections.json'])
    row=bundle['products'][0];row['design']['counts']['display_occurrences']+=1
    from visual_style_agent.storage import digest
    row['design_sha256']=digest(row['design']);files['references/collections.json']=canonical(bundle).encode()
    manifest['files']['references/collections.json']=hashlib.sha256(files['references/collections.json']).hexdigest()
    files['manifest.json']=canonical(manifest).encode();bad=tmp_path/'wrong-count.skill'
    with zipfile.ZipFile(bad,'w') as z:
        for n,data in files.items():z.writestr(n,data)
    with pytest.raises(AgentError,match='counts'):load_skill({'archive':str(bad),'sha256':file_hash(bad)})


def test_reused_full_album_skill_keeps_portable_blueprints_in_the_next_revision(learned,tmp_path):
    a,j,r,_,_=learned;artifact=r['waiting']['artifact'];parent=load_skill(artifact)
    clone=Agent(tmp_path/'clone')
    try:
        job=clone.create(AgentConfig(learning_only=True,learning_images=True,learning_compilation_version=1,limits={'image_calls':0}),
            skill_archive=artifact['archive'],skill_hash=artifact['sha256'])
        waiting=clone.run(job);assert waiting['reason']=='learning_review'
        new=clone.refine_learning(job,artifact['sha256'],'refine typography only')
        assert new['reason']=='learning_review'
        loaded=load_skill(new['waiting']['artifact'])
        assert loaded['collections']==parent['collections']
        assert loaded['learning_evidence']['revisions'][-1]['lineage']['parent_artifact_sha256']==artifact['sha256']
    finally:clone.close()


def test_queued_accepted_skill_refinement_reuses_the_same_job_and_budget(tmp_path):
    from visual_style_agent.scheduler import Scheduler
    from visual_style_agent.worker import Worker
    queue=Scheduler(tmp_path/'queue');worker=Worker(queue.store.root);agent=Agent(queue.store.root)
    try:
        batch=queue.intake.submit({'items':['mock://catalog/A/footwear/a'],
            'config':{'learning_only':True,'reference_count':1,'limits':{'image_calls':0}}})
        ident=queue.batch(batch)['runs'][0]['id'];first=worker.once();assert first['reason']=='learning_review'
        waiting=agent.summary(ident)['waiting'];base=waiting['artifact']
        agent.decide_learning(ident,waiting['review_id'],{'action':'approve','hash':waiting['hash']})
        assert worker.once()['status']=='completed'
        before=agent.store.counters(ident)['model_requests']
        agent.refine_learning(ident,base['sha256'],'reduce typography density')
        changed=worker.once();assert changed['reason']=='learning_review'
        assert agent.summary(ident)['waiting']['artifact']['revision']==2
        assert agent.store.get(ident,'accepted_learning',base['sha256'])
        assert agent.store.counters(ident)['model_requests']>before
        count=agent.store.counters(ident);agent.refine_learning(ident,base['sha256'],'reduce typography density')
        assert agent.store.counters(ident)==count and queue.run(ident)['status']=='waiting_input'
    finally:agent.close();worker.close();queue.close()
