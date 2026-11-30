"""Render the store-facing documents from the validated runtime package."""
from pathlib import Path

from .storage import canonical
from .store_skill_quality import DIMENSIONS
from .store_skill_slots import build_slot_blueprint, VIEW_LABELS


def packaged_scripts():
    names = {'inspect_images':'skill_detect_angles','check_missing_angles':'skill_check_missing_angles',
             'name_outputs':'skill_output_names'}
    return {'scripts/'+name+'.py':Path(__file__).with_name(source+'.py').read_bytes() for name,source in names.items()}


def branch_items(rule):
    for key,value in (rule.get('conditions') or {}).items():
        if isinstance(value,dict):yield from value.items()
        else:yield key,value


def condition_lines(rule):
    from .domain import BACKGROUND_LABELS, LIGHT_LABELS
    labels=BACKGROUND_LABELS | LIGHT_LABELS
    return [labels[k]+'时'+v for k,v in sorted(branch_items(rule))]


def rule_line(rule):
    context = '，'.join(v for v in (rule.get('slot_role'), rule.get('condition')) if v)
    params = '，'.join(f'{key} {lo:g}–{hi:g}' for key,(lo,hi) in (rule.get('params') or {}).items())
    supplement = '；'.join(v for v in (context, params, *condition_lines(rule), *rule.get('exceptions', [])) if v)
    return '- ' + rule['instruction'] + ('（' + supplement + '）' if supplement else '') + '〔商品 ' + '、'.join(map(str,rule['evidence'])) + '〕'


