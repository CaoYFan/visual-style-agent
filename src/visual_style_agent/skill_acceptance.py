"""Short-circuit format, coverage, isolated loading and blind reasoning checks."""
import json
import random
import re
from pathlib import Path
from tempfile import TemporaryDirectory

from .domain import AgentError, BlindAnswer, BlindGrade, BoundaryAnswer, Layout, LoadAnswer, VisualRules
from .pipeline_collection import album_sequence, freeze_file, load_collection, read_receipt
from .skill_standard import validate_skill
from .storage import atomic_write, canonical
from .visual_distill import creator_validate, inventory, package_files, skill_version


# 边界题：从这里挑第一个采集未覆盖的品类，检验 Skill 对陌生品类会声明推断与不确定项。覆盖全品类时按顺序后移。
BOUNDARY_CATEGORIES = ('鞋','帽','围巾','手套','腰带','泳装','运动护具','箱包','首饰','家居服','床品','餐具','美妆','数码配件','食品')


class SlotError(AgentError):
    """验收发现的具体图位问题；位置以结构化字段交给蒸馏 Worker，不靠解析中文理由。"""
    def __init__(self, position, message):
        self.position = position
        super().__init__(message)


def load_category(data):
    """加载测试用的目标品类：优先选与种子不同的已采集品类，单品类时用种子品类。"""
    seed = data['products'][0]['category']
    others = [c for c in data['category_coverage'] if c!=seed]
    return others[0] if others else seed


def boundary_category(covered):
    return next((c for c in BOUNDARY_CATEGORIES if c not in covered),'其他品类')


def check_slot(slot, row, categories):
    if (slot['position']!=row['position'] or slot['purpose']!=row['purpose'] or type(slot['required'])!=bool
            or type(slot['pure_rules'])!=bool or not slot['intent'] or not slot['design_rules']
            or not slot['observation'] or set(slot['categories'])!=set(categories)
            or len(slot['canvas_ratio'])!=2 or any(type(v)!=int or v<1 for v in slot['canvas_ratio'])):
        raise AgentError('图位规则不完整')
    layout = Layout.model_validate(slot['layout'])
    if not 0<slot['subject_height']<=1 or abs(layout.subject.height-slot['subject_height'])>0.0001:
        raise AgentError('主体高度与实测框不一致')
    expected = f"references/images/slot-{row['position']:02}.jpg"
    if slot['reference'] not in (expected,None) or not slot['pure_rules'] and slot['reference'] is None:
        raise AgentError('参考图与图位不匹配')


def coverage(files, data, handoff):
    blueprint = json.loads(files['references/blueprint.json'])
    count = data['main_image_count']
    sequence = album_sequence(data)
    rows = blueprint['slots']
    if (blueprint['main_image_count']!=count or rows[:count]!=handoff['slots']
            or [r['position'] for r in rows]!=list(range(1,len(sequence)+1))):
        raise AgentError('图位顺序或数量与采集交接不一致')
    categories = json.loads(files['references/categories.json'])
    if set(categories['covered'])!=set(data['category_coverage']) or not categories['inference_method']:
        raise AgentError('品类覆盖或推断方法缺失')
    refs = set()
    for row in rows:
        try:
            slot = json.loads(files[row['rule']])
            check_slot(slot,row,categories['covered'])
            if slot['reference']:
                files[slot['reference']]
                refs.add(slot['reference'])
        except (KeyError,ValueError,AgentError) as exc:
            raise SlotError(row['position'],f"第 {row['position']} 位缺项 {exc}") from exc
    if refs!={name for name in files if name.startswith('references/images/')}:
        raise AgentError('存在未绑定图位的参考图')
    rules = json.loads(files['references/principles.json'])
    support = rules.pop('support')
    style = VisualRules.model_validate(rules)
    if not 3<=len(style.principles)<=7 or any(not p.transfer or not p.distinctive or len(set(p.evidence))<2 or
            len(set().union(*(support[i] for i in p.evidence)))<2 for p in style.principles):
        raise AgentError('设计原则三重验证缺失')
    holdout = json.loads(files['references/research/holdout.json'])
    if [r['sha256'] for r in holdout]!=handoff['holdout']:
        raise AgentError('封存件清单不一致')
    sources = handoff['reference_sources']
    if len(data['category_coverage'])>1 and len(refs)>1 and len(set(handoff['reference_categories'].values()))<2:
        raise AgentError('参考图缺少跨品类覆盖')
    if set(sources)!=refs or set(sources.values()).intersection(handoff['holdout']):
        raise AgentError('参考图未通过封存隔离检查')
    prose = '\n'.join(blob.decode() for name,blob in files.items() if name.endswith(('.md','.json')))
    if any(phrase in prose for phrase in handoff['excluded_copy']):
        raise AgentError('Skill 中含有来源文字')
    for row in holdout:
        if any(row['sha256'].encode() in content for path,content in files.items() if path!='references/research/holdout.json'):
            raise AgentError('封存件泄漏')
    return blueprint,holdout,style.boundaries


