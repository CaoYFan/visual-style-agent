from copy import deepcopy
import json
from pathlib import Path

import pytest
from PIL import Image

from visual_style_agent.adapters import MockPlatform,Tools
from visual_style_agent.domain import AgentConfig,AgentError,NeedsInput
from visual_style_agent.engine import Agent
from visual_style_agent.learning_inputs import prepare_inputs,validate_inputs
from visual_style_agent.pi_runtime import PiRuntime
from visual_style_agent.reference_selection import collected_catalog,draft_review,export_review,selection_patch
from visual_style_agent.skills import load_skill
from visual_style_agent.storage import canonical,file_hash,write_json
from test_v4_learning import collection


@pytest.fixture
def references(tmp_path):
    root=tmp_path/'assets';platform=MockPlatform(root);products=[]
    for ident in ('seed','ref01'):
        product=platform.collect(ident);collection(product)
        source_path=Path(product['asset']).with_suffix('.source.json');source=json.loads(source_path.read_text())
        path=root/f'{ident}-extra.png';Image.new('RGB',(200,300),'purple' if ident=='seed' else 'green').save(path)
        source['gallery'].append({'role':'detail','path':str(path),'sha256':file_hash(path),'source_url':'https://images.example/extra/'+ident})
        write_json(source_path,source);products.append(product)
    manifest=root/'reference-set.json';write_json(manifest,{'status':'collected','products':products})
    catalog=collected_catalog(manifest);review=draft_review(catalog)
    for product in review['products']:
        for row in product['images']:
            n=row['source_order']
            row.update(use='exclude' if n in (5,7) else 'selected',design_role='platform_notice' if n==5 else 'information' if n==8 else 'hero' if n==1 else 'worn',
                substyle='snow' if n<4 else 'studio',dimensions=['composition','typography'],reason='OFFLINE annotation fixture, not visual judgment')
    patch,summary=selection_patch(catalog,review)
    assert summary['ready'] and summary['selected_images']==12
    return manifest,catalog,review,patch,products


def test_draft_cannot_silently_fall_back_to_spread_or_claim_ready(references,tmp_path):
    manifest,catalog,_,_,_=references
    patch,summary=selection_patch(catalog,draft_review(catalog))
    assert patch is None and not summary['ready'] and summary['reviewed_images']==0
    result=export_review(manifest,tmp_path/'draft')
    assert not result['ready'] and result['config_patch'] is None
    assert not (tmp_path/'draft/selection.config.json').exists()


@pytest.mark.parametrize('change', ['missing','order','hash','collection','manifest','notice','care','blank','dimension','duplicate'])
def test_review_rejects_forged_identity_unusable_sources_and_unknown_design(references,change):
    _,catalog,review,_,_=references;bad=deepcopy(review)
    row=bad['products'][0]['images'][0]
    if change=='missing':bad['products'][0]['images'].pop()
    if change=='order':row['source_order']=2
    if change=='hash':row['source_sha256']='a'*64
    if change=='collection':bad['products'][0]['collection_sha256']='a'*64
    if change=='manifest':bad['manifest_sha256']='a'*64
    if change=='notice':bad['products'][0]['images'][4]['use']='selected'
    if change=='care':row['design_role']='care'
    if change=='blank':row['reason']=' '
    if change=='dimension':row['dimensions']=['invented']
    if change=='duplicate':row['dimensions']=['composition']*2
    with pytest.raises(AgentError):selection_patch(catalog,bad)


def test_shared_image_cannot_inflate_independent_product_evidence(references):
    _,catalog,review,_,_=references
    catalog=deepcopy(catalog);review=deepcopy(review)
    catalog['products'][1]['images'][1]['source_sha256']=catalog['products'][0]['images'][1]['source_sha256']
    review['products'][1]['images'][1]['source_sha256']=catalog['products'][0]['images'][1]['source_sha256']
    with pytest.raises(AgentError,match='across products'):selection_patch(catalog,review)


@pytest.mark.parametrize('change',['bytes','outside'])
def test_catalog_revalidates_all_candidate_files_before_presenting_them(references,tmp_path,change):
    manifest,_,_,_,products=references
    path=Path(products[0]['asset']).with_suffix('.source.json');source=json.loads(path.read_text())
    if change=='bytes':Path(source['gallery'][-1]['path']).write_bytes(b'changed')
    else:
        outside=tmp_path/'outside.png';Image.new('RGB',(20,20),'white').save(outside)
        source['gallery'][-1].update(path=str(outside),sha256=file_hash(outside));write_json(path,source)
    with pytest.raises(AgentError,match='changed or escaped'):collected_catalog(manifest)


def test_reviewed_learning_uses_six_full_sources_and_freezes_review(references,tmp_path):
    _,_,_,patch,products=references;a=Agent(tmp_path/'data')
    try:
        config=AgentConfig.model_validate(patch);job=a.create(config)
        selected,root=prepare_inputs(a.store,job,products[0])
        assert selected['version']==2 and selected['selection_version']==4
        assert [r['source_order'] for r in selected['images']]==[1,2,3,4,6,8]
        assert selected['images'][-1]['role']=='detail' and selected['selection_review']['images'][-1]['design_role']=='information'
        assert prepare_inputs(a.store,job,products[0])[0]==selected
        runtime=PiRuntime(a.store,job,config,a.project,Tools(a.store,job,config))
        images,resources=runtime.image_inputs('observe',{'product':products[0]})
        assert len(images)>=6 and sum(r['view']=='full' for r in resources)==6
        assert {r['source_sha256'] for r in resources}=={r['source_sha256'] for r in selected['images']}
        changed=deepcopy(selected);changed['selection_review']['images'][-1]['source_sha256']='b'*64
        with pytest.raises(AgentError,match='differs'):validate_inputs(changed,lambda name:(root/name).read_bytes())
        frozen=a.store.job(job)['config'];frozen['learning_selection_reviews']['seed']['images'][1]['reason']='New choice'
        a.store.db.execute('UPDATE jobs SET config=? WHERE id=?',(canonical(frozen),job))
        with pytest.raises(AgentError,match='Frozen reference review changed'):prepare_inputs(a.store,job,products[0])
    finally:a.close()


