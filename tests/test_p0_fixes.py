"""P0 修复的验收用例，编号对应 docs/p0-fixes-acceptance.md。"""
import json
from unittest.mock import patch

import pytest

from test_effect_acceptance import scores
from test_pipeline_workers import album, fixture_pipeline
from visual_style_agent.domain import AgentConfig
from visual_style_agent.pipeline_collection import read_receipt
from visual_style_agent.pipeline_workbench import overview
from visual_style_agent.pipeline_workers import KEY, enqueue
from visual_style_agent.service import Service, ServiceError
from visual_style_agent.storage import write_json
from visual_style_agent.worker import Worker

PREFIX = '/v1/workbench/pipeline/'


def view(svc, ident):
    return next(r for r in overview(svc.store, False) if r['id'] == ident)


# —— 2. 补配置后可以续跑蒸馏 —— #

def test_collected_without_config_can_resume_distill(tmp_path):
    receipt = album(tmp_path)
    worker = Worker(tmp_path / 'data', collection_links=False)
    svc = Service(worker.root)
    config = AgentConfig(limits={'model_requests': 240, 'image_calls': 50, 'tool_calls': 100}, acceptance_render=0)
    batch = worker.scheduler.intake.submit({'items': ['mock://catalog/Sample/apparel/one'], 'config': config.model_dump()})
    ident = worker.scheduler.batch(batch)['runs'][0]['id']
    with worker.scheduler.store.transaction():
        worker.scheduler.store.db.execute('UPDATE runs SET snapshot=? WHERE id=?',
            (json.dumps(worker.scheduler.snapshot(worker.scheduler.run(ident)) | {'stage_owner': 'collection'}), ident))

    def collected(store, run, session):
        store.create(ident, run['config'], {'queue_run': ident, 'seed': 'fixture', 'target': None, 'batch_inputs': []})
        store.put(ident, 'reference_sets', 'complete', receipt)
        return {'status': 'completed'}

    with patch('visual_style_agent.collection_recovery.collect_only', collected):
        runs = worker.drain()
        # T2.1 没有 auto-distill.json：停在采集完整，不排蒸馏，工作台显示「开始蒸馏」。
        assert [(r['stage_owner'], r['status']) for r in runs] == [('collection', 'completed')]
        assert svc.store.get(ident, KEY, 'result')['state'] == 'collected'
        assert view(svc, ident)['can_distill'] is True
        # T2.2 配置仍缺失时拒绝。
        with pytest.raises(ServiceError, match='auto-distill.json') as error:
            svc.write(PREFIX + ident + '/distill', {}, 'no-config')
        assert error.value.status == 409
        # T2.3 补上配置后排入蒸馏，并能一路跑到验收。
        write_json(worker.root / 'auto-distill.json', config.model_dump())
        status, first = svc.write(PREFIX + ident + '/distill', {}, 'resume-1')
        assert status == 202
        # T2.4 重复调用返回同一个蒸馏运行。
        assert svc.write(PREFIX + ident + '/distill', {}, 'resume-2')[1] == first
        assert view(svc, ident)['can_distill'] is False
        later = worker.drain()
    assert [(r['stage_owner'], r['status']) for r in later] == [('distill', 'completed'), ('acceptance', 'completed')]
    assert later[0]['id'] == first['run_id']
    assert svc.store.get(later[1]['id'], KEY, 'result')['state'] == 'skill_accepted'


# —— 3. 失败后可以人工重新蒸馏 —— #

