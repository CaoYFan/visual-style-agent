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


def test_notice_uses_frozen_platform_or_legacy_default():
    from visual_style_agent import tmall_browser
    from visual_style_agent.platforms.contract import platform_notice
    row = {'source_role':'notice', 'source_url':'https://example.com/'+tmall_browser.PLATFORM_NOTICE_IMAGE}
    assert platform_notice(row) and platform_notice(row, bundled()['tmall'].stamp)
    assert platform_notice(row, {'platform':'tmall','platform_package_sha256':bundled()['tmall'].sha256})
    assert not platform_notice(row, bundled()['vip'].stamp)
    assert platform_notice(row | {'order_evidence':'dom_position'}, bundled()['jd'].stamp)
    assert not platform_notice(row, bundled()['jd'].stamp)
    with pytest.raises(NeedsInput):
        platform_notice(row, bundled()['vip'].stamp | {'platform_package_sha256':'0'*64})
