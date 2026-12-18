"""验收 Worker 的出图效果验收：Skill 通过后自动出图 → 自动检查 → 人工打分出结论。"""
from pathlib import Path

import pytest
from PIL import Image

from test_pipeline_workers import fixture_pipeline
from visual_style_agent.effect_acceptance import auto_checks, color_delta, main_color, score
from visual_style_agent.domain import AgentError
from visual_style_agent.pipeline_collection import read_receipt
from visual_style_agent.pipeline_workers import KEY
from visual_style_agent.service import ServiceError
from visual_style_agent.storage import file_hash

DIMS = ('颜色', '结构', '纹理', '标识', '构图', '光影', '人物', '版式')


def scores(view, value=4, override=None):
    rows = []
    for image in view['images']:
        row = {'position': image['position'], **{k: value for k in DIMS}}
        row.update((override or {}).get(image['position'], {}))
        rows.append(row)
    return rows


def test_accepted_skill_renders_checks_and_waits_for_human_scores(tmp_path):
    with fixture_pipeline(tmp_path, render=3) as (svc, worker, runs, collect, draft, publish, root):
        effect = runs[3]
        assert effect['snapshot']['phase'] == 'effect' and effect['snapshot']['publication'] == runs[2]['id']
        # 目标图取自非种子、与种子不同品类的商品（种子是外套）。
        assert effect['snapshot']['category'] != '外套' and not effect['snapshot']['target_is_seed_product']
        result = svc.store.get(effect['id'], KEY, 'result')
        assert result['state'] == 'effect_review' and len(result['batch']['slots']) == 3
        assert len(svc.store.records(effect['id'], 'image_operations')) == 3
        report = read_receipt(result['effect'])
        assert report['status'] == 'awaiting_scores' and {r['position'] for r in report['images']} == {1, 2, 3}
        assert all({'size', 'not_blank', 'product_color'} <= set(r['checks']) for r in report['images'] if r.get('output'))

        prefix = '/v1/workbench/pipeline/' + effect['id'] + '/effect-score'
        from visual_style_agent.pipeline_workbench import overview
        view = next(r for r in overview(svc.store, False) if r['id'] == effect['id'])['effect']
        assert view['status'] == 'awaiting_scores' and view['hash'] == result['effect']['sha256']
        with pytest.raises(ServiceError, match='报告已变化'):
            svc.write(prefix, {'hash': 'stale', 'scorer': '甲', 'scores': scores(view)}, 'stale')
        with pytest.raises(ServiceError, match='每张'):
            svc.write(prefix, {'hash': view['hash'], 'scorer': '甲', 'scores': scores(view)[:1]}, 'partial')
        # 平均分及格但第 2 位纹理只有 2 分：保真维度不达标，效果验收不通过。
        body = {'hash': view['hash'], 'scorer': '甲', 'scores': scores(view, 4, {2: {'纹理': 2}})}
        status, verdict = svc.write(prefix, body, 'score-1')
        assert status == 200 and verdict['status'] == 'scored'
        expected = report['auto_passed']
        assert verdict['verdict']['passed'] is False and any('第 2 位纹理' in r for r in verdict['verdict']['reasons'])
        assert svc.store.get(effect['id'], KEY, 'result')['state'] == 'effect_failed'
        with pytest.raises(ServiceError):
            svc.write(prefix, body | {'scorer': '乙'}, 'score-2')  # 结论写入后不可改
        assert expected in (True, False)


def test_no_render_configured_means_no_image_cost(tmp_path):
    with fixture_pipeline(tmp_path, render=0) as (svc, worker, runs, *_):
        assert len(runs) == 3 and not any(svc.store.records(r['id'], 'image_operations') for r in runs)


def test_auto_checks_and_scoring_rules(tmp_path):
    target = tmp_path / 'target.png'
    img = Image.new('RGB', (64, 64), 'white')
    img.paste((200, 30, 30), (16, 8, 48, 56))
    img.save(target)
    assert main_color(img) == (200, 30, 30) or color_delta(img, img) < 5
    good, wrong, blank = tmp_path / 'good.png', tmp_path / 'wrong.png', tmp_path / 'blank.png'
    out = Image.new('RGB', (32, 32), (230, 230, 220)); out.paste((198, 34, 32), (8, 4, 24, 28)); out.save(good)
    out = Image.new('RGB', (32, 32), (230, 230, 220)); out.paste((30, 60, 200), (8, 4, 24, 28)); out.save(wrong)
    Image.new('RGB', (32, 32), 'gray').save(blank)
    slot = lambda n, p: {'position': n, 'state': 'ready', 'output': {'path': str(p), 'sha256': file_hash(p)}}
    batch = {'slots': [slot(1, good), slot(2, wrong), slot(3, blank), {'position': 4, 'state': 'pending_distill', 'reason': '缺规则'}]}
    rows = {r['position']: r for r in auto_checks(batch, {'path': str(target)}, 32, 32)}
    assert rows[1]['passed']
    assert not rows[2]['checks']['product_color']['passed']
    assert not rows[3]['checks']['not_blank']['passed']
    assert not rows[4]['passed'] and rows[4]['checks']['generated']['reason'] == '缺规则'


def test_score_passes_only_with_auto_pass_mean_and_fidelity_floor(tmp_path):
    from visual_style_agent.pipeline_collection import freeze_file
    report = {'skill_sha256': 'v', 'auto_passed': True, 'images': [{'position': 1, 'output': {'path': 'a'}}, {'position': 2, 'output': {'path': 'b'}}]}
    receipt = freeze_file(tmp_path / 'effect-report.json', report)
    rows = [{'position': n, **{k: 4 for k in DIMS}} for n in (1, 2)]
    verdict = read_receipt(score(receipt, {'hash': receipt['sha256'], 'scorer': '甲', 'scores': rows}, tmp_path))
    assert verdict['passed'] and verdict['mean'] == 4
    other = tmp_path / 'b'; other.mkdir()
    receipt = freeze_file(other / 'effect-report.json', report | {'auto_passed': False})
    verdict = read_receipt(score(receipt, {'hash': receipt['sha256'], 'scorer': '甲', 'scores': rows}, other))
    assert not verdict['passed'] and verdict['reasons'] == ['自动检查未通过']
    with pytest.raises(AgentError, match='1～5'):
        third = tmp_path / 'c'; third.mkdir()
        r = freeze_file(third / 'effect-report.json', report)
        score(r, {'hash': r['sha256'], 'scorer': '甲', 'scores': [rows[0] | {'颜色': 6}, rows[1]]}, third)
