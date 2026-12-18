"""第三轮修复（docs/p2-fixes-acceptance.md）：7 盲评改由 Qwen 打分、9 账号每日上限与夜间静默、
10 旧出图入口停用、11 保存件导入（风控时人工兜底）。"""
import hashlib
import json
import shutil
import time
from datetime import datetime
from io import BytesIO
from pathlib import Path

import pytest
from PIL import Image
from pydantic import ValidationError

from visual_style_agent import browser_session
from visual_style_agent.domain import AgentConfig, AgentError, BrowserPacing, Limits, ModelProfile, NeedsInput, VISION_TASKS
from visual_style_agent.service import Service, ServiceError

PROJECT = Path(__file__).resolve().parents[1]
ZONE = browser_session.ACCOUNT_ZONE


# ---------------------------------------------------------------- 7 盲评打分改由 Qwen

def dual_config():
    text = ModelProfile(model_id='glm-5.3', provider_module='text-module')
    vision = ModelProfile(model_id='qwen3.5-omni-plus', provider_module='vision-module')
    return AgentConfig(execution='custom', image_adapter='disabled', learning_only=True, limits=Limits(image_calls=0),
                       text_model=text, vision_model=vision)


def test_t7_1_2_grading_goes_to_qwen_and_answers_stay_on_glm():
    from visual_style_agent.pi_runtime import PiRuntime
    config = dual_config()
    runtime = PiRuntime(None, 'unused', config, PROJECT, None)
    assert runtime.profile('visual_grade') == config.vision_model
    for task in ('visual_load', 'visual_answer', 'visual_boundary', 'visual_rules', 'visual_author'):
        assert runtime.profile(task) == config.text_model


def test_t7_3_4_all_routes_read_one_task_list():
    from visual_style_agent.learning_forecast import profile as forecast_profile
    from visual_style_agent.learning_optimization import estimate_model
    from visual_style_agent.pi_runtime import PiRuntime
    config = dual_config()
    runtime = PiRuntime(None, 'unused', config, PROJECT, None)
    assert 'visual_grade' in VISION_TASKS
    for task in VISION_TASKS | {'visual_load', 'visual_answer', 'visual_boundary', 'author', 'synthesize'}:
        assert runtime.profile(task) == forecast_profile(config, task)
        assert estimate_model(config, task) == runtime.profile(task).model_id
    # 单次预估按 Qwen 计价。
    assert estimate_model(config, 'visual_grade') == 'qwen3.5-omni-plus'


def test_t7_5_pipeline_passes_grader_model_to_the_report():
    source = (PROJECT / 'src/visual_style_agent/pipeline_workers.py').read_text()
    assert "grader_name=pi.profile('visual_grade').model_id" in source
    from visual_style_agent import skill_acceptance
    assert 'grader_name' in skill_acceptance.acceptance.__kwdefaults__


def test_t7_6_single_model_config_is_unchanged():
    from visual_style_agent.pi_runtime import PiRuntime
    config = AgentConfig()
    runtime = PiRuntime(None, 'unused', config, PROJECT, None)
    assert runtime.profile('visual_grade') is config and runtime.profile('visual_answer') is config


# ---------------------------------------------------------------- 9 每天 150 页，0～7 点暂停

def beijing(day, hour, minute=0):
    return datetime(2026, 12, day, hour, minute, tzinfo=ZONE).timestamp()


@pytest.fixture
def clock(monkeypatch):
    """真实北京时间时钟（conftest 默认把时钟固定在白天），并可设定当前时间。"""
    monkeypatch.setattr(browser_session, 'account_clock', lambda ts: datetime.fromtimestamp(ts, ZONE))
    now = {'t': beijing(18, 12)}
    monkeypatch.setattr(browser_session.time, 'time', lambda: now['t'])
    return now


def session(tmp_path, **pacing):
    return browser_session.ChromiumSession({'account_id': 'daily', 'profile_directory': str(tmp_path / 'profile'),
        'session_directory': str(tmp_path / 'sessions'), 'collection_dataset_version': 1, 'pacing': pacing})


def write_activity(s, value):
    s.account_directory.mkdir(parents=True, exist_ok=True)
    (s.account_directory / 'activity.json').write_text(json.dumps(value))


