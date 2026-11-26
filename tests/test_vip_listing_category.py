"""Round five category precedence, ledger isolation and offline release replay."""
import hashlib
import json
from pathlib import Path
import shutil

import pytest

from test_vip_admission_flow import isolate_release, survey_fixture
from visual_style_agent.domain import AgentError
from visual_style_agent.platforms import admission, admission_records as records, admission_review as ui
from visual_style_agent.platforms import category_infer, category_rules, registry, survey_rebind
from visual_style_agent.storage import Store, digest, file_hash, write_json

PROJECT = Path(__file__).resolve().parents[1]


@pytest.fixture
def vip(tmp_path, monkeypatch):
    monkeypatch.setattr(admission, 'ROOT', tmp_path/'packages')
    return registry.installed()['vip']


def listing(title, skus=(), crumb=''):
    return {'title':title, 'brand':'样品', 'survey_meta':{'category':crumb, 'breadcrumb':[crumb] if crumb else [],
            'sku_names':list(skus)}, 'images':['private-image'], 'profile':'private-account', 'cookie':'private-cookie'}


@pytest.mark.parametrize('title,skus,category,term', [
    ('【断码福利】秋冬三防轻薄羽绒服', [], '羽绒服', '羽绒服'),
    ('【束脚防风保暖羽绒裤】秋冬加厚裤子', [], '羽绒裤', '羽绒裤'),
    ('男童带帽轻薄羽绒服百搭外套', [], '羽绒服', '羽绒服'),
    ('秋冬新品', ['深蓝睡衣'], '家居服', '睡衣'),
])
def test_vt18_19_20_specific_title_and_sku(vip, tmp_path, monkeypatch, title, skus, category, term):
    monkeypatch.setattr(category_infer, 'infer', lambda *a, **kw: pytest.fail('unneeded model'))
    row = category_infer.classify(vip, tmp_path, '1-2', listing(title, skus), allow_call=True)
    assert (row['category'], row['category_source']) == (category, 'title_keyword')
    assert term in row['category_evidence']['matched_terms'] and admission.valid_category(vip.stamp | row, vip)
    assert not admission.valid_category(vip.stamp | row | {'category_evidence':{}}, vip)
    assert category_infer.classify(vip, tmp_path, '1-2', listing(title, skus, '睡袍'))['category'] == '睡袍'


@pytest.mark.parametrize('title,answer,status', [('儿童外套半开领套头衫','套头衫','observed'),
                                                 ('秋冬新品','无法判断','missing_category')])
def test_vt21_to_24_text_only_model_and_cached_settlement(vip, tmp_path, monkeypatch, title, answer, status):
    # Intercept the actual relay transport so the runner, request builder and persistent ledger all execute.
    relay = PROJECT/'services/pi-runner/providers/relay-chat.mjs'
    provider = tmp_path/'provider.mjs'
    provider.write_text('import {createStream as relay} from '+json.dumps(relay.as_uri())+';\n'
                        +'import {appendFileSync} from "node:fs";\n'
                        +'const log='+json.dumps(str(tmp_path/'wire'))+', answer='+json.dumps(answer)+';\n'+"""
export function createStream(args) {
  return relay(args, async (_url, options) => {
    const body=JSON.parse(options.body);
    appendFileSync(log,JSON.stringify(body)+'\\n');
    return new Response(JSON.stringify({id:'test-call',choices:[{index:0,finish_reason:'stop',
      message:{role:'assistant',content:JSON.stringify({category:answer,is_mock:false})}}],
      usage:{prompt_tokens:20,completion_tokens:8}}),{headers:{'content-type':'application/json'}});
  });
}""")
    config = json.loads((PROJECT/'config/production-learning-offline.example.json').read_bytes())
    config['text_model']['provider_module'] = str(provider)
    write_json(tmp_path/'auto-distill.json',config)
    monkeypatch.setenv('VSA_RELAY_LIVE_ENABLED','1')
    monkeypatch.setenv('VSA_RELAY_API_KEY','offline-test')
    raw = listing(title, ['红'])
    row = category_infer.classify(vip,tmp_path,'1-2',raw,allow_call=True)
    assert category_infer.classify(vip,tmp_path,'1-2',raw,allow_call=True) == row
    changed=category_infer.classify(vip,tmp_path,'1-2',listing('改名后的秋冬新品'),allow_call=True)
    assert changed['status']=='missing_category'
    assert row['status'] == status and row['category_source'] == 'model_inferred'
    assert row['category_evidence']['conflict'] == (status=='observed')
    assert bool(admission.valid_category(vip.stamp | row, vip)) == (status=='observed')
    request, = (tmp_path/'wire').read_text().splitlines()
    body = json.loads(request)
    system, user = body['messages']
    part, = user['content']
    assert part['type'] == 'text'
    assert json.loads(part['text']) == {'title':title, 'sku_names':['红'], 'brand':'样品'}
    assert 'tools' not in body and 'private-' not in request
    receipt = row['category_evidence']['receipt']
    assert receipt['prompt_sha256'] == hashlib.sha256(system['content'].encode()).hexdigest()
    assert json.loads(receipt['raw_answer'])['category'] == answer
    store = Store(tmp_path)
    try:
        call, = store.db.execute('SELECT * FROM model_calls').fetchall()
        assert call['status']=='settled' and receipt['call_id']==call['id']
        assert json.loads(call['receipt']) == receipt['usage']
        assert receipt['input_sha256'] == digest(json.loads(part['text']))
    finally:
        store.close()