def test_missing_review_pauses_before_learning_and_does_not_fallback(references,tmp_path):
    _,_,_,patch,products=references;patch=deepcopy(patch);patch['learning_selection_reviews'].pop('ref01')
    a=Agent(tmp_path/'data')
    try:
        job=a.create(AgentConfig.model_validate(patch))
        with pytest.raises(NeedsInput) as error:prepare_inputs(a.store,job,products[1])
        assert error.value.reason=='reference_selection'
        assert a.store.records(job,'visual_inputs')==[]
    finally:a.close()


def test_review_selection_round_trips_in_skill_without_original_catalog(references,tmp_path,monkeypatch):
    _,_,_,patch,products=references
    by_id={p['id']:p for p in products}
    monkeypatch.setattr(MockPlatform,'collect',lambda self,ident:deepcopy(by_id[ident]))
    a=Agent(tmp_path/'data')
    try:
        config=AgentConfig.model_validate(patch|{'learning_only':True,'limits':{'image_calls':0},'reference_count':1,'max_learning_products':2})
        job=a.create(config);result=a.run(job)
        assert result['status']=='waiting_input' and result['reason']=='learning_review'
        artifact=a.store.records(job,'skill_artifacts')[-1]
        loaded=load_skill(artifact, tmp_path/'portable')
        for p in products:
            receipt=loaded['learning_evidence']['visual_inputs'][p['id']]
            assert len(receipt['images'])==6 and receipt['selection_review']==patch['learning_selection_reviews'][p['id']]
        from visual_style_agent.service import Service
        service=Service(a.root)
        try:
            api=service.learning_inputs(job)
            assert api['selected_images']==12 and not api['whole_album_analyzed']
            assert next(r for r in api['items'] if r['product_id']=='seed')['selection_review']==patch['learning_selection_reviews']['seed']
            assert str(tmp_path) not in canonical(api)
        finally:service.close()
        for path in (tmp_path/'assets').glob('*'):path.unlink()
        assert load_skill(artifact)['learning_evidence']['visual_inputs']['seed']['version']==2
    finally:a.close()


def test_export_is_local_immutable_and_escapes_untrusted_text(references,tmp_path):
    manifest,_,review,_,_=references
    review['products'][0]['images'][0]['reason']='</script><script>window.injection=true</script>'
    path=tmp_path/'annotations.json';write_json(path,review)
    result=export_review(manifest,tmp_path/'review',path)
    assert result['ready'] and result['model_requests']==result['platform_requests']==0
    page=Path(result['page']).read_text()
    assert '</script><script>window.injection' not in page and '\\u003c/script>' in page
    assert len(list((tmp_path/'review/previews').glob('*.jpg')))==14
    assert AgentConfig.model_validate(json.loads(Path(result['config_patch']).read_text())).learning_selection=='reviewed'
    with pytest.raises(AgentError,match='new revision'):export_review(manifest,tmp_path/'review',path)


def test_browser_filters_edits_downloads_and_handles_mobile_without_network(references,tmp_path):
    from playwright.sync_api import sync_playwright,expect
    manifest,_,review,_,_=references
    path=tmp_path/'annotations.json';write_json(path,review)
    result=export_review(manifest,tmp_path/'review',path)
    with sync_playwright() as playwright:
        browser=playwright.chromium.launch(channel='chrome',headless=True)
        page=browser.new_page();errors=[];requests=[]
        page.on('pageerror',lambda error:errors.append(str(error)))
        page.on('request',lambda request:requests.append(request.url))
        page.goto(Path(result['page']).as_uri())
        expect(page.locator('.card')).to_have_count(12)
        page.locator('#product-filter').select_option('seed');expect(page.locator('.card')).to_have_count(6)
        page.locator('#use-filter').select_option('all');expect(page.locator('.card')).to_have_count(8)
        page.locator('.card').first.get_by_label('素材用途').select_option('reserve')
        expect(page.locator('#selected-count')).to_have_text('11')
        with page.expect_download() as download:page.get_by_role('button',name='下载当前筛选记录').click()
        downloaded=tmp_path/'edited.json';download.value.save_as(downloaded)
        assert json.loads(downloaded.read_text())['products'][0]['images'][0]['use']=='reserve'
        for width in (1440,390):
            page.set_viewport_size({'width':width,'height':900})
            assert page.evaluate('document.documentElement.scrollWidth<=innerWidth')
        assert not errors and all(url.startswith('file:') for url in requests)
        browser.close()


def test_cli_curation_does_not_create_an_execution_or_touch_active_config(references,tmp_path,capsys):
    from visual_style_agent.cli import main
    manifest,_,review,_,_=references
    path=tmp_path/'annotations.json';write_json(path,review);data=tmp_path/'unused-data'
    assert main(['--data-dir',str(data),'reference-review','--manifest',str(manifest),'--review',str(path),'--output',str(tmp_path/'cli-review')])==0
    result=json.loads(capsys.readouterr().out)
    assert result['ready'] and result['selected_images']==12 and not data.exists()
    assert main(['reference-review','--manifest',str(manifest),'--review',str(path),'--output',str(tmp_path/'cli-review')])==2