def test_t9_1_defaults_and_only_stricter_settings():
    pacing = BrowserPacing()
    assert (pacing.navigation_per_day, pacing.quiet_end_hour) == (150, 7)
    BrowserPacing(navigation_per_day=100, quiet_end_hour=8)
    for bad in ({'navigation_per_day': 151}, {'quiet_end_hour': 6}, {'navigation_per_day': 0}):
        with pytest.raises(ValidationError):
            BrowserPacing(**bad)


@pytest.mark.parametrize('hour,minute,paused', [(0, 0, True), (3, 0, True), (6, 59, True), (7, 0, False), (23, 59, False)])
def test_t9_2_3_night_pause_until_seven(tmp_path, clock, hour, minute, paused):
    clock['t'] = beijing(18, hour, minute)
    s = session(tmp_path)
    if paused:
        with pytest.raises(NeedsInput) as error:
            s.charge('navigate')
        assert error.value.reason == 'platform_budget' and error.value.retry_at == beijing(18, 7)
        assert not (s.account_directory / 'activity.json').exists()
    else:
        s.charge('navigate')
        day = json.loads((s.account_directory / 'activity.json').read_text())['day_navigations']
        assert day == {'date': '2026-12-18', 'count': 1}


def test_t9_4_daily_limit_pauses_until_tomorrow_seven(tmp_path, clock):
    s = session(tmp_path)
    write_activity(s, {'day_navigations': {'date': '2026-12-18', 'count': 149}})
    s.charge('navigate')
    assert json.loads((s.account_directory / 'activity.json').read_text())['day_navigations']['count'] == 150
    with pytest.raises(NeedsInput) as error:
        s.charge('navigate')
    assert error.value.reason == 'platform_budget' and error.value.retry_at == beijing(19, 7)
    state = json.loads((s.account_directory / 'activity.json').read_text())
    assert state['day_navigations']['count'] == 150 and len(state['navigation_times']) == 1
    # 非翻页操作不计入、也不受每日上限影响。
    s.metrics = None
    s.charge('read_product')


def test_t9_5_new_beijing_day_resets_the_count(tmp_path, clock):
    s = session(tmp_path)
    write_activity(s, {'day_navigations': {'date': '2026-12-18', 'count': 150}})
    clock['t'] = beijing(19, 7, 30)
    s.charge('navigate')
    assert json.loads((s.account_directory / 'activity.json').read_text())['day_navigations'] == {'date': '2026-12-19', 'count': 1}


def test_t9_6_measured_collection_exits_instead_of_waiting(tmp_path, clock, monkeypatch):
    s = session(tmp_path)
    s.metrics = object()
    write_activity(s, {'day_navigations': {'date': '2026-12-18', 'count': 150}})
    monkeypatch.setattr(s, 'wait_until', lambda due: pytest.fail('waited in-process for the daily limit'))
    monkeypatch.setattr(s, 'check_owner', lambda: None)
    with pytest.raises(browser_session.AccountPause) as error:
        s.before_collection_navigation('navigate')
    assert error.value.retry_at == beijing(19, 7)


def test_t9_7_no_browser_launch_during_night_pause(tmp_path, clock, monkeypatch):
    monkeypatch.setenv('VSA_TMALL_LIVE_ENABLED', '1')
    clock['t'] = beijing(18, 2)
    s = session(tmp_path)
    with pytest.raises(NeedsInput) as error:
        with s:
            pytest.fail('browser session opened during the night pause')
    assert error.value.reason == 'platform_budget' and error.value.retry_at == beijing(18, 7)
    assert s.playwright is None


def test_t9_9_manual_login_is_exempt(tmp_path, clock):
    clock['t'] = beijing(18, 3)
    s = browser_session.ChromiumSession({'account_id': 'daily', 'profile_directory': str(tmp_path / 'profile'),
        'session_directory': str(tmp_path / 'sessions')}, allow_login=True)
    write_activity(s, {'day_navigations': {'date': '2026-12-18', 'count': 150}})
    s.charge('navigate')
    assert json.loads((s.account_directory / 'activity.json').read_text())['day_navigations']['count'] == 150


