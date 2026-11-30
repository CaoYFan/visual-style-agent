"""Recorded product regions are replayed locally. Media bytes and models in these tests are fixtures."""
import hashlib
from io import BytesIO
import json
from pathlib import Path

from PIL import Image
import pytest

from visual_style_agent.collection_design import freeze_collection
from visual_style_agent.domain import AgentConfig, NeedsInput
from visual_style_agent.pipeline_collection import read_receipt
from visual_style_agent.platforms import registry
from visual_style_agent.storage import file_hash, write_json


def sample(platform, root):
    package=registry.bundled()[platform]
    url=package.config.canonical_url.format(product_id='11-22' if platform=='vip' else '11')
    return package.factory()(package.stamp | {'asset_directory':str(root),'seed_url':url}),registry.identify(url)


def raw_snapshot(platform):
    package=registry.bundled()[platform]
    rows=json.loads((package.path/'fixtures/survey-apparel/expected.json').read_bytes())
    return {'brand':'样本品牌','title':'样本羊毛衫','shop':'集合店','properties':{},'category':'外套',
            'images':[row | {'order_evidence':'dom_order'} for row in rows]}


def picture(url):
    buf=BytesIO()
    Image.new('RGB',(32,32),tuple(hashlib.sha256(url.encode()).digest()[:3])).save(buf,format='PNG')
    return buf.getvalue()


@pytest.mark.parametrize('platform',['taobao','vip'])
def test_w_p05_w_p07_archive_contract_and_resume(platform,tmp_path):
    adapter,link=sample(platform,tmp_path)
    raw=raw_snapshot(platform)
    raw['images'].append(raw['images'][0] | {'role':'detail'})
    info=adapter.snapshot(link,raw)
    downloaded=[]
    def download(url):
        if len(downloaded)==2:raise NeedsInput('login','账号待验证')
        downloaded.append(url)
        return picture(url)
    with pytest.raises(NeedsInput,match='账号待验证'):
        adapter.archive(info,'seed',download)
    path=tmp_path/(link['product_id']+'.source.json')
    assert json.loads(path.read_bytes())['collection_status']=='partial'
    def resume(url):
        assert url not in downloaded
        return picture(url)
    product=adapter.archive(info,'seed',resume)
    frozen=freeze_collection(product)
    assert len(frozen['occurrences'])==len(raw['images'])
    assert frozen['occurrences'][0]['asset_id']==frozen['occurrences'][-1]['asset_id']
    assert json.loads(path.read_bytes())['platform_package_sha256']==adapter.package.sha256
    if platform=='taobao':assert downloaded[0].endswith('.jpg')


def test_w_p10_w_p21_brand_confirmation_and_revised_dom(tmp_path):
    adapter,link=sample('taobao',tmp_path)
    raw=raw_snapshot('taobao') | {'brand':'','title':'Other Brand 套头衫'}
    with pytest.raises(NeedsInput,match='品牌'):
        adapter.snapshot(link,raw)
    record=json.loads((tmp_path/'.diagnostics'/f"{link['product_id']}.json").read_bytes())
    assert record['brand']=='' and record['brand_status']=='品牌待确认'
    assert adapter.snapshot(link,raw | {'shop':'样本品牌店'})['identity_source']=='shop_name'
    with pytest.raises(NeedsInput,match='主图区为空'):
        adapter.snapshot(link,raw | {'images':[]})
    assert (tmp_path/'.diagnostics'/f"{link['product_id']}.json").is_file()
    assert not (tmp_path/'collection-handoff.json').exists()