def test_manual_redistill_after_automatic_retries_run_out(tmp_path, monkeypatch):
    from visual_style_agent.pi_runtime import PiRuntime
    with fixture_pipeline(tmp_path) as (svc, worker, runs, *_):
        original = PiRuntime.run

        def flawed(runtime, key, task, payload):
            answer = original(runtime, key, task, payload)
            return answer | {'second': answer['first']} if task == 'visual_grade' else answer

        monkeypatch.setattr(PiRuntime, 'run', flawed)
        source = runs[-1]
        snapshot = {k: source['snapshot'][k] for k in ('collection_run', 'collection', 'distilled')} | {'attempt': 0, 'revision': 10}
        with svc.store.transaction():
            enqueue(svc.store, source, 'acceptance', source['config'], snapshot)
        blocked = worker.drain()[-1]
        rec = svc.store.get(blocked['id'], KEY, 'result')
        assert rec['state'] == 'skill_blocked' and view(svc, blocked['id'])['can_redistill'] is True
        # T3.1 人工重新蒸馏：带上一版 Skill 和验收意见。
        status, body = svc.write(PREFIX + blocked['id'] + '/redistill', {}, 'manual-1')
        assert status == 202
        new = svc.scheduler.run(body['run_id'])
        snap = new['snapshot']
        assert snap['stage_owner'] == 'distill' and snap['attempt'] == 2 and snap['manual_from'] == blocked['id']
        assert snap['previous'] == blocked['snapshot']['distilled'] and snap['feedback'] == rec['feedback']
        assert snap['revision'] == blocked['snapshot']['revision'] + 1
        # T3.4 重复调用返回同一个蒸馏运行。
        assert svc.write(PREFIX + blocked['id'] + '/redistill', {}, 'manual-2')[1] == body
        assert view(svc, blocked['id'])['can_redistill'] is False
        # T3.2 人工重蒸后验收再被拒：直接 skill_blocked，不再自动重蒸。
        again = worker.drain()
        assert [svc.store.get(r['id'], KEY, 'result')['state'] for r in again] == ['distilled', 'skill_blocked']
        # T3.5 已通过的运行不能重新蒸馏。
        with pytest.raises(ServiceError, match='重新蒸馏') as error:
            svc.write(PREFIX + runs[2]['id'] + '/redistill', {}, 'accepted')
        assert error.value.status == 409


def test_redistill_after_failed_effect_scores_targets_weak_slots(tmp_path):
    with fixture_pipeline(tmp_path, render=3) as (svc, worker, runs, *_):
        effect = runs[3]
        current = view(svc, effect['id'])['effect']
        body = {'hash': current['hash'], 'scorer': '甲', 'scores': scores(current, 4, {2: {'纹理': 2}})}
        svc.write(PREFIX + effect['id'] + '/effect-score', body, 'score')
        assert svc.store.get(effect['id'], KEY, 'result')['state'] == 'effect_failed'
        # T3.3 意见来源为 effect，图位包含保真不达标的第 2 位。
        _, result = svc.write(PREFIX + effect['id'] + '/redistill', {}, 'effect-redistill')
        snap = svc.scheduler.run(result['run_id'])['snapshot']
        request = read_receipt(snap['feedback'])
        assert request['source'] == 'effect' and 2 in request['slots'] and '第 2 位纹理' in request['reason']
        assert snap['previous'] == effect['snapshot']['distilled'] and snap['attempt'] == 2


# —— 3 / 4. 重新提交链接与品类冲突 —— #