@pytest.mark.parametrize('hours,requeued', [(20, True), (40, False)])
def test_t9_8_scheduler_requeues_overnight_pauses(tmp_path, monkeypatch, hours, requeued):
    from visual_style_agent.scheduler import Scheduler
    from visual_style_agent.worker import Worker
    from test_queue import submit
    root = tmp_path / 'queue'
    queue = Scheduler(root)
    worker = Worker(root)
    due = time.time() + hours * 3600
    ident = submit(queue, ['mock://catalog/A/shoes/one'], config={'platform_options': {'account_id': 'night'}})['runs'][0]['id']
    original = Worker.materialize

    def pause(self, agent, run):
        original(self, agent, run)
        raise NeedsInput('platform_budget', 'Account night pause', retry_at=due)
    monkeypatch.setattr(Worker, 'materialize', pause)
    try:
        result = worker.once()
        assert result['id'] == ident
        if requeued:
            assert result['status'] == 'queued' and result['next_run_at'] == due
        else:
            assert result['status'] == 'waiting_input'
    finally:
        worker.close()
        queue.close()


# ---------------------------------------------------------------- 10 旧出图入口停用

@pytest.fixture
def legacy_off(monkeypatch):
    monkeypatch.delenv('VSA_LEGACY_GENERATION', raising=False)


def run_count(service):
    return service.store.db.execute('SELECT COUNT(*) FROM runs').fetchone()[0]


def test_t10_1_legacy_generation_entrypoints_are_gone(tmp_path, legacy_off):
    from test_queue import submit
    service = Service(tmp_path / 'data')
    try:
        ident = submit(service.scheduler, ['mock://catalog/A/shoes/one'])['runs'][0]['id']
        before = run_count(service)
        version = service.store.version('run', ident)
        calls = [('/v1/workbench/skills/source/skill/generation', {}),
                 ('/v1/workbench/items/unknown/effects', {}),
                 ('/v1/generations', {}),
                 ('/v1/productions', {'url': ['mock://catalog/A/shoes/two'], 'config': {}, 'target_asset': 'asset'}),
                 (f'/v1/runs/{ident}/inputs', {'target_asset': 'asset', 'expected_version': version}),
                 ('/v1/batches', {'items': [{'kind': 'image', 'role': 'target', 'value': 'asset'}]})]
        for index, (path, body) in enumerate(calls):
            with pytest.raises(ServiceError) as error:
                service.write(path, body, f'legacy-{index}')
            assert error.value.status == 410 and '旧出图流程已停用' in str(error.value), path
        assert run_count(service) == before
        # T10.2：只学习、不带目标图的旧蒸馏照常受理。
        status, _ = service.write('/v1/productions', {'url': ['mock://catalog/A/shoes/two'], 'config': {}}, 'learning-only')
        assert status == 202
    finally:
        service.close()


def test_t10_3_cli_refuses_target_generation(tmp_path, legacy_off, capsys):
    from visual_style_agent.cli import main
    config = tmp_path / 'config.json'
    config.write_text(json.dumps(AgentConfig().model_dump()))
    target = tmp_path / 'target.png'
    Image.new('RGB', (8, 8)).save(target)
    code = main(['--data-dir', str(tmp_path / 'data'), 'production', 'mock://catalog/A/shoes/one', '--config', str(config),
                 '--target', str(target)])
    assert code == 2 and '旧出图流程已停用' in capsys.readouterr().err
    code = main(['--data-dir', str(tmp_path / 'data2'), 'create', '--config', str(config), '--target', str(target)])
    assert code == 2 and '旧出图流程已停用' in capsys.readouterr().err


def test_t10_4_5_pipeline_and_history_are_not_gated(legacy_off):
    from visual_style_agent import legacy_generation
    assert not legacy_generation.enabled()
    source = (PROJECT / 'src/visual_style_agent/service.py').read_text()
    pipeline = source[source.index("if len(parts)==5 and parts[:3]==['v1','workbench','pipeline']"):][:300]
    assert 'legacy_generation_gate' not in pipeline
    # 历史结果的读取（GET）不经过写入口，不受开关影响。
    assert 'legacy_generation' not in (PROJECT / 'src/visual_style_agent/pipeline_workbench.py').read_text()
    assert 'legacy_generation' not in (PROJECT / 'src/visual_style_agent/pipeline_generation.py').read_text()


