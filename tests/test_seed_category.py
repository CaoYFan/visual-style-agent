"""种子页没写品类时，用提交链接时人工确认的品类；页面写了品类就以页面为准，参考商品不受影响。"""
from visual_style_agent.tmall import TmallPlatform


def platform(tmp_path, **options):
    return TmallPlatform({'asset_directory': str(tmp_path), 'source_mode': 'public_http', **options})


def test_confirmed_category_fills_only_unclassified_seed(tmp_path):
    p = platform(tmp_path, seed_category='打底衫')
    info = {'id': '1', 'category': 'unclassified', 'category_source': 'not_provided_by_page'}
    assert p._confirmed_category('seed', info) == {'id': '1', 'category': '打底衫', 'category_source': 'user_confirmed'}
    assert p._confirmed_category('seed', info | {'category': '卫衣', 'category_source': 'product_property'})['category'] == '卫衣'
    assert p._confirmed_category('123', info)['category'] == 'unclassified'
    assert platform(tmp_path)._confirmed_category('seed', info)['category'] == 'unclassified'
