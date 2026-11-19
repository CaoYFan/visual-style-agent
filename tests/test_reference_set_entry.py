"""The seven-product entry uses recorded fixture pixels, never a live service."""
from pathlib import Path

from PIL import Image
import pytest

from visual_style_agent.adapters import Tools
from visual_style_agent.domain import AgentConfig,AgentError,Limits,NeedsInput
from visual_style_agent.engine import Agent
from visual_style_agent.pi_runtime import PiRuntime
from visual_style_agent.storage import file_hash,write_json
from visual_style_agent.tmall import TmallPlatform

PROJECT=Path(__file__).resolve().parents[1]


def config(tmp_path):
    return AgentConfig(execution='custom',platform_adapter='visual_style_agent.tmall:TmallPlatform',image_adapter='disabled',
        platform_options={'seed_url':'https://detail.tmall.com/item.htm?id=985419170484','session_directory':str(tmp_path/'shared-sessions')},
        learning_only=True,reference_count=6,max_learning_products=7,collect_full_reference_set=True,
        collection_design_version=None,learning_refinement_version=None,presentation_learning_version=None,
        provider_module=str(PROJECT/'services/pi-runner/providers/relay-chat.mjs'),limits=Limits(image_calls=0),total_token_limit=2000000)


def fixture_set(platform,count):
    products=[]
    for i in range(count):
        path=platform.directory/f'{i}.png';path.parent.mkdir(parents=True,exist_ok=True);Image.new('RGB',(40,50),(i*20,40,50)).save(path)
        products.append({'id':'seed' if i==0 else f'p{i}','brand':'Fixture','category':'trousers','series':'fixture',
            'source_url':f'https://detail.tmall.com/item.htm?id={985419170484+i}','asset':str(path),'sha256':file_hash(path),'is_mock':False})
    result={'status':'collected','products':products};write_json(platform.directory/'reference-set.json',result)
    return result


def test_seed_and_six_references_are_frozen_before_first_model_call(tmp_path,monkeypatch):
    events=[]
    def collect(self):events.append('collected-seven');return fixture_set(self,7)
    monkeypatch.setattr(TmallPlatform,'collect_reference_set',collect)
    def model(self,key,task,payload):
        assert events==['collected-seven']
        assert len(self.store.records(self.job,'products'))==7
        raise NeedsInput('fixture_stop','Stop before first remote model request')
    monkeypatch.setattr(PiRuntime,'run',model)
    a=Agent(tmp_path/'data',PROJECT);c=config(tmp_path);j=a.create(c)
    try:
        result=a.run(j)
        assert result['reason']=='fixture_stop' and not result['usage']
        receipt=a.store.get(j,'reference_sets','complete');assert len(receipt['product_ids'])==7
        assert receipt['sha256']==file_hash(Path(receipt['manifest']))
        assert a.store.job(j)['config']['total_token_limit']==2000000
        assert Tools(a.store,j,c).platform.options['session_directory']==str(tmp_path/'shared-sessions')
    finally:a.close()


def test_incomplete_reference_set_does_not_silently_reduce_six_references(tmp_path,monkeypatch):
    monkeypatch.setattr(TmallPlatform,'collect_reference_set',lambda self:fixture_set(self,6))
    def forbidden(*args,**kwargs):raise AssertionError('A partial collection must not reach a model')
    monkeypatch.setattr(PiRuntime,'run',forbidden)
    a=Agent(tmp_path/'data',PROJECT);j=a.create(config(tmp_path))
    try:
        with pytest.raises(AgentError,match='frozen seed plus reference count'):a.run(j)
        assert not a.store.counters(j) and not a.store.get(j,'reference_sets','complete')
    finally:a.close()