def test_t10_6_skill_cards_have_no_generate_button():
    script = (PROJECT / 'src/visual_style_agent/workbench/business.js').read_text()
    assert '用此 Skill 生成</button>' not in script and 'data-action="skill-generate"' not in script


def test_t10_7_switch_restores_legacy_entrypoints(tmp_path, monkeypatch):
    monkeypatch.setenv('VSA_LEGACY_GENERATION', '1')
    service = Service(tmp_path / 'data')
    try:
        # 开关打开后请求进入旧逻辑（这里因来源任务不存在而报错），不再是 410。
        with pytest.raises(AgentError) as error:
            service.write('/v1/generations', {'source_run_id': 'missing', 'skill_hash': 'x'}, 'legacy-on')
        assert getattr(error.value, 'status', None) != 410 and '停用' not in str(error.value)
    finally:
        service.close()


# ---------------------------------------------------------------- 11 保存件导入

SEED = '1104300945757'
REFERENCES = ['1104300945801', '1104300945802', '1104300945803', '1104300945804', '1104300945805']


def link(pid):
    return f'https://detail.tmall.com/item.htm?id={pid}'


def saved_page(path, pid, *, shop='fixture', detail=True):
    from test_saved_pages import mhtml, page_html
    html = page_html(detail=detail, title=f'Fixture 款式 {pid}').replace('O1CN01', f'O1CN{pid}')
    if shop != 'fixture':
        html = html.replace('fixture.tmall.com', shop + '.tmall.com').replace('Fixture官方旗舰店', shop + '旗舰店')
    names = [f'O1CN{pid}{n}' for n in ('main.jpg', 'thumb1.jpg', 'detail1.jpg')]
    return mhtml(path, html, url=link(pid), saved=names)


def cdn_image(url, limit=25_000_000):
    color = hashlib.sha256(url.encode()).digest()[:3]
    out = BytesIO()
    Image.new('RGB', (64, 64), tuple(color)).save(out, 'PNG')
    return out.getvalue()


@pytest.fixture(scope='module')
def parsed(tmp_path_factory):
    """一次性离线解析全部夹具保存件（每件都启动断网浏览器），按文件哈希缓存给各用例复用。"""
    from visual_style_agent.saved_pages import saved_product
    root = tmp_path_factory.mktemp('saved-pages')
    files = {pid: saved_page(root / f'{pid}.mhtml', pid) for pid in [SEED, *REFERENCES]}
    files['other-shop'] = saved_page(root / 'other.mhtml', '1104300945806', shop='another')
    files['no-detail'] = saved_page(root / 'nodetail.mhtml', '1104300945807', detail=False)
    cache = {}
    for path in files.values():
        cache[hashlib.sha256(path.read_bytes()).hexdigest()] = saved_product(path, dataset=True)

    def parse(path, *, responses=None, dataset=False):
        result = cache[hashlib.sha256(Path(path).read_bytes()).hexdigest()]
        return result | {'saved_file': str(Path(path).resolve())}
    return files, parse


def folder(tmp_path, files, keys):
    target = tmp_path / 'saved'
    target.mkdir(exist_ok=True)
    for key in keys:
        shutil.copy(files[key], target / files[key].name)
    return target


def test_t11_1_6_import_creates_an_accountless_pipeline_collection(tmp_path, parsed):
    from visual_style_agent.saved_import import submit
    files, parse = parsed
    directory = folder(tmp_path, files, [SEED, *REFERENCES])
    service = Service(tmp_path / 'data')
    try:
        result = submit(service.store, directory, link(SEED), '外套', parse=parse)
        assert result['status'] == 'grouped' and result['run_id'] and len(result['pages']) == 6
        run = service.scheduler.run(result['run_id'])
        options = run['config']['platform_options']
        assert options['source_mode'] == 'saved_pages' and options['visual_pipeline'] == 1
        assert 'account_id' not in options and options['seed_category'] == '外套'
        assert run['stage_owner'] == 'collection' and run['status'] == 'queued'
        assert not any(key.startswith('account:') for key in service.scheduler.resources(run))
        manifest = json.loads(Path(options['saved_pages']).read_text())
        assert manifest['seed_product_id'] == SEED and [p['product_id'] for p in manifest['pages']][0] == SEED
        assert Path(options['saved_pages']).is_relative_to(service.store.root / 'intake' / 'saved-imports')
        again = submit(service.store, directory, link(SEED), '外套', parse=parse)
        assert (again['batch_id'], again['run_id']) == (result['batch_id'], result['run_id'])
    finally:
        service.close()


