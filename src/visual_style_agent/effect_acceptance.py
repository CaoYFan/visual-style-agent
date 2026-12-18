"""验收 Worker 的出图效果验收：Skill 通过验收后，用一个非种子商品实际出图，先做自动检查，再由人工打分给出结论。

自动检查只做能确定判断的事（文件、尺寸、空白图、商品主色是否大体保留）；商品结构、纹理、标识和风格
是否达标由人工按固定量表打分。自动检查不通过，或任一保真维度低于及格线，效果验收都不通过。
"""
from __future__ import annotations

import math
from pathlib import Path

from PIL import Image, ImageStat

from .domain import AgentError
from .pipeline_collection import freeze_file, read_receipt
from .storage import digest, file_hash

FIDELITY_DIMENSIONS = ('颜色', '结构', '纹理', '标识')
STYLE_DIMENSIONS = ('构图', '光影', '人物', '版式')
DIMENSIONS = FIDELITY_DIMENSIONS + STYLE_DIMENSIONS
PASS_MEAN = 3.5          # 全部图片、全部维度的平均分及格线（1～5 分）
FIDELITY_FLOOR = 3       # 任一图片的任一保真维度低于此分即不通过
COLOR_DELTA_E_LIMIT = 20.0
BLANK_STDDEV = 3.0


def effect_target(data):
    """选效果验收的目标商品：优先非种子、与种子不同品类的商品，取它的第一张主图。"""
    products = data['products']
    seed = products[0]
    ordered = sorted(products[1:], key=lambda p: p['category'] == seed['category']) or [seed]
    for product in ordered:
        row = next((r for r in data['occurrences'] if r['product_id'] == product['id'] and r['region'] == 'main'), None)
        if row:
            asset = data['assets'][row['sha256']]
            return {'path': asset['path'], 'sha256': row['sha256']}, product['category'], product['id'] == seed['id']
    raise AgentError('采集结果里没有可用作效果验收的主图')


def _lab(rgb):
    def linear(c):
        c = c / 255
        return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4
    r, g, b = (linear(c) for c in rgb)
    x = (0.4124 * r + 0.3576 * g + 0.1805 * b) / 0.95047
    y = 0.2126 * r + 0.7152 * g + 0.0722 * b
    z = (0.0193 * r + 0.1192 * g + 0.9505 * b) / 1.08883
    f = lambda t: t ** (1 / 3) if t > 0.008856 else 7.787 * t + 16 / 116
    return 116 * f(y) - 16, 500 * (f(x) - f(y)), 200 * (f(y) - f(z))


def _palette(image, colors):
    small = image.convert('RGB').resize((128, 128))
    quantized = small.quantize(colors)
    palette = quantized.getpalette()
    counts = sorted(quantized.getcolors(), reverse=True)
    return [(count, tuple(palette[index * 3:index * 3 + 3])) for count, index in counts]


def main_color(image):
    """目标图的商品主色：去掉接近白、灰、黑的背景色后占比最大的颜色。"""
    for count, rgb in _palette(image, 8):
        lightness, a, b = _lab(rgb)
        if math.hypot(a, b) >= 8 or 15 < lightness < 92:
            return rgb
    return _palette(image, 8)[0][1]


def color_delta(target, output):
    """输出图中与目标主色最接近的颜色的 ΔE（CIE76）。只作粗检，细节交给人工打分。"""
    want = _lab(main_color(target))
    return min(math.dist(want, _lab(rgb)) for _, rgb in _palette(output, 12))


def auto_checks(batch, target, width, height):
    with Image.open(target['path']) as source:
        target_image = source.convert('RGB')
    rows = []
    for slot in batch['slots']:
        row = {'position': slot['position'], 'checks': {}}
        if slot.get('state') != 'ready':
            row['checks']['generated'] = {'passed': False, 'reason': slot.get('reason') or '该图位没有出图'}
            rows.append(row | {'passed': False})
            continue
        output = slot['output']
        path = Path(output['path'])
        if not path.is_file() or file_hash(path) != output['sha256']:
            row['checks']['file'] = {'passed': False, 'reason': '图片文件缺失或与回执不符'}
            rows.append(row | {'passed': False})
            continue
        with Image.open(path) as image:
            image = image.convert('RGB')
            row['checks']['size'] = {'passed': image.size == (width, height), 'value': list(image.size)}
            spread = max(ImageStat.Stat(image.convert('L')).stddev)
            row['checks']['not_blank'] = {'passed': spread > BLANK_STDDEV, 'value': round(spread, 2)}
            delta = color_delta(target_image, image)
            row['checks']['product_color'] = {'passed': delta <= COLOR_DELTA_E_LIMIT, 'delta_e': round(delta, 2),
                                              'limit': COLOR_DELTA_E_LIMIT}
        rows.append(row | {'passed': all(c['passed'] for c in row['checks'].values()), 'output': output})
    return rows