def test_access_restriction_retains_target_and_resumes_same_job_without_model_calls(tmp_path,monkeypatch):
    target=tmp_path/'target.png';Image.new('RGB',(40,60),'gray').save(target)
    attempts=[]
    def collect(self):
        attempts.append(1)
        if len(attempts)==1:raise NeedsInput('platform_restricted','Fixture manual verification required')
        return fixture_set(self,7)
    monkeypatch.setattr(TmallPlatform,'collect_reference_set',collect)
    monkeypatch.setattr(PiRuntime,'run',lambda *args,**kwargs:(_ for _ in ()).throw(NeedsInput('fixture_stop','Collection-only fixture')))
    a=Agent(tmp_path/'data',PROJECT);j=a.create(config(tmp_path),target=str(target))
    try:
        before=a.store.job(j)['request'];assert a.run(j)['reason']=='platform_restricted'
        assert a.run(j)['reason']=='fixture_stop' and len(attempts)==2
        assert a.store.job(j)['request']==before and not a.store.counters(j)
    finally:a.close()


def test_trouser_category_requires_title_and_actual_pants_properties():
    from visual_style_agent.tmall_browser import parse_snapshot
    source={'url':'https://detail.tmall.com/item.htm?id=985419170484','product_title':'秋冬阔腿休闲长裤',
        'properties':{'品牌':'Fixture','裤长':'长裤','裤型':'阔腿裤'},'images':[{'url':'https://img.alicdn.com/imgextra/fixture.jpg','role':'main'}]}
    result=parse_snapshot(source['url'],source)
    assert result['category']=='裤装' and result['category_source']=='product_title_and_pants_properties'
    for change in [{'properties':{'品牌':'Fixture'}},{'product_title':'女装裤子配图袜子'},{'product_title':'衬衫阔腿裤两件套'}]:
        with pytest.raises(NeedsInput):parse_snapshot(source['url'],source|change)


def test_sweatshirt_category_uses_observed_sleeve_and_hood_properties():
    from visual_style_agent.tmall_browser import parse_snapshot
    source={'url':'https://detail.tmall.com/item.htm?id=985419170484','product_title':'云柔石肌理针织卫衣2.0连帽衫',
        'properties':{'品牌':'Fixture','袖长类型':'长袖','是否连帽':'是'},
        'images':[{'url':'https://img.alicdn.com/imgextra/fixture.jpg','role':'main'}]}
    result=parse_snapshot(source['url'],source)
    assert result['category']=='卫衣' and result['category_source']=='product_title_and_sweatshirt_properties'
    for change in [{'properties':{'品牌':'Fixture'}},{'product_title':'卫衣长裤两件套'},{'product_title':'冲锋衣'}]:
        with pytest.raises(NeedsInput):parse_snapshot(source['url'],source|change)


def test_same_store_scope_keeps_actual_categories_and_rejects_other_stores():
    from visual_style_agent.tmall_discovery import TmallDiscovery
    from visual_style_agent.domain import ProductUnavailable
    seed={'brand':'Fixture','category':'卫衣'}
    candidate={'brand':'Fixture','category':'裤装','shop':'Fixture旗舰店','shop_url':'https://fixture.tmall.com/','properties':{'货号':'P1'}}
    catalog={'shop':'Fixture旗舰店','shop_aliases':['https://fixture.tmall.com']}
    with pytest.raises(ProductUnavailable):TmallDiscovery.check_scope(candidate,seed,catalog)
    assert TmallDiscovery.check_scope(candidate,seed,catalog,same_category=False)=='p1'
    assert candidate['category']=='裤装'
    for change in [{'brand':'Other'},{'shop_url':'https://other.tmall.com/'},{'shop':'Other旗舰店'}]:
        with pytest.raises(ProductUnavailable):TmallDiscovery.check_scope(candidate|change,seed,catalog,same_category=False)


