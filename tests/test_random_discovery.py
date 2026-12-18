"""第二轮第 8 项：同店 5 款纯随机，编号对应 docs/p1-fixes-acceptance.md。"""
import copy
import json
import random

import pytest

from test_tmall_discovery import image_bytes, install_discovery, item
from visual_style_agent import tmall_browser, tmall_discovery
from visual_style_agent.domain import AgentError, NeedsInput
from visual_style_agent.storage import canonical
from visual_style_agent.tmall_discovery import RANDOM_ORDER, TIERED_ORDER, TmallDiscovery

REAL_CATALOG = TmallDiscovery.catalog


def run_catalog(tmp_path, monkeypatch, *, rank, count=30, rng=None):
    """模拟从种子页点进店铺，目录第一页有 count 款，带销量和榜单标记。"""
    from test_playwright_collection import snapshot
    original = REAL_CATALOG
    platform, _, _, _ = install_discovery(tmp_path, monkeypatch)
    info = item(100) | {'category': 'unclassified', 'category_source': 'not_provided_by_page'}
    value = snapshot()
    value.update(shop=info['shop'], shop_url=info['shop_url'], product_title='Fixture 夹克 100',
                 properties={'品牌': 'SNOW FLYING/雪中飞'}, parameters='')
    seed = platform._save_product('seed', info, canonical({'product': info, 'authenticated': True}).encode(),
                                  lambda source: image_bytes(100))
    ids = list(range(101, 101 + count))
    listing = {'url': 'https://xuezhongfei.tmall.com/category.htm', 'title': '默认分类-雪中飞官方旗舰店', 'authenticated': True,
               'links': [{'url': item(i)['source_url'], 'title': f'TOP {n} 羽绒服 {i}' if n <= 3 else f'衬衫 {i}',
                          'text': f'月销 {1000 - n}'} for n, i in enumerate(ids, 1)], 'next': []}

    class Link:
        @property
        def first(self): return self
        def locator(self, *a): return self

    class Page:
        url = item(100)['source_url']
        def wait_for_function(self, *a, **k): pass
        def evaluate(self, script): return copy.deepcopy(value if script == tmall_browser.SNAPSHOT_JS else listing)
        def get_by_title(self, *a, **k): return Link()

    class Session:
        def __init__(self, config): self.page = Page()
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def navigate(self, url): pass
        def check_risk(self): pass
        def charge(self, *a): pass
        def save(self, *a): pass
        def follow_link(self, link, url): self.page.url = listing['url']

    monkeypatch.setattr(tmall_discovery, 'ChromiumSession', Session)
    discovery = TmallDiscovery(platform.options | {'discovery_pages': 1, 'discovery_entry': 'seed_click',
                                                   'discovery_scope': 'same_store', 'discovery_rank': rank,
                                                   'visual_pipeline': 1})
    if rng is not None:
        discovery.random = rng
    return original(discovery, seed, session=Session(platform.options)), ids


def test_pipeline_submission_uses_uniform_random(tmp_path, monkeypatch):
    # T8.1 流水线提交用纯随机；T8.6 旧入口仍按销量。
    from test_pipeline_workers import fixture_pipeline
    from visual_style_agent.workbench_collection import row_for
    with fixture_pipeline(tmp_path) as (svc, *_):
        monkeypatch.setenv('VSA_TMALL_LIVE_ENABLED', '1')
        for body, key, expected in (({'pipeline_version': 4}, 'pipeline', 'random'), ({}, 'legacy', 'verified_sales')):
            _, sent = svc.write('/v1/workbench/collections',
                                {'url': 'https://detail.tmall.com/item.htm?id=1104300945757'} | body, key)
            config = json.loads(row_for(svc.store, sent['items'][0]['id'])['request'])['config']
            assert config['platform_options']['discovery_rank'] == expected


def test_random_catalog_keeps_every_listed_product_and_ignores_sales(tmp_path, monkeypatch):
    # T8.2 第一页 30 款全部进候选，不在凑够 10 款时停；不按销量、榜单或品类重排。
    result, ids = run_catalog(tmp_path, monkeypatch, rank='random', rng=random.Random(7))
    order = [row['id'] for row in result['candidates']]
    assert result['candidate_order'] == RANDOM_ORDER
    assert sorted(order, key=int) == [str(i) for i in ids]
    assert order != [str(i) for i in ids]  # 不是按销量（即目录原顺序）排的
    expected = [str(i) for i in ids]
    random.Random(7).shuffle(expected)
    assert order == expected  # 只做了一次整体打乱，没有再按品类多样性或标题品类调整


def test_random_order_depends_only_on_random_source(tmp_path, monkeypatch):
    # T8.3 不同随机源得到不同排列，同一随机源得到相同排列。
    first, _ = run_catalog(tmp_path / 'a', monkeypatch, rank='random', rng=random.Random(1))
    second, _ = run_catalog(tmp_path / 'b', monkeypatch, rank='random', rng=random.Random(2))
    again, _ = run_catalog(tmp_path / 'c', monkeypatch, rank='random', rng=random.Random(1))
    ids = lambda r: [row['id'] for row in r['candidates']]
    assert ids(first) != ids(second) and ids(first) == ids(again)


def test_random_mode_rejects_catalog_frozen_under_sales_order(tmp_path, monkeypatch):
    # T8.4 旧排序规则冻结的目录不能在随机模式下复用。
    platform, calls, _, _ = install_discovery(tmp_path, monkeypatch)
    platform.options.update(discovery_rank='random', discovery_scope='same_store', media_limit_policy='verified_cap')
    base = TmallDiscovery.catalog
    monkeypatch.setattr(TmallDiscovery, 'catalog',
                        lambda self, seed, *, session=None: base(self, seed, session=session) | {'candidate_order': TIERED_ORDER})
    with pytest.raises(NeedsInput, match='older ordering rule'):
        platform.collect_reference_set()


def test_random_mode_skips_incomplete_candidates(tmp_path, monkeypatch):
    # T8.5 相册证据不完整的候选被跳过，按随机顺序继续取下一个，直到凑满 5 款。
    rows = {str(index): item(index) for index in range(100, 110)}
    rows['103']['missing_modules'] = ['detail_images']
    platform, calls, _, _ = install_discovery(tmp_path, monkeypatch, rows)
    platform.options.update(discovery_rank='random', discovery_scope='same_store', media_limit_policy='verified_cap')
    base = TmallDiscovery.catalog
    monkeypatch.setattr(TmallDiscovery, 'catalog',
                        lambda self, seed, *, session=None: base(self, seed, session=session) | {'candidate_order': RANDOM_ORDER})
    result = platform.collect_reference_set()
    assert '103' in calls and '103' not in result['canonical_ids']
    assert len(result['canonical_ids']) == 6 and len(set(result['canonical_ids'])) == 6


def test_unknown_discovery_rank_is_rejected(tmp_path, monkeypatch):
    platform, *_ = install_discovery(tmp_path, monkeypatch)
    with pytest.raises(AgentError, match='discovery rank'):
        TmallDiscovery(platform.options | {'discovery_rank': 'popular'})
