import pytest

from visual_style_agent.domain import AgentError, NeedsInput
from visual_style_agent.platforms import registry


@pytest.mark.parametrize('url,platform,ident',[
    ('https://detail.tmall.com/item.htm?id=12&skuId=9','tmall','12'),
    ('https://detail.m.tmall.com/item.htm?id=12','tmall','12'),
    ('https://item.taobao.com/item.htm?id=13','taobao','13'),
    ('https://h5.m.taobao.com/awp/core/detail.htm?id=13','taobao','13'),
    ('https://item.jd.com/123.html?utm_source=test','jd','123'),
    ('https://item.m.jd.com/product/123.html','jd','123'),
    ('https://m.vip.com/product-12-34.html','vip','12-34')])
def test_w_p02_product_routes(url,platform,ident):
    link=registry.identify(url)
    assert (link['platform'],link['canonical_id'])==(platform,platform+':'+ident)
    assert registry.identify(link['canonical_url'])==link


@pytest.mark.parametrize('url',['https://detail.tmall.com.evil.cn/item.htm?id=12','https://shop.jd.com/123.html',
                                'https://live.douyin.com/123','https://haohuo.jinritemai.com/views/product/item2?id=14',
                                'https://mobile.yangkeduo.com/goods.html?goods_id=12','https://jd.com/'])
def test_w_p02_reject_non_products(url):
    assert registry.identify(url) is None
    with pytest.raises(AgentError,match='unsupported_platform') as exc:registry.resolve(url)
    assert all(name not in str(exc.value) for name in ('抖音','拼多多'))


def test_w_p03_revalidate_every_redirect():
    def follow(url,**kwargs):
        n=int(url.rsplit('/',1)[-1])
        return 302,{'location':f'https://3.cn/{n+1}' if n<6 else 'https://item.m.jd.com/product/123.html'},b''
    assert registry.resolve('https://3.cn/2',fetch=follow)['canonical_id']=='jd:123'
    with pytest.raises(AgentError,match='跳转'):registry.resolve('https://3.cn/1',fetch=follow)
    for url in ['https://passport.jd.com','http://localhost/','https://user@3.cn/']:
        with pytest.raises(AgentError):registry.resolve('https://u.jd.com/1',fetch=lambda *a,**k:(302,{'location':url},b''))


def test_w_p28_rollback(monkeypatch):
    monkeypatch.setenv('VSA_PLATFORM_REGISTRY_ENABLED','0')
    assert registry.identify('https://item.jd.com/123.html') is None
    assert registry.resolve('https://detail.tmall.com/item.htm?id=123')['platform']=='tmall'


def test_w_p04_missing_release_never_falls_forward():
    stamp=registry.bundled()['tmall'].stamp
    with pytest.raises(NeedsInput,match='冻结'):
        registry.pinned(stamp|{'platform_package_sha256':'0'*64})