def build_report(directory, run_id, version, target, category, from_seed, batch, width, height):
    rows = auto_checks(batch, target, width, height)
    report = {'run_id': run_id, 'skill_sha256': version, 'target': target, 'category': category,
              'target_is_seed_product': from_seed, 'batch_hash': batch['hash'], 'images': rows,
              'auto_passed': bool(rows) and all(r['passed'] for r in rows),
              'rubric': {'fidelity': list(FIDELITY_DIMENSIONS), 'style': list(STYLE_DIMENSIONS), 'scale': [1, 5],
                         'pass_mean': PASS_MEAN, 'fidelity_floor': FIDELITY_FLOOR},
              'status': 'awaiting_scores'}
    return freeze_file(Path(directory) / 'effect-report.json', report)


def score(report_receipt, body, directory):
    """校验人工打分并给出效果验收结论；结论文件一经写入不可改，重打分需要新的效果验收。"""
    report = read_receipt(report_receipt)
    if body.get('hash') != report_receipt['sha256']:
        raise AgentError('效果报告已变化，请刷新后再打分')
    scorer = body.get('scorer')
    if not isinstance(scorer, str) or not 1 <= len(scorer.strip()) <= 64:
        raise AgentError('请填写打分人')
    rows = body.get('scores')
    images = {r['position'] for r in report['images'] if r.get('output')}
    if not isinstance(rows, list) or {r.get('position') for r in rows if isinstance(r, dict)} != images or len(rows) != len(images):
        raise AgentError('需要为每张已出图的图位各打一次分')
    clean = []
    for row in rows:
        values = {k: row.get(k) for k in DIMENSIONS}
        if set(row) - {'position', 'note', *DIMENSIONS} or any(type(v) is not int or not 1 <= v <= 5 for v in values.values()):
            raise AgentError('每个维度须为 1～5 的整数分')
        note = row.get('note', '')
        if not isinstance(note, str) or len(note) > 500:
            raise AgentError('备注不超过 500 字')
        clean.append({'position': row['position'], **values, 'note': note})
    all_scores = [r[k] for r in clean for k in DIMENSIONS]
    mean = sum(all_scores) / len(all_scores) if all_scores else 0
    weak = [{'position': r['position'], 'dimension': k, 'score': r[k]} for r in clean for k in FIDELITY_DIMENSIONS
            if r[k] < FIDELITY_FLOOR]
    reasons = []
    if not report['auto_passed']:
        reasons.append('自动检查未通过')
    if mean < PASS_MEAN:
        reasons.append(f'人工平均分 {mean:.2f} 低于 {PASS_MEAN}')
    if weak:
        reasons.append('保真维度低于 %d 分：%s' % (FIDELITY_FLOOR, '、'.join(f"第 {w['position']} 位{w['dimension']}" for w in weak)))
    verdict = {'report_sha256': report_receipt['sha256'], 'skill_sha256': report['skill_sha256'], 'scorer': scorer.strip(),
               'scores': sorted(clean, key=lambda r: r['position']), 'mean': round(mean, 3), 'fidelity_failures': weak,
               'passed': not reasons, 'reasons': reasons}
    path = Path(directory) / 'effect-verdict.json'
    if path.exists():
        raise AgentError('该效果验收已经打过分')
    return freeze_file(path, verdict | {'verdict_sha256': digest(verdict)})


def public_view(receipt, verdict_receipt=None):
    report = read_receipt(receipt)
    view = {'hash': receipt['sha256'], 'status': report['status'], 'auto_passed': report['auto_passed'],
            'category': report['category'], 'target_is_seed_product': report['target_is_seed_product'],
            'rubric': report['rubric'],
            'images': [{k: v for k, v in r.items() if k != 'output'} for r in report['images']]}
    if verdict_receipt:
        verdict = read_receipt(verdict_receipt)
        view.update(status='scored', verdict={k: verdict[k] for k in ('scorer', 'mean', 'passed', 'reasons', 'scores')})
    return view