def test_vt25_26_rebind_no_browser_or_network_and_review_correction(vip, tmp_path, monkeypatch):
    original = survey_fixture(vip,tmp_path,monkeypatch)
    isolate_release(vip,tmp_path,monkeypatch)
    root = records.directory(vip)
    key = '11-202'
    old = records.records(root,records.index(root),'survey')[key][1]
    path = survey_rebind.draft_path(tmp_path,'vip',key,old)/'page.html'
    source = path.read_bytes()
    folder = tmp_path/'candidate'
    shutil.copytree(vip.path,folder)
    (folder/'SKILL.md').write_text((folder/'SKILL.md').read_text()+'\n')
    fresh = registry.read_package(folder)
    isolate = tmp_path/'offline.cjs'
    isolate.write_text("""const deny=()=>{throw Error('Unexpected network or browser process')};
require('node:net').Socket.prototype.connect=deny;
for(const op of ['exec','execFile','spawn','fork','spawnSync']) require('node:child_process')[op]=deny;""")
    with monkeypatch.context() as ctx:
        ctx.setenv('NODE_OPTIONS','--require='+str(isolate))
        path.write_bytes(source+b' ')
        with pytest.raises(AgentError,match='快照哈希'):
            survey_rebind.run(fresh,tmp_path,vip.sha256)
        assert not records.index(records.directory(fresh))
        path.write_bytes(source)
        survey_rebind.run(fresh,tmp_path,vip.sha256)
        current=records.directory(fresh)
        before=file_hash(current/'review.json')
        survey_rebind.run(fresh,tmp_path,vip.sha256)
        assert file_hash(current/'review.json')==before
        row=records.records(current,records.index(current),'survey')[key][1]
        assert row['snapshot_sha256']==original['snapshot_sha256'] and row['surveyed_at']==old['surveyed_at']
        assert row['rebound_from']==vip.sha256 and row['platform_package_sha256']==fresh.sha256
    report=ui.snapshot(vip,tmp_path)
    from playwright.sync_api import sync_playwright
    page_file=Path(ui.export(vip,tmp_path)['page'])
    with sync_playwright() as driver:
        chrome=driver.chromium.launch(channel='chrome')
        page=chrome.new_page(offline=True)
        page.goto(page_file.as_uri())
        page.get_by_label('审核类目',exact=True).select_option('套头衫')
        page.locator('fieldset > label select').select_option('yes')
        page.locator('#reviewer').fill(ui.REVIEWER)
        with page.expect_download() as exported:
            page.get_by_role('button',name='导出审核决定').click()
        signed=json.loads(exported.value.path().read_bytes())
        chrome.close()
    assert signed['items'][0]['category']=='套头衫'
    invalid=dict(signed, items=[dict(signed['items'][0],category='未知输入')])
    with pytest.raises(AgentError,match='审核类目'):
        ui.apply_decision(vip,tmp_path,invalid,PROJECT)
    result=ui.apply_decision(vip,tmp_path,signed,PROJECT)
    frozen=registry.installed()['vip']
    assert result['platform_package_sha256']==frozen.sha256!=vip.sha256
    current=records.directory(frozen)
    ref,row=records.records(current,records.index(current),'survey')[key]
    assert row['category_source']=='human_review' and row['category']=='套头衫'
    assert row['category_evidence']['original']['category']=='外套' and admission.valid_category(row,frozen)
    signed_fixture=records.records(current,records.index(current),'fixtures')[key][1]
    assert signed_fixture['reviewed_sha256']==report['items'][0]['sha256']
    assert signed_fixture['evidence_sha256']==ref['sha256']
    survey_rebind.run(frozen,tmp_path)
    assert records.records(current,records.index(current),'survey')[key][0]==ref


def test_vt27_legacy_apparel_classification():
    assert [category_rules.apparel_family(x) for x in ('羽绒裤','外套套头衫','睡衣','篮球鞋')] == ['', '外套', '', '鞋']