def render_store_skill(loaded, numbers, rules, recipes, excluded, naming, feedback, fields, *, slot_data=None):
    from .codex_skill import store_entry
    index = {p['id']:p for p in loaded['reference_index']}
    categories = sorted({r['categories'][0] for r in rules if r['layer']=='category' and r['certainty']=='确定'})
    covered = sorted({p['category'] for p in index.values()})
    general_only = sorted(set(covered)-set(categories))
    uncertain = sorted(set(DIMENSIONS) - {r['dimension'] for r in rules if r['certainty']=='确定'})
    meta = fields['metadata']
    fields['description'] = (meta['source_shop'] + '店铺风格的' + '、'.join(covered) +
                             '电商主图、详情套图与图位规划。为自有商品复用该店铺的构图、光影、标签层级和图序时使用。')[:300]
    meta.update(categories=categories, uncertain_dimensions=uncertain)
    blueprint, albums, files = slot_data or build_slot_blueprint(loaded, numbers, rules, recipes)
    def md(path, lines):
        files[path] = ('\n'.join(lines) + '\n').encode()
    def data(path, value):
        files[path] = canonical(value).encode()
    data('references/slots.json', blueprint)
    if albums:
        data('references/evidence/albums.json', albums)
    data('references/rules.json', {'rules':rules,'recipes':recipes,'single_product_rules_excluded':len(excluded),'is_mock':loaded['is_mock']})
    counts = {a['product']:len(a['roles']) for a in albums}
    md('references/evidence/products.md', ['# 证据商品', '', '| 商品 | 品类 | 图册张数（商品内容） |', '|---|---|---|'] +
       [f"| {number} | {index[ident]['category']} | {counts.get(number,'未归档')} |" for ident,number in numbers.items()])
    lines = ['# 图位类型汇总（跨商品归纳，不是逐位顺序）', '', '| 对应种子位号 | 顺序 | 章节 | 图位 | 数量 | 所需视角 | 线框 | 配方 | 依据 |','|---|---|---|---|---|---|---|---|---|']
    detail_lines=[lines[0].replace('图位类型汇总','详情图位类型'),*lines[1:]]
    visual=slot_data is not None and meta.get('measured_conditions_version')==1
    for slot in blueprint['slots']:
        lo,hi = slot['count_range']
        view = '、'.join(VIEW_LABELS[v] for v in slot['required_views']) or ('需人工核对' if slot['confirm_view'] else '按图位核对资料')
        frame = f"[线框](../{slot['wireframe']})" if slot['wireframe'] else '待补'
        refs = '、'.join(map(str,slot['support']))
        table=detail_lines if visual and slot['section']=='详情' else lines
        table.append(f"| {'、'.join(map(str,slot.get('positions',[]))) or '—'} | {slot['order']} | {slot['section']} | {slot['title']} | {lo}–{hi} | {view} | {frame} | {'、'.join(slot['recipe_ids']) or '待补'} | {slot['certainty']}，商品 {refs} |")
    if not blueprint['slots']:
        lines.append('\n样本未归档可定位的图位。请提供参考图或图位顺序，确认后再规划。')
    if visual and len(detail_lines)>4:
        md('references/slots-detail.md',detail_lines)
        lines.extend(['','[详情图位类型](slots-detail.md)'])
    md('references/slots.md',lines)
    general = [r for r in rules if r['layer']=='general']
    shared = [r for r in rules if r['layer']=='shared']
    lines = ['# 通用视觉语言','',*map(rule_line,general)]
    if shared:
        lines.extend(['','## 多品类共享规则',''])
        lines.extend('仅适用'+'、'.join(r['categories'])+'：\n'+rule_line(r) for r in shared)
    links = []
    if general or shared:
        md('references/design-language.md',lines)
        links.append('读取[通用与共享规则](references/design-language.md)，共享规则按所列品类使用。')
    for i, category in enumerate(categories,1):
        path = f'references/category-{i:02d}.md'
        selected=[r for r in rules if r['layer']=='category' and r['categories']==[category]]
        if visual:
            md(path,['# '+category,'','按编号查阅[完整条件与配方](rules.json)。','',*[
                '- '+r['id']+' '+r['instruction'].split('。')[0]+'。' for r in selected]])
        else:md(path,['# '+category,'',*map(rule_line,selected)])
        links.append(f'- [{category}]({path})')
    if general_only:
        links.append('覆盖范围中，' + '、'.join(general_only) + '没有专属文件。使用已有通用规则及适用于该品类的共享规则。')
    unresolved = [r for r in rules if r['certainty']=='不确定']
    lines = ['# 不确定项','','缺少确定规则的维度：' + ('、'.join(uncertain) or '无') + '。',
             f'已排除仅有单件商品支持的规则 {len(excluded)} 条。']
    if general_only:
        lines.append('没有专属规则的品类：'+'、'.join(general_only)+'。')
    if unresolved:
        lines += ['','## 证据不足的规则','',*map(rule_line,unresolved)]
    lines.extend(['','## 不确定的图位类型','',*([s['id']+' · '+s['title'] for s in blueprint['slots'] if s['certainty']=='不确定'] or ['无'])])
    if 'blind_sample' in meta:
        lines += ['', '## 盲评样本', '', {'sufficient':'充足','insufficient':'不足','single':'单一'}[meta['blind_sample']],
                  '', '## 未做推理测试的类目','', '、'.join(meta['untested_categories']) or '无']
    md('references/uncertainty.md',lines)
    links.append('查阅[不确定项](references/uncertainty.md)及[证据商品对照](references/evidence/products.md)。')
    if feedback:
        md('references/qa-feedback.md',['# 人工质检反馈','',*feedback])
        links.append('如涉及返修，读取[人工质检反馈](references/qa-feedback.md)。')
    naming_lines = ['# 输出命名','','颜色、尺码、货号采用目标商品已确认的资料。缺失的货号留空。']
    if naming:
        data('references/naming-examples.json',{'examples':naming,'certainty':'不确定'})
        naming_lines.append('参考[样本标题的组件顺序](naming-examples.json)，逐项核实目标商品资料。')
    md('references/naming.md',naming_lines)
    files.update(packaged_scripts())
    body = ['','# '+meta['display_name'],'','## 怎么用','','根据目标商品素材，先确定套图的图位和数量，再按图位制作、命名和自检。',
            '','## 输入核对','','核对品类、颜色、尺码、允许使用的文案与已确认的视角。无图时只交付规划。',
            '','## 图位清单','','读取[图位清单](references/slots.md)，按顺序选择有素材支持的图位。',
            '','## 规则读取顺序','',*links,'[规则与配方索引](references/rules.json)供程序及按需检索使用。',
            '','## 脚本','','运行 `python3 scripts/inspect_images.py 图片...` 检查尺寸和重复项。核对实际视角及顺序后，可用 --split-directory 和 --panel-order 拆分三联图。',
            '运行 `python3 scripts/check_missing_angles.py --slots references/slots.json --confirmed front`，按实际情况列出已确认的 front、back 或 side。',
            '运行 `python3 scripts/name_outputs.py 图序 图位 确定程度 --reason 原因`，详见[输出命名](references/naming.md)。',
            '','## 缺项处理','','缺少视角、已批准文案或尺码依据时，标记对应图位并列出待补资料。单册支持的图位需人工确认。',
            '','## 交付物与自检','','逐图列出图位、文件名、确定程度和跳过原因。核对商品结构与颜色、构图占比、标签层级、光线。整组核对图序、所需视角、命名与遗漏图位。',
            '','## 边界','','目标商品事实以用户资料为准。来源店铺标识、性能宣称及配色仅属于原样本。']
    files['SKILL.md'] = store_entry(fields,'\n'.join(body)+'\n')
    data('evals/evals.json',{'evals':[{'id':i,'prompt':prompt,'expectations':expected} for i,(prompt,expected) in enumerate([
        ('仅提供正面商品图，规划套图。',['背面图位注明缺少背视图','列出可执行图位']),
        ('同款商品有多个已确认的颜色。',['按目标 SKU 事实区分','保留真实的结构和色名']),
        ('以背心等无专属规则品类制作主图。',['查证适用品类','使用适用的通用规则']),
        ('仅有商品信息，无图，规划详情套图。',['交付带缺项的图位规划','无图片生成操作'])],1)]})
    return files, albums
