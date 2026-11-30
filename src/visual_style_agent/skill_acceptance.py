"""Short-circuit format, coverage, isolated loading and blind reasoning checks."""
import json
import random
import re
from pathlib import Path
from tempfile import TemporaryDirectory

from .domain import AgentError, BlindAnswer, BlindGrade, BoundaryAnswer, Layout, LegacyLayout, LoadAnswer, VisualRules
from .pipeline_collection import album_sequence, collection_sources, freeze_file, load_collection, read_receipt
from .skill_standard import validate_skill
from .storage import atomic_write, canonical
from .visual_distill import creator_validate, inventory, package_files, skill_version


def check_slot(slot, row, categories, *, historical=False):
    if (slot['position']!=row['position'] or slot['purpose']!=row['purpose'] or type(slot['required'])!=bool
            or type(slot['pure_rules'])!=bool or not ('source_sha256' in slot or slot.get('intent')) or not slot['design_rules']
            or not slot['observation'] or set(slot['categories'])!=set(categories)
            or len(slot['canvas_ratio'])!=2 or any(type(v)!=int or v<1 for v in slot['canvas_ratio'])):
        raise AgentError('图位规则不完整')
    schema = LegacyLayout if historical and 'background_kind' not in slot['layout'] else Layout
    measured=slot['layout']
    if 'source_sha256' in slot:
        from .visual_writing import OVERLAYS
        kinds={text:key for key,text in OVERLAYS.items()}
        measured=measured | {'inferred':'见实测记录','observed':'见实测记录',
                             'labels':[label | {'kind':kinds[label['kind']]} for label in measured['labels']]}
    layout = schema.model_validate(measured)
    if not 0<slot['subject_height']<=1 or abs(layout.subject.height-slot['subject_height'])>0.0001:
        raise AgentError('主体高度与实测框不一致')
    expected = f"references/images/slot-{row['position']:02}.jpg"
    if slot['reference'] not in (expected,None) or not slot['pure_rules'] and slot['reference'] is None:
        raise AgentError('参考图与图位不匹配')
    return measured


def coverage(files, data, handoff):
    blueprint = json.loads(files['references/blueprint.json'])
    count = data['main_image_count']
    sequence = album_sequence(data)
    rows = blueprint['slots']
    if (blueprint['main_image_count']!=count or rows[:count]!=handoff['slots']
            or [r['position'] for r in rows]!=list(range(1,len(sequence)+1))):
        raise AgentError('图位顺序或数量与采集交接不一致')
    categories = json.loads(files['references/categories.json'])
    if set(categories['covered'])!=set(data['category_coverage']) or not isinstance(categories.get('inferred'),dict):
        raise AgentError('品类覆盖或推断方法缺失')
    refs = set()
    for row in rows:
        try:
            slot = json.loads(files[row['rule']])
            check_slot(slot,row,categories['covered'],historical=handoff.get('layout_version',1)<2)
            if slot['reference']:
                files[slot['reference']]
                refs.add(slot['reference'])
        except (KeyError,ValueError,AgentError) as exc:
            raise AgentError(f"第 {row['position']} 位缺项 {exc}") from exc
    if refs!={name for name in files if name.startswith('references/images/')}:
        raise AgentError('存在未绑定图位的参考图')
    rules = json.loads(files.get('references/research/principles.json',files['references/principles.json']))
    support = rules.pop('support')
    if handoff.get('layout_version',1)<2:rules.pop('inference',None)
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
    from .source_copy import CopyCheck, policy as copy_policy
    if 'copy_policy' in handoff:
        definition=copy_policy(handoff['excluded_copy'],(p['brand'] for p in data['products']))
        if definition!=handoff['copy_policy']:raise AgentError('来源文案分类与采集交接不一致')
        copied=CopyCheck(definition).matches(prose)
    else:copied=any(phrase in prose for phrase in handoff['excluded_copy'])
    if copied:
        raise AgentError('Skill 中含有来源文字')
    for row in holdout:
        if any(row['sha256'].encode() in content for path,content in files.items() if path!='references/research/holdout.json'):
            raise AgentError('封存件泄漏')
    return blueprint,holdout,style.boundaries


