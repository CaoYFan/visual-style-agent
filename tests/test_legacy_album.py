import json

import pytest
from PIL import Image

from visual_style_agent.domain import AgentError
from visual_style_agent.pipeline_collection import collect_handoff, collection_sources, load_collection, read_receipt
from visual_style_agent.storage import file_hash, write_json


@pytest.fixture
def legacy_data(tmp_path):
    dataset=tmp_path/'full'
    assets=dataset/'assets'
    assets.mkdir(parents=True)
    diagnostics=tmp_path/'old'
    origin=diagnostics/'complete'/'100.source.json'
    origin.parent.mkdir(parents=True)
    gallery=[]
    for i,role in enumerate(('main','gallery','detail')):
        path=assets/f'{i}.png'
        Image.new('RGB',(12,10),(100,i,20)).save(path)
        gallery.append({'path':str(path),'original_path':str(path),'sha256':file_hash(path),
            'original_sha256':file_hash(path),'source_url':f'https://img.alicdn.com/{i}.jpg',
            'role':role,'width':12,'height':10})
    product_url='https://detail.tmall.com/item.htm?id=100'
    capture=assets/'0.capture.json'
    media=[{'url':r['source_url'],'role':r['role']} for r in gallery]
    write_json(capture,{'product':{'source_url':product_url,'images':media}})
    raw={'source_url':product_url,'product_id':'100','brand':'Sample','category':'外套','shop':'Sample店',
        'title':'Sample外套','variant_id':'200','gallery':gallery,'collection_status':'complete','media_scope':'full',
        'page_sha256':file_hash(capture)}
    source=assets/'0.source.json'
    write_json(source,raw)
    write_json(origin,raw)
    write_json(dataset/'import-provenance.json',[{'product_id':'100','source_manifest':str(origin),'source_manifest_sha256':file_hash(origin)}])
    write_json(diagnostics/'parser-input.json',{'snapshot':{'url':product_url+'&skuId=200','product_title':raw['title'],
        'title':raw['title'],'shop':raw['shop'],'properties':{'品牌':'Sample'},'images':[media[1],media[1],media[0]]}})
    write_json(diagnostics/'detail-dom.json',{'images':[{'attributes':{'src':media[-1]['url']}}]})
    write_json(dataset/'summary.json',{'status':'complete','products':[{'source_manifest':str(source),
        'product_id':'100','source_url':product_url,'gallery':gallery,'primary_sha256':gallery[0]['sha256']}]})
    manifest=assets/'reference-set.json'
    write_json(manifest,{'status':'collected','products':[{'id':'seed','is_mock':False,'brand':'Sample','category':'外套',
        'source_url':product_url,'asset':gallery[0]['path'],'sha256':gallery[0]['sha256']}]})
    return {'manifest':str(manifest),'sha256':file_hash(manifest)},diagnostics


def test_recover_archives_and_recorded_dom_positions(legacy_data,tmp_path):
    receipt,_=legacy_data
    collection=collect_handoff(receipt,tmp_path/'pipeline',require_complete=True)
    data=load_collection(collection)
    assert data['manifest_sha256']==receipt['sha256'] and data['main_image_count']==3
    assert [r['asset_id'] for r in data['occurrences']]==['seed@1','seed@2','seed@2','seed@3']
    assert {r['order_evidence'] for r in data['occurrences']}=={'dom'}
    assert collection_sources(data,collection)['seed']['brand']=='Sample'
    assert read_receipt(collection['legacy_index'])['product_archives'][0]['image_count']==3


def test_conflicting_archived_page_never_creates_index(legacy_data,tmp_path):
    receipt,diagnostics=legacy_data
    path=diagnostics/'detail-dom.json'
    write_json(path,{'images':[{'attributes':{'src':'https://img.alicdn.com/unrelated.jpg'}}]})
    with pytest.raises(AgentError,match='无法逐项对应'):
        collect_handoff(receipt,tmp_path/'pipeline',require_complete=True)
    assert not (tmp_path/'pipeline'/'legacy-album-index.json').exists()