@pytest.mark.parametrize('keys,message', [
    ([SEED, *REFERENCES[:4]], '应有 6 个'),
    ([SEED, *REFERENCES, 'other-shop'], '应有 6 个'),
    ([SEED, *REFERENCES[:4], 'no-detail'], 'nodetail.mhtml：没有读到详情图'),
    ([SEED, *REFERENCES[:4], 'other-shop'], 'other.mhtml：与种子不是同一店铺'),
    ([*REFERENCES, 'other-shop'], '种子链接对应的商品不在'),
])
def test_t11_2_5_bad_batches_are_refused_whole(tmp_path, parsed, keys, message):
    from visual_style_agent.saved_import import prepare
    files, parse = parsed
    with pytest.raises(AgentError, match=message):
        prepare(tmp_path / 'data', folder(tmp_path, files, keys), link(SEED), parse=parse)
    assert not (tmp_path / 'data' / 'intake' / 'saved-imports').exists()


def worker_for(tmp_path):
    from visual_style_agent.storage import write_json
    from visual_style_agent.worker import Worker
    worker = Worker(tmp_path / 'data', collection_links=False)
    write_json(worker.root / 'auto-distill.json', AgentConfig(limits={'model_requests': 240, 'image_calls': 50, 'tool_calls': 100}).model_dump())
    return worker


def test_t11_7_8_collection_worker_archives_and_hands_off_without_browser(tmp_path, parsed, monkeypatch):
    from visual_style_agent import http_assets, tmall
    from visual_style_agent.pipeline_collection import read_receipt
    from visual_style_agent.pipeline_workers import KEY
    from visual_style_agent.saved_import import submit
    files, parse = parsed
    monkeypatch.setattr(tmall, 'SAVED_CDN_DELAY', (0, 0))
    downloads = []
    monkeypatch.setattr(http_assets, 'download', lambda url, limit=25_000_000: downloads.append(url) or cdn_image(url))
    monkeypatch.setattr(browser_session.ChromiumSession, '__init__', lambda *a, **k: pytest.fail('opened a browser session'))
    monkeypatch.delenv('VSA_TMALL_LIVE_ENABLED', raising=False)
    worker = worker_for(tmp_path)
    try:
        result = submit(worker.scheduler.store, folder(tmp_path, files, [SEED, *REFERENCES]), link(SEED), parse=parse)
        done = worker.once()
        assert done['id'] == result['run_id'] and done['status'] == 'completed', done
        store = worker.scheduler.store
        record = store.get(result['run_id'], KEY, 'result')
        assert record['state'] == 'collected'
        handoff = read_receipt(record['collection'])
        assert handoff['integrity']['passed'] and len(handoff['products']) == 6 and handoff['products'][0]['seed']
        reference = json.loads(Path(store.get(result['run_id'], 'reference_sets', 'complete')['manifest']).read_text())
        assert reference['source'] == 'saved_pages' and reference['canonical_ids'] == [SEED, *REFERENCES]
        # 原图都从 CDN 原地址下载，没有用保存件里的缩略图。
        assert len(downloads) == 6 * 4 and all(url.startswith('https://img.alicdn.com/') for url in downloads)
        distill = store.db.execute("SELECT id FROM runs WHERE json_extract(snapshot,'$.stage_owner')='distill'").fetchall()
        assert len(distill) == 1
        assert not (tmp_path / 'data' / 'platform-sessions' / 'accounts').exists()
    finally:
        worker.close()