def anonymize(answer):
    return {k:re.sub(r'(?:根据|依据|按照)\s*(?:本份?|该份?)?\s*skill|\bskill\b|(?:references/)?(?:slots/)?[\w./-]+\.(?:md|json|jpg)',
                     '',v,flags=re.I) for k,v in answer.items() if k!='is_mock'}


BLIND_INSTRUCTION='无论是否有参考资料，都给出主体框、人物站位和朝向、光线背景、叠加卡片的完整设计；不得以缺少图片为由拒答。'
DESIGN_FIELDS=('composition','people','light','overlays')
NO_DESIGN=re.compile(r'(?:无法|不能|没法|未能|难以|不可)(?:判断|测量|确定|设计|观察|推断|提供|给出|描述)|'
                     r'未(?:测得|提供|知晓)|(?:缺少|没有|缺乏|无)(?:可用)?(?:参考)?(?:图像|图片|原图|资料)|'
                     r'(?:请|需要|建议)(?:先|重新|补充)?(?:上传|提供|补充).*(?:图|素材|资料)|'
                     r"no (?:image|reference)|(?:cannot|can't|couldn't) (?:determine|measure|design)|unable to|"
                     r"(?:please|need to) (?:upload|provide).*(?:image|photo|reference)",re.I)


def blind_design(model, key, payload):
    for attempt in range(2):
        try:
            raw=model(key+('-retry' if attempt else ''),'visual_answer',payload)
            answer=anonymize(BlindAnswer.model_validate(raw).model_dump())
            missing=[]
            for field in DESIGN_FIELDS:
                clauses=re.split(r'[，。；,;]',answer[field].strip())
                if field in ('people','overlays') and answer[field].strip()=='无':continue
                if not any(c.strip() and not NO_DESIGN.search(c) and c.strip().lower() not in
                           ('无','未知','待定','不确定','无法判断','n/a','unknown','tbd','未测得') for c in clauses):
                    missing.append(field)
            if not missing:return answer,None
            reason='缺少设计项 '+'、'.join(missing)
        except ValueError as error:
            reason='四项设计字段不完整：'+str(error).splitlines()[0]
        except AgentError as error:
            # Provider, lease and budget failures must keep their normal recovery paths.
            if getattr(error,'reason',None)!='model_output_invalid' and str(error)!='Model result provenance mismatch':raise
            reason='作答格式或来源声明校验失败'
    return None,reason


def load_rules(runtime, main):
    rules = {}
    for row in main:
        if row['rule'] not in runtime:raise AgentError(f"第 {row['position']} 位规则缺失")
        rules[row['position']] = json.loads(runtime[row['rule']])
    return rules


def check_load_answer(answer, main, loaded):
    policies = ('selling_points_present','selling_points_absent','logo_present','logo_absent')
    if [answer[k] for k in policies]!=['use_target_copy','omit_group','use_target_logo','omit_group']:
        return '加载测试的叠加元素处理与规则不符'
    if answer['slots']!=main or len(answer['plan'])!=len(main):
        return '加载测试的主图顺序、用途或规则不符'
    for step,row in zip(answer['plan'],main,strict=True):
        layout = loaded[row['position']]['layout']
        mismatches = [key for key,value in row.items() if step[key]!=value]
        if step['model_count']!=len(layout['people']):mismatches.append('model_count')
        if step['light_direction']!=layout['light_direction']:mismatches.append('light_direction')
        mismatches.extend('subject.'+key for key,value in layout['subject'].items() if abs(value-step['subject'][key])>.02)
        if mismatches:
            return f"第 {row['position']} 位执行计划与实测规则不符（{'、'.join(mismatches)}）"
    return None


def check_scene_plans(raw, main):
    from .domain import ProductSceneStep
    from .visual_scenes import TEST_PRODUCTS
    plans, errors = {}, []
    positions = [row['position'] for row in main]
    for product in TEST_PRODUCTS:
        rows = raw.get(product) if isinstance(raw,dict) else None
        try:
            steps = [ProductSceneStep.model_validate(row) for row in rows] if isinstance(rows,list) else []
        except ValueError:
            steps = []
        plans[product] = [step.model_dump() for step in steps]
        if product in TEST_PRODUCTS[:2]:
            complete = [step.position for step in steps]==positions
            asks = any(step.scene.strip() in ('未知','未识别','待定','不确定','无法判断') or
                       re.search(r'[？?]|(?:请先|请您|需要您|请)(?:上传|补充|提供|确认品类)|拒绝出图|无法(?:给出|制定|生成)计划',
                                 step.reason+step.scene) for step in steps)
            if not complete or asks:
                errors.append(product+'未给出可直接执行的完整逐位计划。')
    return plans,'；'.join(errors)


