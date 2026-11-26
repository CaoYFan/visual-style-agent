import pytest
from visual_style_agent.domain import NeedsInput
from visual_style_agent.platforms.contract import validate_product
from visual_style_agent.platforms.registry import bundled


def test_w_p05_w_p10_order_evidence_is_mandatory():
    url='https://example.com/photo.jpg'
    row={'order':1,'region':'main','sha256':'f'*64,'occurrence_id':'seed#1','source_url':url,'order_evidence':'dom'}
    raw={'source_order':1,'source_url':url,'order_evidence':'dom'}
    source=bundled()['tmall'].stamp|{'media_occurrences':[raw]}
    validate_product(source,[row])
    with pytest.raises(NeedsInput,match='主图区为空'):validate_product(source,[row|{'region':'detail'}])
    del raw['order_evidence']
    with pytest.raises(NeedsInput,match='顺序'):validate_product(source,[row])