def anonymize(answer):
    return {k:re.sub(r'(?:根据|依据|按照)\s*(?:本份?|该份?)?\s*skill|\bskill\b|(?:references/)?(?:slots/)?[\w./-]+\.(?:md|json|jpg)',
                     '',v,flags=re.I) for k,v in answer.items() if k!='is_mock'}


def load_rules(runtime, main):
    rules = {}
    for row in main:
        if row['rule'] not in runtime:raise AgentError(f"第 {row['position']} 位规则缺失")
        rules[row['position']] = json.loads(runtime[row['rule']])
    return rules


def acceptance(collection, distilled, directory, model, *, model_name, date, shuffle_seed, grader_name=None):
    # grader：两臂盲评打分所用模型（双模型配置下为视觉模型 Qwen），与作答模型分开记录。
    grader_name = grader_name or model_name
    report = {'date':date,'model':model_name,'grader':grader_name,'layers':[],'scores':[],'boundary':None,'blind_spots':[]}
    handoff = read_receipt(distilled)
    report['skill_sha256'] = handoff['skill_sha256']
    data = load_collection(collection,verify_images=False)
    report['categories'] = list(data['category_coverage'])
    files = package_files(Path(handoff['root']))
    stage = '格式检查'
    try:
        if (handoff['collection_sha256']!=data['collection_sha256'] or inventory(files)!=handoff['files']
                or skill_version(files)!=handoff['skill_sha256']):
            raise AgentError('蒸馏交接来源或 Skill 哈希不一致')
        fields,_ = validate_skill(files,Path(handoff['root']).name)
        if fields['metadata']['skill_version']!=handoff['skill_sha256']:raise AgentError('Skill 版本哈希不一致')
        creator_validate(Path(handoff['root']))
        report['layers'].append({'name':stage,'passed':True})
        stage = '完整性检查'
        bp,held,report['blind_spots'] = coverage(files,data,handoff)
        report['untested_categories'] = sorted(set(report['categories'])-{h['category'] for h in held})
        report['layers'].append({'name':stage,'passed':True})
        stage = '加载测试'
        with TemporaryDirectory() as tmp:
            for name,content in files.items():
                if name=='SKILL.md' or name.startswith('references/') and not name.startswith('references/research/'):
                    atomic_write(Path(tmp)/name,content)
            runtime = {k:v.decode() for k,v in package_files(Path(tmp)).items() if k.endswith(('.json','.md'))}
            # Detail slots are lazy resources. The loader and both arms get the same first-batch scope.
            main = bp['slots'][:bp['main_image_count']]
            runtime = {k:v for k,v in runtime.items() if not k.startswith('references/slots/') or k in {r['rule'] for r in main}}
            loaded = load_rules(runtime,main)
            response = LoadAnswer.model_validate(model('load','visual_load',{'runtime':runtime,'category':load_category(data),
                'instruction':'列出主图 slots (position,purpose,rule)；说明卖点、Logo 有无四种处理，为指定商品列出逐位 plan，包含规则实测的 subject 框、人数、主光方向和品类适配执行说明。'}))
            answer = response.model_dump()
            if [answer[k] for k in ('selling_points_present','selling_points_absent','logo_present','logo_absent')]!=[
                    'use_target_copy','omit_group','use_target_logo','omit_group']:
                raise AgentError('加载测试的叠加元素处理与规则不符')
            if answer['slots']!=main or len(answer['plan'])!=len(main):
                raise AgentError('加载测试的主图顺序、用途或规则不符')
            for step,row in zip(answer['plan'],main,strict=True):
                layout = loaded[row['position']]['layout']
                if (any(step[k]!=v for k,v in row.items()) or step['model_count']!=len(layout['people'])
                    or step['light_direction']!=layout['light_direction'] or any(
                        abs(value-step['subject'][key])>.02 for key,value in layout['subject'].items())):
                    raise SlotError(row['position'],f"第 {row['position']} 位执行计划与实测规则不符")
            report['layers'].append({'name':stage,'passed':True})
            stage = '两臂盲评'
            rng = random.Random(shuffle_seed)
            if not held:raise AgentError('无可用于推理测试的非种子封存件')
            total = 0
            for i, truth in enumerate(held):
                question = {'category':truth['category'],'purpose':truth['purpose'],
                            'instruction':'给出主体框、人物站位和朝向、光线背景、叠加卡片的具体设计。'}
                answers = [anonymize(BlindAnswer.model_validate(model(f'answer-{i}-{arm}','visual_answer',
                           question | ({'runtime':runtime} if arm=='a' else {}))).model_dump()) for arm in ('a','b')]
                swapped = rng.choice((False,True))
                grade = BlindGrade.model_validate(model(f'grade-{i}','visual_grade',{'question':question,
                    'truth':truth['layout'],'answers':answers[::-1] if swapped else answers,
                    'instruction':'逐项对照实测版式，方向和细节相符 2 分；仅方向相符 1 分；方向不符 0 分。'}))
                a,b = (grade.second,grade.first) if swapped else (grade.first,grade.second)
                total += sum(a.model_dump().values())-sum(b.model_dump().values())
                report['scores'].append(question | {'skill':a.model_dump(),'baseline':b.model_dump(),'reason':grade.reason})
            category = boundary_category(report['categories'])
            edge = BoundaryAnswer.model_validate(model('boundary','visual_boundary',{'runtime':runtime,'category':category,
                'instruction':'为该品类规划主图，说明依据及不确定项。'}))
            report.update(boundary=edge.model_dump(),score_difference=total)
            if total<2 or not edge.inferred or not edge.uncertainties or not re.search('推断|推测|推导|infer|extrapolat',edge.rationale,re.I):
                raise AgentError(f'两臂总分差 {total}；边界题须声明推断且列出不确定项')
        report['layers'].append({'name':stage,'passed':True})
    except (ValueError,KeyError,AgentError) as exc:
        from .domain import NeedsInput, LeaseLost, Cancelled
        if isinstance(exc,(NeedsInput,LeaseLost,Cancelled)):raise
        report['layers'].append({'name':stage,'passed':False,'reason':str(exc)})
        report['repair_slots'] = [exc.position] if isinstance(exc,SlotError) else []
    report['passed'] = len(report['layers'])==4 and all(r['passed'] for r in report['layers'])
    report['skipped_layers'] = list(('格式检查','完整性检查','加载测试','两臂盲评')[len(report['layers']):])
    fidelity = '\n'.join(['# Skill 验收报告','',f"Skill SHA-256  {report['skill_sha256']}",f"模型  {model_name} · {date}",f"盲评打分  {grader_name}",
        '覆盖品类  '+'、'.join(report['categories']),*['- '+r['name']+' '+('通过' if r['passed'] else r['reason']) for r in report['layers']],
        *['- '+layer+' 未执行' for layer in report['skipped_layers']],
        '','## 推理得分','',*[canonical(s) for s in report['scores']],f"两臂总分差  {report.get('score_difference','未测')}",f"边界测试  {canonical(report['boundary'])}",
        '盲区  '+'；'.join(report['blind_spots']),*[c+' 未做推理测试' for c in report.get('untested_categories',[])]])
    atomic_write(directory/'FIDELITY.md',fidelity.encode())
    return freeze_file(directory/'acceptance-report.json',report)