def test_store_scope_records_missing_category_without_inventing_one():
    from visual_style_agent.tmall_browser import parse_snapshot
    source={'url':'https://detail.tmall.com/item.htm?id=985419170484','product_title':'Fixture商品',
        'properties':{'品牌':'Fixture'},'images':[{'url':'https://img.alicdn.com/imgextra/fixture.jpg','role':'main'}]}
    with pytest.raises(NeedsInput):parse_snapshot(source['url'],source)
    result=parse_snapshot(source['url'],source,allow_unknown_category=True)
    assert result['category']=='unclassified' and result['category_source']=='not_provided_by_page'
    with pytest.raises(NeedsInput):parse_snapshot(source['url'],source|{'properties':{}},allow_unknown_category=True)


def test_seven_store_products_may_have_different_actual_categories(tmp_path,monkeypatch):
    def collect(self):
        result=fixture_set(self,7);result['products'][1]['category']='卫衣';write_json(self.directory/'reference-set.json',result)
        return result
    monkeypatch.setattr(TmallPlatform,'collect_reference_set',collect)
    monkeypatch.setattr(PiRuntime,'run',lambda *args,**kwargs:(_ for _ in ()).throw(NeedsInput('fixture_stop','Collection only')))
    a=Agent(tmp_path/'data',PROJECT);c=config(tmp_path);c.platform_options['discovery_scope']='same_store';j=a.create(c)
    try:
        assert a.run(j)['reason']=='fixture_stop'
        assert {p['category'] for p in a.store.records(j,'products')}=={'trousers','卫衣'}
    finally:a.close()


def test_forecast_uses_the_same_profile_as_runtime_for_album_organization():
    from types import SimpleNamespace
    from visual_style_agent.learning_forecast import profile
    from visual_style_agent.pi_runtime import PiRuntime
    for optimized in (None,object()):
        config=SimpleNamespace(text_model=object(),vision_model=object(),learning_optimization=optimized)
        runtime=object.__new__(PiRuntime);runtime.config=config
        assert profile(config,'organize_collection') is runtime.profile('organize_collection')


def test_same_store_learning_preserves_gallery_role_when_dom_main_is_missing(tmp_path):
    import json
    from visual_style_agent.adapters import MockPlatform
    from visual_style_agent.learning_inputs import prepare_inputs,validate_inputs
    from test_collection_refinement import full_album
    platform=MockPlatform(tmp_path/'assets',{});product=platform.collect('seed');full_album(product)
    path=Path(product['asset']).with_suffix('.source.json');source=json.loads(path.read_text());source['gallery'][0]['role']='gallery';write_json(path,source)
    a=Agent(tmp_path/'data',PROJECT);c=AgentConfig(learning_images=True,learning_selection='spread',presentation_learning_version=2,platform_options={'discovery_scope':'same_store'});j=a.create(c)
    try:
        receipt,root=prepare_inputs(a.store,j,product)
        assert receipt['version']==3 and receipt['primary_basis']=='first_gallery_without_dom_main'
        assert [r['role'] for r in receipt['images']]==['gallery','gallery','detail','detail']
        assert receipt['images'][0]['source_sha256']==product['sha256'] and receipt['images'][0]['source_order']==1
        assert prepare_inputs(a.store,j,product)[0]==receipt
        assert json.loads(path.read_text())['gallery'][0]['role']=='gallery'
        changed=receipt|{'primary_basis':'guessed'}
        with pytest.raises(AgentError):validate_inputs(changed,lambda name:(root/name).read_bytes())
    finally:a.close()


def test_default_learning_does_not_relax_main_role_requirement(tmp_path):
    import json
    from visual_style_agent.adapters import MockPlatform
    from visual_style_agent.learning_inputs import prepare_inputs
    from test_collection_refinement import full_album
    platform=MockPlatform(tmp_path/'assets',{});product=platform.collect('seed');full_album(product)
    path=Path(product['asset']).with_suffix('.source.json');source=json.loads(path.read_text());source['gallery'][0]['role']='gallery';write_json(path,source)
    a=Agent(tmp_path/'data',PROJECT);j=a.create(AgentConfig(learning_images=True))
    try:
        with pytest.raises(NeedsInput):prepare_inputs(a.store,j,product)
        assert not a.store.records(j,'visual_inputs')
    finally:a.close()