def test_resubmission_after_collection_ends_and_category_conflict(tmp_path, monkeypatch):
    from visual_style_agent.workbench_collection import row_for
    with fixture_pipeline(tmp_path) as (svc, worker, runs, *_):
        monkeypatch.setenv('VSA_TMALL_LIVE_ENABLED', '1')
        url = 'https://detail.tmall.com/item.htm?id=1104300945757'
        _, first = svc.write('/v1/workbench/collections', {'url': url, 'pipeline_version': 4, 'category': '打底衫'}, 'first')
        item = first['items'][0]['id']
        # T3.7 / T4.1 / T4.2 排队中：同品类或不带品类算重复。
        assert svc.write('/v1/workbench/collections', {'url': url, 'pipeline_version': 4, 'category': '打底衫'}, 'same')[1]['duplicate']
        assert svc.write('/v1/workbench/collections', {'url': url, 'pipeline_version': 4}, 'none')[1]['duplicate']
        # T4.3 品类不同：明确拒绝，并说明已有任务的品类。
        with pytest.raises(ServiceError, match='打底衫') as error:
            svc.write('/v1/workbench/collections', {'url': url, 'pipeline_version': 4, 'category': '卫衣'}, 'other')
        assert error.value.status == 409
        # T3.6 采集结束后再提交：新建任务。
        with svc.store.transaction():
            svc.store.db.execute("UPDATE batch_items SET status='grouped',run_id=? WHERE id=?", (runs[0]['id'], item))
        assert svc.store.db.execute('SELECT status FROM runs WHERE id=?', (runs[0]['id'],)).fetchone()['status'] == 'completed'
        _, again = svc.write('/v1/workbench/collections', {'url': url, 'pipeline_version': 4, 'category': '卫衣'}, 'again')
        assert not again.get('duplicate') and again['items'][0]['id'] != item
        config = json.loads(row_for(svc.store, again['items'][0]['id'])['request'])['config']
        assert config['platform_options']['seed_category'] == '卫衣'


# —— 5. 验收默认出 3 张图 —— #

def test_effect_acceptance_renders_three_by_default(tmp_path):
    # T5.1 不写 acceptance_render：效果验收出 3 张图。
    with fixture_pipeline(tmp_path, render=None) as (svc, worker, runs, *_):
        effect = runs[3]
        assert effect['snapshot']['phase'] == 'effect' and effect['snapshot']['total'] == 3
        assert len(svc.store.records(effect['id'], 'image_operations')) == 3


def test_acceptance_render_serialization():
    # T5.3 不写时序列化结果不含该字段（配置哈希不变）；写 0 时保留，表示明确不出图。
    assert 'acceptance_render' not in AgentConfig().model_dump()
    assert AgentConfig(acceptance_render=0).model_dump()['acceptance_render'] == 0
    assert AgentConfig.model_validate(AgentConfig().model_dump()).acceptance_render is None


def test_workbench_shows_redistill_button_and_queues_run(tmp_path):
    # 工作台：效果验收不通过后，流水线进度里出现「重新蒸馏」，确认后排入蒸馏运行。
    import threading
    from playwright.sync_api import expect, sync_playwright
    from visual_style_agent.api import APIServer
    from visual_style_agent.links import probe_url
    with fixture_pipeline(tmp_path, render=3) as (svc, worker, runs, *_):
        effect = runs[3]
        current = view(svc, effect['id'])['effect']
        svc.write(PREFIX + effect['id'] + '/effect-score',
                  {'hash': current['hash'], 'scorer': '甲', 'scores': scores(current, 2)}, 'low')
        server = APIServer(svc.store.root, port=0, token='test-p0', validator=probe_url)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            with sync_playwright() as p:
                browser = p.chromium.launch(channel='chrome', headless=True)
                origin = f'http://127.0.0.1:{server.server_port}'
                page = browser.new_page(extra_http_headers={'Authorization': 'Bearer test-p0'})
                page.route('**/*', lambda route: route.continue_() if route.request.url.startswith(origin) else route.abort())
                page.on('dialog', lambda dialog: dialog.accept())
                page.goto(origin)
                row = page.locator(f'#pipeline-stages [data-stage-run="{effect["id"]}"]')
                expect(row).to_contain_text('效果验收未通过')
                with page.expect_response(lambda r: r.url.endswith('/redistill')) as sent:
                    row.get_by_role('button', name='重新蒸馏').click()
                assert sent.value.status == 202, sent.value.text()
                queued = sent.value.json()['run_id']
                assert svc.scheduler.run(queued)['snapshot']['manual_from'] == effect['id']
                page.reload()
                expect(page.locator(f'#pipeline-stages [data-stage-run="{effect["id"]}"]').get_by_role('button', name='重新蒸馏')).to_have_count(0)
                browser.close()
        finally:
            server.shutdown()