@pytest.mark.parametrize('platform,counts',[('taobao',(6,1,17)),('vip',(9,9,51))])
def test_w_p06_recorded_dom_order_in_chrome(platform,counts,tmp_path):
    from playwright.sync_api import sync_playwright
    adapter,link=sample(platform,tmp_path)
    root=adapter.package.path
    fixture=root/'fixtures/survey-apparel'
    with sync_playwright() as driver:
        browser=driver.chromium.launch(channel='chrome')
        page=browser.new_page(offline=True,java_script_enabled=False)
        page.set_content((fixture/'page.html').read_text())
        raw=page.evaluate((root/'snapshot.js').read_text())
        browser.close()
    assert [{k:row[k] for k in ('url','role')} for row in raw['images']]==json.loads((fixture/'expected.json').read_text())
    assert tuple(sum(row['role']==role for row in raw['images']) for role in ('main','sku','detail'))==counts
    if platform=='vip':
        assert raw['skipped']==['video_cover'] and raw['images'][0]['download_url'].endswith('-large.jpg')
    adapter.snapshot(link,raw)


def test_w_p24_unavailable_preserves_capture(tmp_path):
    adapter,link=sample('vip',tmp_path)
    raw=raw_snapshot('vip')
    product=adapter.archive(adapter.snapshot(link,raw),'seed',picture)
    path=Path(product['asset']).with_suffix('.source.json')
    before=file_hash(path)
    class Browser:
        def read(self,_):return {'unavailable':True}
    result=adapter.validate_url(link['canonical_url'],session=Browser())
    assert result['reason']=='product_unavailable' and file_hash(path)==before


def test_w_p15_taobao_collection_to_mock_skill_acceptance(tmp_path,monkeypatch):
    from visual_style_agent.pipeline_workers import KEY
    from visual_style_agent.worker import Worker
    adapter,seed=sample('taobao',tmp_path/'assets')
    raw=raw_snapshot('taobao')
    links=[adapter.package.config.canonical_url.format(product_id=i) for i in range(12,17)]
    class Browser:
        def read(self,url):
            ident=registry.identify(url)['product_id']
            images=raw['images'] if url==seed['canonical_url'] else [raw['images'][0],raw['images'][-1]]
            return raw | {'category':('外套','裤子','帽')[int(ident)%3],'candidates':links,
                          'images':[r | {'url':r['url'].replace('/survey/',f'/survey/{ident}/')} for r in images]}
    monkeypatch.setattr(adapter,'collect_info',lambda info,ident,browser:adapter.archive(info,ident,picture))
    result=adapter.collect_reference_set(session=Browser())
    assert len(result['products'])==6 and not result['insufficient_products']
    manifest=adapter.directory/'reference-set.json'
    receipt={'manifest':str(manifest),'sha256':file_hash(manifest)}
    worker=Worker(tmp_path/'work',collection_links=False)
    try:
        config=AgentConfig(limits={'model_requests':240,'image_calls':50,'tool_calls':100})
        write_json(worker.root/'auto-distill.json',config.model_dump())
        batch=worker.scheduler.intake.submit({'items':['mock://catalog/Sample/apparel/one'],'config':config.model_dump()})
        ident=worker.scheduler.batch(batch)['runs'][0]['id']
        store=worker.scheduler.store
        with store.transaction():
            snapshot=worker.scheduler.snapshot(worker.scheduler.run(ident)) | {'stage_owner':'collection'}
            store.db.execute("UPDATE runs SET snapshot=? WHERE id=?",(json.dumps(snapshot),ident))
        def collected(store,run,session):
            store.create(ident,run['config'],{'queue_run':ident,'seed':'fixture','target':None,'batch_inputs':[]})
            store.put(ident,'reference_sets','complete',receipt)
            return {'status':'completed'}
        monkeypatch.setattr('visual_style_agent.collection_recovery.collect_only',collected)
        runs=worker.drain()
        assert [(r['stage_owner'],r['status']) for r in runs]==[(stage,'completed') for stage in ('collection','distill','acceptance')], runs
        published=store.get(runs[-1]['id'],KEY,'result')
        report=read_receipt(published['report'])
        assert published['state']=='awaiting_review' and 'package' not in published
        assert '仅供参考' in report['sample_note'] and report['blind_sample']=='insufficient'
        assert report['passed'] and report['scores']==[]
        handoff=json.loads(next(worker.root.rglob('collection-handoff.json')).read_bytes())
        assert handoff['platform_package_sha256']==adapter.package.sha256
    finally:worker.close()