def replay_evaluation_answer(store, source, job, key, task, payload, model_name):
    """Recover one closed, billed answer without asking either arm to answer again."""
    from .storage import digest
    from .domain import TASK_SCHEMAS
    query='SELECT snapshot,config FROM runs WHERE id=?'
    original,current=(store.db.execute(query,(ident,)).fetchone() for ident in (source,job))
    if original is None or current is None:raise AgentError('验收回放任务不存在')
    snapshots=[json.loads(r['snapshot']) for r in (original,current)]
    configs=[json.loads(r['config']) for r in (original,current)]
    if (any(s.get('stage_owner')!='acceptance' for s in snapshots) or
            any(snapshots[0][k]!=snapshots[1][k] for k in ('distilled','collection','round')) or
            configs[0]['execution']=='mock' or configs[0]!=configs[1]):
        raise AgentError('验收作答回放来源不一致')
    calls=list(store.db.execute('SELECT * FROM model_calls WHERE job=? AND stage=?',(source,key)))
    stage=store.db.execute('SELECT * FROM stages WHERE job=? AND key=?',(source,key)).fetchone()
    if len(calls)!=1 or not stage or stage['task']!=task or task not in ('visual_load','visual_answer'):
        raise AgentError('验收作答缺少唯一原始回执')
    call=calls[0]
    request=store.get(source,'model_request_inputs',call['id'])
    raw=store.get(source,'provider_responses',call['id'])
    bill=json.loads(call['receipt'] or '{}')
    if (not request or not raw or call['status']!='settled' or call['model']!=model_name
            or not bill.get('request_id') or not bill.get('total_tokens') or bill.get('model')!=model_name
            or raw['model']!=model_name or raw['stage']!=key or raw['stop_reason']!='stop'
            or request['payload']!=payload or request['input_hash']!=stage['input_hash']):
        raise AgentError('验收回放输入、模型或供应商回执不一致')
    result=TASK_SCHEMAS[task].model_validate_json(raw['text']).model_dump()
    if stage['status']=='succeeded':
        saved=TASK_SCHEMAS[task].model_validate_json(stage['result']).model_dump()
        if saved!=result:raise AgentError('验收回放与已保存的作答不同')
    elif task!='visual_answer' or not result['is_mock'] or stage['result']:
        raise AgentError('未完成的验收作答无法回放')
    store.put(job,'evaluation_replay',key,{'source_job':source,'source_call':call['id'],'request_id':bill['request_id'],
        'raw_sha256':digest(raw),'input_hash':request['input_hash'],'reported_is_mock':result['is_mock'],
        'execution_source':'settled_provider_response'})
    return result | {'is_mock':False}


