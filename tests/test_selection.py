import json

import pytest
from PIL import Image

from visual_style_agent.adapters import MockPlatform
from visual_style_agent.domain import AgentConfig,AgentError
from visual_style_agent.engine import Agent
from visual_style_agent.learning_inputs import prepare_inputs
from visual_style_agent.storage import file_hash,write_json,canonical
from test_v4_learning import collection


def fixture(tmp_path):
    agent=Agent(tmp_path/'data');job=agent.create(AgentConfig(learning_images=True))
    product=MockPlatform(tmp_path/'images').collect('seed');collection(product)
    path=tmp_path/'images/seed.source.json';source=json.loads(path.read_text())
    for index,role in enumerate(['gallery','gallery','detail','detail','detail']):
        image=tmp_path/'images'/f'extra-{index}.png'
        Image.new('RGB',(180,600),(50+index*35,27+index*20,50)).save(image)
        source['gallery'].append({'role':role,'path':str(image),'sha256':file_hash(image),'source_url':f'https://example.com/{index}'})
    write_json(path,source)
    return agent,job,product,source


def test_spread_selection_covers_distinct_gallery_and_distant_details_and_reports_coverage(tmp_path):
    agent,job,product,source=fixture(tmp_path)
    try:
        receipt,_=prepare_inputs(agent.store,job,product)
        assert receipt['selection_policy']=='spread'
        assert len(receipt['images'])==4
        details=[r for r in source['gallery'] if r['role']=='detail']
        chosen=[r['source_sha256'] for r in receipt['images'][2:]]
        assert details[0]['sha256'] not in chosen and details[-1]['sha256'] not in chosen
        assert len(set(chosen))==2 and set(chosen)<={r['sha256'] for r in details}
        assert receipt['selection_version']==3
        assert receipt['coverage']['unselected_images']>0
        assert receipt['coverage']['selected_images']==4
        assert len({r['source_sha256'] for r in receipt['images']})==4
    finally:agent.close()


def test_explicit_critical_sources_are_bound_to_collected_hashes_and_frozen(tmp_path):
    agent,job,product,source=fixture(tmp_path)
    try:
        pick=[source['gallery'][0]['sha256'],source['gallery'][1]['sha256'],source['gallery'][-2]['sha256'],source['gallery'][-1]['sha256']]
        config=agent.store.job(job)['config'];config['learning_selections']={'seed':pick}
        agent.store.db.execute('UPDATE jobs SET config=? WHERE id=?',(canonical(config),job))
        receipt,_=prepare_inputs(agent.store,job,product)
        assert {r['source_sha256'] for r in receipt['images']}==set(pick)
        config['learning_selections']['seed']=pick[:-1]+['a'*64]
        agent.store.db.execute('UPDATE jobs SET config=? WHERE id=?',(canonical(config),job))
        with pytest.raises(AgentError,match='Frozen'):prepare_inputs(agent.store,job,product)
    finally:agent.close()
