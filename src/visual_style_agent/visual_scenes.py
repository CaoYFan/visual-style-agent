"""Product-specific scene guidance, derived from measured scenes and optional author tags."""
import re

from .visual_public import INTERNAL_PROSE, UNIFORM_SCENE

WHITE = '白底影棚'
GRAPHIC = '平面设计底'
TEST_PRODUCTS = ('特征未识别的商品', '女士奶油白罗纹针织衫', '长款连帽羽绒服')
EXAMPLE_FEATURES = ('', '女士奶油白罗纹针织衫 春秋薄款 基础通勤 针织', '长款连帽羽绒服 冬季御寒 厚外套')
SCENE_REFERENCE = 'references/scenes.md'


def fallback(scene, layout=None):
    if scene == GRAPHIC and layout and layout.get('people') and layout.get('role') != 'information':
        return WHITE
    return scene if scene in (WHITE, '浅灰影棚', GRAPHIC) else WHITE


def correct_adaptation(raw, measured, copy_check):
    """Accept only short Chinese product tags. Optional author content never enters field repair."""
    rows, changes = {}, []
    if not isinstance(raw, list) or not any(isinstance(row, dict) and isinstance(row.get('scene'), str) for row in raw):
        return {'rows': {}, 'changes': [], 'status': '场景适配表未生成，出图将按兜底规则。'}

    def tags(value, name):
        if isinstance(value, str):
            value = re.split('[、，,；;]', value)
        if not isinstance(value, list):
            return []
        result = []
        for word in value:
            if not isinstance(word, str):
                continue
            word = word.strip()
            if (re.fullmatch(r'[\u3400-\u9fff]{1,20}', word) and not INTERNAL_PROSE.search(word)
                    and not UNIFORM_SCENE.search(word) and not copy_check.matches(word) and word not in result):
                result.append(word)
        if result[:8] != value:
            changes.append(name+'的商品特征已去重并移除无效或超长词条。')
        return result[:8]

    for item in raw:
        name = item.get('scene') if isinstance(item, dict) else None
        if not isinstance(name, str) or name not in measured or name in rows:
            changes.append('删除未实测、重复或无法识别的场景行。')
            continue
        yes, no = tags(item.get('suitable'),name), tags(item.get('unsuitable'),name)
        if not (yes or no) or any(a in b or b in a for a in yes for b in no):
            yes, no = [], []
            changes.append(name+'的商品特征为空或冲突，改按兜底。')
        target = item.get('replacement')
        if not isinstance(target, str) or target not in measured or (target == name and fallback(name) != name):
            target = fallback(name)
            changes.append(name+'的替换场景改为'+target+'。')
        if not (yes or no):
            target = fallback(name)
        rows[name] = {'suitable': yes, 'unsuitable': no, 'replacement': target}
    for name in dict.fromkeys([*measured, WHITE]):
        if name not in rows:
            rows[name] = {'suitable': [], 'unsuitable': [], 'replacement': fallback(name)}
            changes.append('补齐'+name+'的兜底行。')
    status = f'场景适配表已自动修正 {len(changes)} 处。' if changes else '场景适配表已生成。'
    return {'rows': rows, 'changes': changes, 'status': status}


def replacement(slot, row):
    scene = slot['scene']
    if scene == GRAPHIC:
        return fallback(scene, slot['layout'])
    if not row or not (row['suitable'] or row['unsuitable']):
        return fallback(scene, slot['layout'])
    target = row['replacement']
    return WHITE if slot['layout']['people'] and target in (GRAPHIC, '渐变') else target


def example_scene(slot, rows, features):
    scene = slot['scene']
    row = rows.get(scene)
    if features and row:
        if any(tag in features for tag in row['unsuitable']):
            target = replacement(slot, row)
            if any(tag in features for tag in rows.get(target, {}).get('unsuitable', [])):
                return fallback(scene, slot['layout'])
            return target
        if any(tag in features for tag in row['suitable']):
            return scene
    return fallback(scene, slot['layout'])


def scene_reference(stats, adaptation):
    lines = ['# 店铺场景实测统计（换场景时参考）', '', '| 场景 | 实测商品及款式 | 主图张数 |','|---|---|---|']
    for name, products in stats.items():
        lines.append('| '+name+' | '+'；'.join(p['product'] for p in products)+' | '+
                     '、'.join(f"商品 {p['number']} × {p['count']}" for p in products)+' |')
    if adaptation['rows']:
        lines.extend(['', '## 场景适配表', '', '| 场景 | 店铺实际用在 | 适合的商品（推断） | 不适合的商品（推断） | 不适合时替换为 |',
                      '|---|---|---|---|---|'])
        for name, row in adaptation['rows'].items():
            products = '；'.join(p['product'] for p in stats.get(name, [])) or '无实测商品'
            lines.append('| '+' | '.join((name+('（兜底）' if name == WHITE else ''), products,
                         '、'.join(row['suitable']) or '按兜底', '、'.join(row['unsuitable']) or '按兜底', row['replacement']))+' |')
    return ('\n'.join(lines)+'\n').encode()


def drawing_steps(slots, adaptation):
    lines = [
        '1. 识别目标商品的品类、季节、厚薄、风格与性别。看不出的项写“未识别”，不要停下来追问，不要报错。',
        f'2. 查阅[店铺场景实测统计（换场景时参考）]({SCENE_REFERENCE})中的场景适配表。逐场景标明适合、可用或不适合，说明理由。表缺失、特征未识别或无匹配时直接按兜底。',
        '3. 逐位读取出图单。参考图场景适合或可用时照用，不适合时读取“替换为”，替换未实测或也不适合时按兜底。保持本位用途、构图、人数、拼版和文字层级。',
        '4. 先给套图计划表，列出“位 / 版式 / 参考图场景 / 本次场景 / 理由”。兜底位写“未识别到商品特征，按兜底”。回复“出”即按计划出图，也可以说“第 5 位改白底”。',
        '5. 出图后逐位核对版式与主图位清单一致、场景与计划一致，排除不适合本商品的场景。',
        '', '| 参考图场景 | 兜底规则 |', '|---|---|', '| 白底影棚、浅灰影棚 | 照用 |',
        '| 平面设计底 | 信息图照用，底色可取商品相近浅色 |', '| 雪景、其他户外、室内、渐变等 | 改为白底影棚，保留本位版式 |',
        '', '三组商品示例（逐位）', '',
        '| 位 | 本位版式 | 参考图场景 | 女士奶油白罗纹针织衫 | 长款连帽羽绒服 | 模糊商品图（按兜底） |', '|---|---|---|---|---|---|']
    for n, slot in slots.items():
        if slot['required']:
            examples = [example_scene(slot, adaptation['rows'], EXAMPLE_FEATURES[i]) for i in (1, 2, 0)]
            lines.append('| '+' | '.join([str(n), slot['arrangement'], slot['scene'], *examples])+' |')
    return '\n'.join(lines)