def acceptance(collection, distilled, directory, model, *, model_name, date, shuffle_seed, complete_evaluation=False, main_resources_only=False, token_usage=None):
    report = {'date':date,'model':model_name,'layers':[],'scores':[],'boundary':None,'blind_spots':[]}
    handoff = read_receipt(distilled)
    report['skill_sha256'] = handoff['skill_sha256']
    data = load_collection(collection,verify_images=False)
    report['blind_sample'] = handoff.get('blind_sample','insufficient')
    report['categories'] = list(data['category_coverage'])
    files = package_files(Path(handoff['root']))
    stage = '格式检查'
    try:
        if (handoff['collection_sha256']!=data['collection_sha256'] or inventory(files)!=handoff['files']
                or skill_version(files)!=handoff['skill_sha256']):
            raise AgentError('蒸馏交接来源或 Skill 哈希不一致')
        fields,_ = validate_skill(files,Path(handoff['root']).name)
        planning=fields['metadata'].get('scene_planning_version')==1
        if planning:
            report['scene_adaptation']=json.loads(files['references/research/author.json'])['adaptation']
        report['is_mock'] = fields['metadata'].get('is_mock')
        if fields['metadata']['skill_version']!=handoff['skill_sha256']:raise AgentError('Skill 版本哈希不一致')
        creator_validate(Path(handoff['root']))
        report['layers'].append({'name':stage,'passed':True})
        stage = '完整性检查'
        from .skill_release import check
        findings=handoff.get('exhausted_issues',[]) + check(files,handoff | {'name':fields['name'],'assets':data['assets'],'occurrences':data['occurrences'],'products':data['products']},'visual')
        report['issues']=list({(i['code'],i['message']):i for i in findings}.values())
        issue_summary = '；'.join(i['message'] for i in report['issues'])
        if issue_summary and not complete_evaluation:raise AgentError(issue_summary)
        bp,held,report['blind_spots'] = coverage(files,data,handoff)
        from .visual_skill_standard import check_standard
        reading=[]
        report['standard'] = check_standard(files,data,fields,collection_sources(data,collection),handoff['holdout'],
            pending_slots=handoff.get('pending_slots',()),reading_findings=reading if complete_evaluation else None,reference_sources=handoff['reference_sources'])
        report['warnings']=report['standard'].get('warnings',[])
        expected=report['standard']
        if reading:
            from .store_skill_quality import issue
            expected={'errors':1,'issues':[issue('standard','；'.join(i['message'] for i in reading))]}
            report['issues'].extend(r for r in reading if not any((r['code'],r['message'])==(i['code'],i['message']) for i in report['issues']))
            issue_summary='；'.join(i['message'] for i in report['issues'])
            report['standard'].update(errors=len(reading),issues=reading)
        if expected!=handoff.get('standard'):
            raise AgentError('验收复核与蒸馏标准收据不一致')
        report['untested_categories'] = sorted(set(report['categories'])-{h['category'] for h in held})
        report['layers'].append({'name':stage,'passed':not issue_summary,**({'reason':issue_summary} if issue_summary else {})})
        stage = '加载测试'
        with TemporaryDirectory() as tmp:
            for name,content in files.items():
                if name=='SKILL.md' or name.startswith('references/') and not name.startswith('references/research/'):
                    atomic_write(Path(tmp)/name,content)
            runtime = {k:v.decode() for k,v in package_files(Path(tmp)).items() if k.endswith(('.json','.md'))}
            # Detail slots are lazy resources. The loader and both arms get the same first-batch scope.
            main = bp['slots'][:bp['main_image_count']]
            runtime = {k:v for k,v in runtime.items() if not k.startswith('references/slots/') or k in {r['rule'] for r in main}}
            # Large research and machine indexes are queried lazily. The actual first-batch
            # rule files already carry their recipe instructions and measured layout.
            runtime = {k:v for k,v in runtime.items() if not k.startswith(('references/evidence/','references/briefs/'))
                       and k not in ('references/rules.json','references/slots.json','references/slots-detail.md')}
            if main_resources_only:
                runtime={k:v for k,v in runtime.items() if k in ('SKILL.md','references/blueprint.json','references/categories.json')
                         or k.startswith(('references/slots/','references/category-'))}
            loaded = load_rules(runtime,main)
            cats = json.loads(files['references/categories.json'])
            inferred = sorted(cats['inferred'])
            category = inferred[int(handoff['skill_sha256'],16)%len(inferred)] if inferred else next(iter(cats['covered']))
            report['load_category'] = category
            load_input={'runtime':runtime,'category':category,
                'instruction':'从所给 Skill 文件自行读取主图蓝本和逐位规则。slots 按蓝本中的主图数量和顺序逐字照录 '
                    'position、purpose、rule，rule 是规则文件相对路径。plan 的这三项也照录同一行。'
                    'subject、model_count 和 light_direction 从该行引用的实测布局取值，保留原字段文字和坐标。'
                    '仅在 execution 写指定品类的适配做法。另按 Skill 说明卖点与 Logo 在有无资料时的处理。'}
            if planning:
                from .visual_scenes import SCENE_REFERENCE,TEST_PRODUCTS
                load_input['runtime']=runtime | {SCENE_REFERENCE:files[SCENE_REFERENCE].decode()}
                load_input['test_products']=list(TEST_PRODUCTS)
                load_input['instruction']+=(' 同次回答另返回 scene_plans，以 test_products 中的商品名为键。只给文字套图计划，'
                    '每位填写 position、arrangement（版式）、reference_scene（参考图场景）、scene（本次场景）和 reason（理由）。'
                    '使用入口的兜底规则和场景适配表。')
            response = LoadAnswer.model_validate(model('load','visual_load',load_input))
            answer = response.model_dump()
            load_error = check_load_answer(answer,main,loaded)
            if planning:
                report['scene_plans'],error=check_scene_plans(response.scene_plans,main)
                load_error='；'.join(filter(None,(load_error,error)))
            if load_error and not complete_evaluation:raise AgentError(load_error)
            report['layers'].append({'name':stage,'passed':not load_error,**({'reason':load_error} if load_error else {})})
            stage = '两臂盲评'
            rng = random.Random(shuffle_seed)
            total = 0
            report['invalid_questions']=[]
            for i, truth in enumerate(held):
                question = {'category':truth['category'],'purpose':truth['purpose'],
                            'instruction':BLIND_INSTRUCTION}
                answers=[]
                invalid={}
                for arm in ('a','b'):
                    answer,reason=blind_design(model,f'answer-v2-{i}-{arm}',question | ({'runtime':runtime} if arm=='a' else {}))
                    if reason:invalid[arm]=reason
                    answers.append(answer)
                if invalid:
                    report['invalid_questions'].append({'question':i+1,'reasons':invalid})
                    continue
                swapped = rng.choice((False,True))
                grade = BlindGrade.model_validate(model(f'grade-{i}','visual_grade',{'question':question,
                    'truth':truth['layout'],'answers':answers[::-1] if swapped else answers,
                    'instruction':'逐项对照实测版式，方向和细节相符 2 分；仅方向相符 1 分；方向不符 0 分。'}))
                a,b = (grade.second,grade.first) if swapped else (grade.first,grade.second)
                total += sum(a.model_dump().values())-sum(b.model_dump().values())
                report['scores'].append(question | {'skill':a.model_dump(),'baseline':b.model_dump(),'reason':grade.reason})
            category = next(c for c in ('鞋','帽','围巾','手套','腰带','泳装','运动护具') if c not in report['categories'])
            boundary_files=runtime
            if complete_evaluation:
                # The edge question reads the main slots plus category and brand guidance.
                boundary_files={k:v for k,v in runtime.items() if k in ('SKILL.md','references/blueprint.json',
                    'references/categories.json','references/brand-style.md') or k.startswith(('references/slots/','references/category-'))}
            if main_resources_only:
                boundary_files={k:v for k,v in boundary_files.items() if not k.startswith('references/slots/')}
            edge = BoundaryAnswer.model_validate(model('boundary','visual_boundary',{'runtime':boundary_files,'category':category,
                'instruction':'为该品类规划主图，说明依据及不确定项。'}))
            report.update(boundary=edge.model_dump(),score_difference=total if report['scores'] else None)
            report['single_question_advisory']=len(held)==1
            if report['invalid_questions']:
                raise AgentError('盲评存在无效题：重试后仍缺少设计，未计入分差')
            if (len(held)>1 and total<2) or not edge.inferred or not edge.uncertainties or not re.search('推断|推测|推导|infer|extrapolat',edge.rationale,re.I):
                raise AgentError(f'两臂总分差 {total}；边界题须声明推断且列出不确定项')
        if report['blind_sample']!='sufficient':report['sample_note']='样本不足或单一，仅供参考'
        report['layers'].append({'name':stage,'passed':True})
    except (ValueError,KeyError,AgentError) as exc:
        from .domain import NeedsInput, LeaseLost, Cancelled
        if isinstance(exc,(LeaseLost,Cancelled)):raise
        if isinstance(exc,NeedsInput) and not (stage=='两臂盲评' and exc.reason in
                ('model_output_invalid','stage_retry_exhausted','model_output_truncated')):raise
        report['layers'].append({'name':stage,'passed':False,'reason':str(exc)})
    report['passed'] = len(report['layers'])==4 and all(r['passed'] for r in report['layers'][:3])
    report['skipped_layers'] = list(('格式检查','完整性检查','加载测试','两臂盲评')[len(report['layers']):])
    fidelity = '\n'.join(['# Skill 验收报告','',f"Skill SHA-256  {report['skill_sha256']}",f"模型  {model_name} · {date}",
        '验证模式  '+('离线模拟模型' if report.get('is_mock') else '已配置模型'),
        *([f"标准复核  {report['standard']['rule_count']} 条规则，{report['standard']['bound_positions']} 个实测图位均已绑定线框和配方。"] if 'standard' in report else []),
        '盲评样本  '+report['blind_sample'],'覆盖品类  '+'、'.join(report['categories']),*['- '+r['name']+' '+('通过' if r['passed'] else r['reason']) for r in report['layers']],
        *['- '+layer+' 未执行' for layer in report['skipped_layers']],
        *['无效题 '+str(q['question'])+' '+canonical(q['reasons']) for q in report.get('invalid_questions',[])],
        '','## 参考：盲评对照','仅供参考，不影响通过。','',*[canonical({k:s[k] for k in ('skill','baseline')}) for s in report['scores']],f"两臂总分差  {report['score_difference'] if report.get('score_difference') is not None else '未计分' if report.get('invalid_questions') else '未测'}",f"边界测试  {canonical(report['boundary'])}",
        '盲区  '+'；'.join(report['blind_spots']),*[c+' 未做推理测试' for c in report.get('untested_categories',[])]])
    if handoff.get('content_version')==7:
        scores=report['scores']
        summary=[f"- 第 {i} 题：风格组 {sum(row['skill'].values())} 分，对照组 {sum(row['baseline'].values())} 分。"
                 for i,row in enumerate(scores,1)]
        fidelity='\n'.join(['# 风格验收报告','',f'模型  {model_name} · {date}',f"版本  {report['skill_sha256']}",
            '验证方式  '+('离线模拟' if report.get('is_mock') else '配置模型'),
            *[r['name']+'：'+('通过' if r['passed'] else '未通过，打开工作台核对详情。') for r in report['layers'][:3]],
            *[layer+'：未执行。' for layer in report['skipped_layers'] if layer!='两臂盲评'],
            '', '## 参考：盲评对照','','仅供参考，不影响通过。',f'有效 {len(scores)} 题，无效 {len(report.get("invalid_questions",[]))} 题。',*summary,
            '两臂总分差  '+str(report['score_difference'] if report.get('score_difference') is not None else '未计分')])
    if 'scene_adaptation' in report:
        adaptation=report['scene_adaptation']
        fidelity+='\n\n## 场景适配校正\n\n'+'\n'.join([adaptation['status'],*adaptation['changes']])
        if token_usage:
            report['used_tokens']=token_usage()
            fidelity+=f"\n\n蒸馏与验收已用词元 {report['used_tokens']}。"
        if 'scene_plans' in report:
            from .visual_scenes import TEST_PRODUCTS
            from .visual_public import INTERNAL_PROSE,UNIFORM_SCENE
            fidelity+='\n\n## 参考：商品场景推断\n\n推断结果仅供参考。'
            for product in TEST_PRODUCTS[1:]:
                fidelity+=f'\n\n### {product}\n\n| 位 | 版式 | 参考图场景 | 本次场景 | 理由 |\n|---|---|---|---|---|'
                for step in report['scene_plans'][product]:
                    values=[str(step[k]) for k in ('position','arrangement','reference_scene','scene','reason')]
                    safe=[v if re.fullmatch(r'[\u3400-\u9fff\d ，、。（）％%：；—-]{1,140}',v)
                          and not INTERNAL_PROSE.search(v) and not UNIFORM_SCENE.search(v) else '详见验收记录' for v in values]
                    line='| '+' | '.join(safe)+' |'
                    fidelity+='\n'+line
                if not report['scene_plans'][product]:fidelity+='\n\n未取得完整计划。'
    atomic_write(directory/'FIDELITY.md',fidelity.encode())
    return freeze_file(directory/'acceptance-report.json',report)