def test_t11_9_changed_frozen_page_stops_collection(tmp_path, parsed, monkeypatch):
    from visual_style_agent import http_assets, tmall
    from visual_style_agent.saved_import import submit
    files, parse = parsed
    monkeypatch.setattr(tmall, 'SAVED_CDN_DELAY', (0, 0))
    monkeypatch.setattr(http_assets, 'download', lambda url, limit=25_000_000: cdn_image(url))
    worker = worker_for(tmp_path)
    try:
        result = submit(worker.scheduler.store, folder(tmp_path, files, [SEED, *REFERENCES]), link(SEED), parse=parse)
        manifest = Path(worker.scheduler.run(result['run_id'])['config']['platform_options']['saved_pages'])
        frozen = manifest.parent / f'{REFERENCES[2]}.mhtml'
        frozen.write_bytes(frozen.read_bytes() + b'\n')
        done = worker.once()
        assert done['id'] == result['run_id'] and done['status'] != 'completed'
        waiting = worker.scheduler.store.get(result['run_id'], 'waiting', 'current') or {}
        assert done['reason'] == 'needs_evidence' or waiting.get('reason') == 'needs_evidence', done
    finally:
        worker.close()


def test_t11_10_workbench_endpoint_and_form(tmp_path, parsed, monkeypatch):
    files, _ = parsed
    directory = folder(tmp_path, files, [SEED, *REFERENCES])
    service = Service(tmp_path / 'data')
    try:
        status, result = service.write('/v1/workbench/saved-imports', {'directory': str(directory), 'seed_url': link(SEED)}, 'import-1')
        assert status == 202 and result['run_id'] and result['batch']['id'] == result['batch_id']
        with pytest.raises(ServiceError) as error:
            service.write('/v1/workbench/saved-imports', {'directory': str(tmp_path / 'missing'), 'seed_url': link(SEED)}, 'import-2')
        assert error.value.status == 400 and '找不到保存件文件夹' in str(error.value)
        with pytest.raises(ServiceError, match='Unknown request fields'):
            service.write('/v1/workbench/saved-imports', {'directory': str(directory), 'seed_url': link(SEED), 'x': 1}, 'import-3')
    finally:
        service.close()
    page = (PROJECT / 'src/visual_style_agent/workbench/business.html').read_text()
    assert 'id="saved-import-form"' in page and 'saved-import-directory' in page and 'saved-import-seed' in page
    api = (PROJECT / 'src/visual_style_agent/api.py').read_text()
    assert "'/v1/workbench/saved-imports'" in api


def test_t11_10_workbench_form_submits_import(tmp_path, parsed):
    import threading
    from playwright.sync_api import expect, sync_playwright
    from visual_style_agent.api import APIServer
    from visual_style_agent.links import probe_url
    files, _ = parsed
    directory = folder(tmp_path, files, [SEED, *REFERENCES])
    service = Service(tmp_path / 'data')
    server = APIServer(service.store.root, port=0, token='test-p2', validator=probe_url)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(channel='chrome', headless=True)
            origin = f'http://127.0.0.1:{server.server_port}'
            page = browser.new_page(extra_http_headers={'Authorization': 'Bearer test-p2'})
            page.route('**/*', lambda route: route.continue_() if route.request.url.startswith(origin) else route.abort())
            page.goto(origin)
            page.locator('#saved-import summary').click()
            page.fill('#saved-import-directory', str(directory))
            page.fill('#saved-import-seed', link(SEED))
            with page.expect_response(lambda r: r.url.endswith('/v1/workbench/saved-imports'), timeout=120000) as sent:
                page.get_by_role('button', name='导入保存件').click()
            assert sent.value.status == 202, sent.value.text()
            expect(page.locator('#saved-import-status')).to_contain_text('已导入 6 个商品')
            run = sent.value.json()['run_id']
            assert service.scheduler.run(run)['config']['platform_options']['source_mode'] == 'saved_pages'
            page.fill('#saved-import-directory', str(tmp_path / 'missing'))
            page.get_by_role('button', name='导入保存件').click()
            expect(page.locator('#saved-import-error')).to_contain_text('找不到保存件文件夹')
            browser.close()
    finally:
        server.shutdown()
        service.close()