def test_w_p16_cross_platform_brand_and_release(tmp_path,monkeypatch):
    from types import SimpleNamespace
    from visual_style_agent.platforms import supplements
    from visual_style_agent.pipeline_collection import collect_handoff,load_collection
    from visual_style_agent.platforms.dom_product import DOMProductCollector
    main=registry.installed()['tmall']
    jd=registry.installed()['jd']
    def recorded(package, ident, brand, directory, product_id):
        writer=object.__new__(DOMProductCollector)
        writer.options={}
        writer.package=package
        writer.directory=directory
        url=package.config.canonical_url.format(product_id=product_id)
        img=f'https://fixture.invalid/{product_id}.png'
        info={'images':[{'role':'main','url':img,'download_url':img,'order_evidence':'dom_order','label':''}],
              'skipped':[],'product_id':product_id,'source_url':url,'brand':brand,'shop':brand,'category':'外套',
              'title':'样本外套','identity_source':'fixture','properties':{}}
        info['images'].append(info['images'][0] | {'role':'detail'})
        return writer.archive(info,ident,picture)
    seed=recorded(main,'seed','Sample',tmp_path,'123')
    source=Path(seed['asset']).with_suffix('.source.json')
    primary=main.stamp | {'status':'collected','products':[seed],'product_archives':[{'manifest':str(source),'sha256':file_hash(source)}]}
    requests=[registry.identify(f'https://item.jd.com/{ident}.html') | jd.stamp | {'account_id':'jd:fixture'} for ident in ('456','789')]
    monkeypatch.setattr(supplements,'missing_evidence',lambda _:[])
    monkeypatch.setattr(supplements,'selection',lambda *args:{'account_id':'jd:fixture'})
    def factory(options):
        ident=registry.identify(options['seed_url'])['product_id']
        return SimpleNamespace(collect=lambda role:recorded(jd,role,'Sample' if ident=='456' else 'Other',
                                                           Path(options['asset_directory']),ident))
    monkeypatch.setattr(supplements,'pinned',lambda request:SimpleNamespace(config=jd.config,stamp=jd.stamp,factory=lambda:factory))
    monkeypatch.setenv(jd.config.live_env,'1')
    mixed=supplements.merge(tmp_path,tmp_path,primary,requests,2)
    assert [r['accepted'] for r in mixed['supplements'] if 'accepted' in r]==[True]
    assert mixed['canonical_ids']==['tmall:123','jd:456'] and '品牌' in mixed['supplements'][1]['reason']
    manifest=tmp_path/'supplemented-reference-set.json'
    handoff=load_collection(collect_handoff({'manifest':str(manifest),'sha256':file_hash(manifest)},tmp_path))
    assert [p['platform'] for p in handoff['products']]==['tmall','jd']
    monkeypatch.delenv(jd.config.live_env)
    blocked=supplements.merge(tmp_path,tmp_path,primary,requests,2)
    assert blocked['products']==[seed] and all(r['reason']=='平台未开放' for r in blocked['supplements'])


def test_taobao_buyer_store_only_keeps_same_store_and_brand(tmp_path,monkeypatch):
    adapter,seed=sample('taobao',tmp_path)
    raw=raw_snapshot('taobao') | {'shop':'设计师买手集合店','shop_url':'https://shop123.taobao.com/'}
    urls=[adapter.package.config.canonical_url.format(product_id=i) for i in (12,13,14)]
    class Browser:
        def read(self,url):
            return raw | {'brand':'另一个品牌' if url==urls[0] else '品牌甲','candidates':urls,
                          'shop_url':'https://shop456.taobao.com/' if url==urls[1] else raw['shop_url']}
    monkeypatch.setattr(adapter,'collect_info',lambda info,ident,b:adapter.archive(info,ident,picture))
    result=adapter.collect_reference_set(session=Browser())
    assert result['canonical_ids']==['taobao:11','taobao:14']
