"""Deterministic Skill assembly, review snapshots and the human publication boundary."""
import hashlib
import json
import re
from pathlib import Path

from .domain import AgentError, BACKGROUND_LABELS, LIGHT_LABELS, PURPOSE_LABELS, ROLE_LABELS
from .storage import canonical, digest, file_hash
from .store_skill_quality import issue


def _slot_table(blueprint, slots):
    lines = ['| 位 | 用途 | 角色 | 人数 | 背景 / 光线 | 叠加标签 | 参考图 | 规则文件 |',
             '|---|---|---|---|---|---|---|---|']
    modern=any('source_sha256' in slot for slot in slots.values())
    if modern:lines[0]=lines[0].replace('人数','人物画面数').replace('规则文件','出图单')
    for row in blueprint['slots'][:blueprint['main_image_count']]:
        slot = slots[str(row['position'])]
        layout = slot['layout']
        cells = [row['position'], PURPOSE_LABELS.get(slot['purpose'], '待确认'), ROLE_LABELS[layout['role']],
                 len(layout['people']), ' / '.join([BACKGROUND_LABELS.get(layout.get('background_kind'),layout.get('background','待确认')),
                    LIGHT_LABELS.get(layout.get('light_kind'),layout.get('light_quality','待确认'))]),
                 '、'.join(label['kind'] for label in layout['labels']) or '无', slot['reference'] or '纯规则', row['rule']]
        if modern:
            from .visual_briefs import overlay_spec
            cells[3]=slot['arrangement']
            cells[4]=slot['scene']+' / '+LIGHT_LABELS[layout['light_kind']]
            cells[5]=overlay_spec(layout['labels'])
            cells[-1]=f"[出图单](references/briefs/slot-{row['position']:02}.md)"
        lines.append('| ' + ' | '.join(str(c).replace('|','\\|').replace('\n',' ') for c in cells) + ' |')
    return '\n'.join(lines)


def assemble(draft):
    from .codex_skill import store_entry
    from .visual_distill import workbench_entry
    files = dict(draft.get('files',{}))
    if draft['profile']=='learning':
        if 'references/rules.json' in files:
            from .visual_conditions import verify_receipts
            verify_receipts(json.loads(files['references/rules.json'])['rules'],draft.get('rule_generation'),profile='learning')
        return files
    bp, slots = draft['blueprint'], draft['slots']
    fields=draft.get('fields')
    if fields is None:
        from .codex_skill import store_skill_name
        fields={'name':store_skill_name(draft['brand']),'description':draft['brand']+' 商品视觉风格与图位规则。',
                'metadata':{'main_image_count':bp.get('main_image_count',draft['main_image_count']),'is_mock':draft.get('is_mock',False)}}
    if 'main_image_count' not in bp:bp=bp | {'main_image_count':draft['main_image_count']}
    if 'rules' in draft:
        files['references/rules.json']=canonical({'rules':draft['rules'],'recipes':draft['recipes'],
            'single_product_rules_excluded':0,'is_mock':draft.get('is_mock',False)}).encode()
    if 'references/rules.json' in files:
        from .visual_conditions import verify_receipts
        verify_receipts(json.loads(files['references/rules.json'])['rules'],draft.get('rule_generation'))
    if 'principles' in draft:files['references/principles.json']=canonical(draft['principles']).encode()
    if 'categories' in draft:files['references/categories.json']=canonical(draft['categories']).encode()
    if 'slot_types' in draft:
        types=draft['slot_types']
        files['references/slots.json']=canonical({'slots':types}).encode()
        lines=['# 图位类型汇总（跨商品归纳，不是逐位顺序）','','| 图位类型 | 对应种子位号 | 确定程度 |','|---|---|---|']
        lines += ['| '+t['id']+' | '+'、'.join(map(str,t.get('positions',[])))+' | '+t['certainty']+' |' for t in types]
        files['references/slots.md']=('\n'.join(lines)+'\n').encode()
        files['references/uncertainty.md']=('## 不确定的图位类型\n'+'\n'.join(t['id'] for t in types if t['certainty']=='不确定')+
            '\n## 盲评样本\n'+draft.get('blind_sample','insufficient')+'\n').encode()
    if 'SKILL.md' not in files:files['SKILL.md']=store_entry(fields,'\n# '+draft['brand']+'\n')
    files['references/blueprint.json'] = canonical(bp).encode()
    for row in bp['slots']:
        files[row['rule']] = canonical(slots[str(row['position'])]).encode()
    guidance = draft['author']['sections'] | {'主图位清单':_slot_table(bp,slots)}
    if 'scene_table' in draft or 'adaptation' in draft:
        cats='、'.join(fields['metadata']['categories_covered'])
        guidance.update({
            '缺项处理':'缺少目标商品的视角或已授权文案时，补齐对应素材。无实测的场景按出图单提示查阅相邻图位。',
            '边界':'已采集品类：'+cats+'。推测品类见 references/uncertainty.md，出图前需人工确认。',
            '跨品类使用':'已采集品类按适用规则执行。其他品类先查阅 references/uncertainty.md。'})
        if 'adaptation' in draft:
            from .visual_scenes import drawing_steps
            guidance['出图步骤']=drawing_steps(slots,draft['adaptation'])
            guidance['怎么用这个 Skill']='说“用这个 Skill 生成主图套图”，先看逐位计划，回复“出”即可。'
            guidance['跨品类使用']+=' 未采集品类同样给出完整套图计划，场景无法识别时按兜底处理。'
        else:guidance['出图步骤']=draft['scene_table']+'\n\n'+guidance['出图步骤']+'\n再打开本图位出图单，复制所选场景的描述。'
    body = workbench_entry(files['SKILL.md'].decode().split('---\n',2)[2],guidance)
    if 'adaptation' in draft:
        body=re.sub(r'(## 交付物与自检\n.*?)(?=\n## |\Z)',lambda m:m[0].rstrip()+
                    '\n逐项核对整套版式分布与主图位清单一致，场景与计划一致。\n',body,flags=re.S)
    files['SKILL.md'] = store_entry(fields,body)
    return files


def claims(author):
    texts = [author['brand_style'],*author['sections'].values()]
    return [issue('slot_claims','写作中含有具体位号或人数：'+m.group()) for value in texts
            if (m:=re.search(r'第\s*\d+\s*位|位\s*\d+|\d+\s*人',value))]


def suitable(size):
    w,h = size
    return min(w,h)>=300 and max(w,h)<=3*min(w,h)


def sample_status(ground):
    if len(ground)<3:return 'insufficient'
    variants = {(r['layout']['role'],r['layout'].get('light_kind',r['layout'].get('light_quality')),
                 r['layout'].get('background_kind',r['layout'].get('background'))) for r in ground}
    return 'sufficient' if len(variants)>1 else 'single'


def check(files, context, profile):
    from .skill_standard import validate_skill
    problems = []
    try:
        # Legacy v1 learning exports intentionally include source-bound raster templates.
        legacy = profile=='learning' and 'references/templates.json' in files
        rasters = {}
        if legacy:
            for frame in json.loads(files['references/templates.json'])['templates']:
                rasters[frame['reference_image']]=frame['reference_sha256']
            albums=json.loads(files.get('references/collections.json',b'{"products":[]}'))
            for product in albums['products']:
                for asset in product['assets']:
                    rasters[asset['resource']]=asset['preview_sha256']
            if any(hashlib.sha256(files[path]).hexdigest()!=sha for path,sha in rasters.items()):
                raise AgentError('导出参考图与来源哈希不符')
        validate_skill(files,context['name'],source_rasters=rasters)
        if profile=='learning':
            from .store_skill_quality import lint_store_skill, rule_issues
            index = json.loads(files.get('references/rules.json',files.get('references/style-rules.json',b'{}')))
            rules = index['rules']
            if not rules:problems.append(issue('rule_count','缺少可执行规则'))
            if 'references/slots.json' in files:
                problems.extend(lint_store_skill(files,rules,context.get('sources',{})))
            else:
                problems.extend(rule_issues(rules,context.get('sources',{})))
            return problems
        from .visual_public import check_public_text
        check_public_text(files)
        bp = json.loads(files['references/blueprint.json'])
        slots = {str(r['position']):json.loads(files[r['rule']]) for r in bp['slots']}
        match = re.findall(r'^## 主图位清单\n\n(.*?)(?=\n## |\Z)',files['SKILL.md'].decode(),re.M|re.S)
        table = _slot_table(bp,slots)
        if len(match)!=1 or match[0].strip()!=table:
            problems.append(issue('entry_consistency','主图位清单与实测图位不一致'))
        tests = json.loads(files['references/slots.json'])['slots']
        uncertain = files['references/uncertainty.md'].decode()
        rendered=files['references/slots.md'].decode().splitlines()
        rows=[line for line in rendered if line.startswith('| ')][1:]
        if 'references/slots-detail.md' in files:
            if len(rows)!=sum(t['section']=='主图' for t in tests):
                problems.append(issue('entry_consistency','主图与详情图位清单未按章节分开'))
            detail=files['references/slots-detail.md'].decode().splitlines()
            rows.extend([line for line in detail if line.startswith('| ')][1:])
        for i,t in enumerate(tests):
            if t.get('requires_rule_review'):
                problems.append(issue('slot_binding','详情图位 '+t['id']+' 缺少有证据且适用的规则'))
            positions='、'.join(map(str,t['positions'])) or '—'
            if (len(rows)!=len(tests) or rows[i].split('|')[1].strip()!=positions or
                    any(slots[str(n)]['layout']['role']!=t['role'] for n in t['positions'])):
                problems.append(issue('entry_consistency','图位类型与种子位号不一致 '+t['id']))
            listed_uncertain=i<len(rows) and '不确定' in rows[i]
            if (t['certainty']=='不确定' or listed_uncertain) and t['id'] not in uncertain:
                problems.append(issue('uncertainty_consistency','缺少不确定图位类型 '+t['id']))
        categories = json.loads(files['references/categories.json'])
        inferred = json.loads(files['references/research/inferred.json']) if 'references/research/inferred.json' in files else categories['inferred']
        rules = json.loads(files['references/rules.json'])['rules']
        from .visual_writing import card_facts, card_issues, inference_errors, render_inference, rule_summaries
        from .source_copy import CopyCheck, policy
        summaries=rule_summaries(rules)
        for c,note in inferred.items():
            value={k:v for k,v in note.items() if k!='description'} if isinstance(note,dict) else note
            errors=inference_errors(c,value,summaries)
            if errors or note.get('description')!=render_inference(value,summaries):
                problems.append(issue('inference_specific','推断说明需按真实规则校验 '+c+'：'+
                                      ('；'.join(errors) or '说明与结构化字段不一致')) | {'target':'inferred/'+c})
        author = files.get('references/research/author.json')
        obs = json.loads(files['references/research/observations.json'])
        if author:
            author=json.loads(author)
            problems.extend(claims(author))
            copy_check=CopyCheck(context.get('copy_policy') or policy(context.get('excluded_copy',[])))
            problems.extend(card_issues(author['cards'],copy_check))
            expected={s['reference'] for s in slots.values() if s['reference']}
            actual=[c['reference'] for c in author['cards']]
            if sorted(actual)!=sorted(expected):
                problems.append(issue('case_facts','案例卡与冻结参考图清单不一致'))
            if context.get('content_version')==7:
                categories=context['reference_categories']
                from .visual_briefs import observation_names,replace_observations
                from .visual_writing import render_cases
                casebook=render_cases(author['cards'],categories,slots).decode()
                if 'occurrences' in context and 'products' in context:
                    casebook=replace_observations(casebook,observation_names(context,obs,context['reference_sources']))
                if files['references/casebook.md']!=casebook.encode():problems.append(issue('case_facts','案例指引与图位参考不一致，请重新蒸馏。'))
            for card in author['cards']:
                ref=card['reference']
                layout=obs.get(context.get('reference_sources',{}).get(ref),{})
                if layout and 'background_kind' not in layout:
                    from .measurement_mapping import CROP_CONFLICTS
                    sha=context['reference_sources'][ref]
                    normalized=context.get('reference_measurements',{}).get(ref,{})
                    if sha in CROP_CONFLICTS and layout['crop']=='full_body' and not normalized:
                        problems.append(issue('measurement_conflict',CROP_CONFLICTS[sha]) | {'target':'cards/'+ref})
                    layout=layout | normalized
                if layout and (layout.get('purpose') not in PURPOSE_LABELS or 'background_kind' not in layout
                               or any(card.get(k)!=v for k,v in card_facts(layout).items())):
                    problems.append(issue('case_facts','案例卡实测字段需核对 '+ref) | {'target':'cards/'+ref})
        if 'occurrences' in context:
            from collections import defaultdict
            from .visual_skill_standard import coverage_issues
            from .measurement_mapping import proposal
            owners=defaultdict(set)
            for r in context['occurrences']:owners[r['sha256']].add(r['product_id'])
            evidence=[{'role':v['role'],'products':owners[sha],
                       **{k:v[k] if k in v else proposal(k,v) for k in ('light_kind','background_kind')}}
                      for sha,v in obs.items()]
            problems.extend(coverage_issues(rules,evidence))
        used = set()
        if context.get('content_version')==7:
            from .visual_briefs import arrangement,scene,visible_layout
            overlays=json.loads(files['references/overlays.json'])
            if overlays!={n:s['layout']['labels'] for n,s in slots.items()}:
                problems.append(issue('overlay_binding','叠加文字与图位不一致，请重新生成出图单。'))
            for n,slot in slots.items():
                ref=slot['reference']
                sha=slot['source_sha256']
                if (ref and context['reference_sources'].get(ref)!=sha or slot['pure_rules']!= (ref is None)
                        or ref and slot['observation']!=f'图位 {int(n)} 参考图'
                        or arrangement(obs[sha],scene_planning=context.get('scene_planning_version')==1)!=slot['arrangement'] or scene(obs[sha])!=slot['scene'] or visible_layout(obs[sha])!=slot['layout'] or slot['canvas_ratio']!=context['assets'][sha]['size']):
                    problems.append(issue('reference_binding',f'第 {n} 位描述与实测图像不一致，请重新蒸馏该图位。'))

        for row in bp['slots'][:bp['main_image_count']]:
            s = slots[str(row['position'])]
            path = s['reference']
            if not path and s['pure_rules']:continue
            sha = context.get('reference_sources',{}).get(path)
            size = context.get('assets',{}).get(sha,{}).get('size')
            ref = obs.get(sha,{})
            if (not path or path not in files or sha in used or sha in context.get('holdout',[]) or not size
                    or not suitable(size) or ref.get('role')!=s['layout']['role'] or ref.get('purpose')!=s['purpose']):
                problems.append(issue('reference_binding',f"第 {row['position']} 位的参考图不符合绑定条件"))
            used.add(sha)
    except (AgentError,KeyError,ValueError,IndexError,TypeError) as exc:
        problems.append(issue('format','Skill 结构校验失败 '+str(exc)))
    return problems


def _manifest(files):
    return {p:hashlib.sha256(v).hexdigest() for p,v in sorted(files.items())}


def open_review(store, lineage, version):
    """Called in the same transaction that makes the candidate visible."""
    from .pipeline_workers import set_record
    from .visual_distill import package_files
    files = package_files(Path(version['root']))
    manifest = _manifest(files)
    if manifest!=version['files']:raise AgentError('审核文件与候选快照不一致')
    report = version['report']
    sample = report.get('blind_sample','insufficient')
    actions = ['redistill','discard'] if version['is_mock'] else ['second','redistill','discard']
    layers=report.get('layers',[])
    tested=(len(layers)==4 and [r['name'] for r in layers]==['格式检查','完整性检查','加载测试','两臂盲评']
            and all(r['passed'] for r in layers[:3]))
    passed=tested and sample=='sufficient' and layers[-1]['passed'] and report['passed'] and report.get('score_difference',0)>=2
    sample_only=(tested and report.get('sample_only') and sample!='sufficient' and
                 (not report.get('scores') or report.get('score_difference',0)>=2 or
                  report.get('single_question_advisory') and len(report['scores'])==1))
    if not version['is_mock'] and (tested and not report.get('issues') if version['profile']=='visual' else passed or sample_only):
        actions.insert(0,'approve')
    if 'revisit_actions' in version:actions=[a for a in actions if a in version['revisit_actions']]
    if version.get('automatic'):actions=[]
    ident = version['review_id']
    snap = version | {'actions':actions,'lineage':lineage,'sections':re.findall(r'^## (.+)$',files['SKILL.md'].decode(),re.M),
                      'blind_sample':sample,'report_sha256':digest(report)}
    row = {'id':ident,'hash':digest(snap),'snapshot':snap,'status':'pending','decision':None,'reviewer':None}
    prior = store.get(version['run_id'],'skill_reviews',ident)
    if prior:
        if prior['hash']!=row['hash']:raise AgentError('审核快照已变化')
        return prior
    set_record(store,version['run_id'],'skill_reviews',ident,row)
    history = store.get(lineage,'skill_lineage',lineage,[])
    entry = {k:snap.get(k) for k in ('round','attempt','mode','parent_sha256','run_id','skill_sha256','scope','feedback_sha256')}
    entry.update(review_id=ident,acceptance_passed=report['passed'],blind_sample=sample,decision=None,decided_at=None)
    if not version.get('revisit'):set_record(store,lineage,'skill_lineage',lineage,history+[entry])
    return row


DECISION_FIELDS = {'review_id','hash','action','opinion','self_check','redistill_reason',
                   'review_note','acknowledge_blind_sample','reuse_measurements','reviewer','submitted_via','exported_at','personal_confirmation'}


def decide(store, job, decision):
    import time
    from .pipeline_workers import set_record
    from .visual_distill import package_files
    from .service import ServiceError
    with store.transaction():
        row = store.get(job,'skill_reviews',decision.get('review_id',''))
        if not row:raise ServiceError(404,'审核记录不存在')
        snap = row['snapshot']
        if row['hash']!=decision.get('hash') or digest(snap)!=row['hash']:
            raise ServiceError(409,'审核快照已变化')
        if row['decision']==decision:return row['result']
        if row['status']!='pending':raise ServiceError(409,'该版本已有审核结论')
        action = decision.get('action')
        if action not in snap['actions'] or set(decision)-DECISION_FIELDS:raise ServiceError(400,'该版本不允许此操作')
        for flag in ('self_check','reuse_measurements','acknowledge_blind_sample'):
            if flag in decision and type(decision[flag])!=bool:raise ServiceError(400,'审核选项须为布尔值')
        if 'review_note' in decision and (action!='approve' or not isinstance(decision['review_note'],str) or len(decision['review_note'])>10000):raise ServiceError(400,'审核备注格式无效')
        opinion = decision.get('opinion','')
        if not isinstance(opinion,str) or len(opinion)>10000:raise ServiceError(400,'意见格式无效')
        if action=='second' and not (opinion.strip() or decision.get('self_check')):
            raise ServiceError(400,'请填写意见或开启自查')
        if action!='second' and ('opinion' in decision or 'self_check' in decision):raise ServiceError(400,'该动作不接受优化意见')
        if action=='redistill' and 'reuse_measurements' not in decision:raise ServiceError(400,'请选择是否复用测量')
        if action=='approve' and snap['profile']!='visual' and snap['report'].get('sample_only') and not decision.get('acknowledge_blind_sample'):
            raise ServiceError(400,'请确认盲评样本不足或单一')
        if snap.get('pilot') and decision.get('reviewer')!='caoyifan':raise ServiceError(400,'唯品会准入审核人须为 caoyifan')
        if _manifest(package_files(Path(snap['root'])))!=snap['files']:raise ServiceError(409,'审核文件已变化')
        result = {'review_id':row['id'],'action':action,'run_id':job}
        set_record(store,job,'skill_reviews',row['id'],row | {'status':'decided','decision':decision})
        if action=='approve':result.update(publish(store,job,row['id']))
        elif action in ('second','redistill'):
            from .skill_revision import start_round
            result.update(start_round(store,snap,decision))
        if snap['profile']=='learning':
            from .learning_review import bridge_decision
            bridge_decision(store,row,decision,result)
        if action=='discard' and snap['profile']=='visual':
            result_row=store.get(job,'visual_pipeline','result',{})
            if result_row.get('state')!='skill_accepted':
                set_record(store,job,'visual_pipeline','result',result_row | {'state':'discarded'})
        lineage = snap['lineage']
        history = store.get(lineage,'skill_lineage',lineage)
        entry = next(r for r in history if r['run_id']==job and r['review_id']==row['id'].split('-next')[0])
        entry.update(decision=action,decided_at=time.time())
        entry.setdefault('decisions',[]).append({'review_id':row['id'],'action':action,'at':entry['decided_at']})
        set_record(store,lineage,'skill_lineage',lineage,history)
        set_record(store,job,'skill_reviews',row['id'],row | {'status':'decided','decision':decision,
                   'reviewer':decision.get('reviewer'),'result':result})
        if not snap.get('pilot') and action!='second':
            reopen_review(store,job,row['id'],action)
        return result


def reopen_review(store,job,ident,action,outcome=None):
    """Create the next signed decision entry without adding a candidate version."""
    row=store.get(job,'skill_reviews',ident)
    snap=row['snapshot']
    unresolved=(outcome or {}).get('state')=='plan_unresolved'
    if snap.get('pilot') and not unresolved:return
    again=dict(snap,review_id=ident+'-next',revisit=True)
    for key in ('actions','lineage','sections','report_sha256','notice','previous_opinion','retry_current','revisit_actions'):
        again.pop(key,None)
    if unresolved:
        again.update(notice=outcome['reason'],previous_opinion=row['decision'].get('opinion',''),
                     revisit_actions=snap['actions'],retry_current=not snap.get('revisit') or snap.get('retry_current',False))
    elif action=='discard':again['revisit_actions']=['redistill']
    elif action=='approve':again['revisit_actions']=['second','redistill']
    elif snap['profile']=='learning':again['revisit_actions']=['approve','redistill']
    return open_review(store,snap['lineage'],again)


def publish(store,job,review_id):
    from .codex_skill import write_store_package, accept_store_skill
    from .pipeline_workers import KEY, set_record
    from .visual_distill import package_files
    row = store.get(job,'skill_reviews',review_id)
    if not row or row['status']!='decided' or row['decision']['action']!='approve' or digest(row['snapshot'])!=row['hash']:
        raise AgentError('发布需要绑定当前版本的人工批准')
    snap = row['snapshot']
    files = package_files(Path(snap['root']))
    if _manifest(files)!=snap['files']:raise AgentError('审核之后文件发生变化')
    if snap['profile']=='learning':
        package=accept_store_skill(store,job,snap['candidate'],review_id=review_id)
        runtime=store.get(job,'learning_reviews',snap['learning_review'])
        artifact=runtime['snapshot']['artifact']
        set_record(store,job,'accepted_learning',artifact['sha256'],{'scope':'learning','review_id':runtime['id'],
            'review_hash':runtime['hash'],'sha256':artifact['sha256'],'revision':artifact['revision'],'mock_only':snap['is_mock']})
        set_record(store,snap['lineage'],'skill_publication','latest',{'run_id':job,'review_id':review_id,
                   'revision':snap['revision'],'package':package})
        return {'package':package}
    fidelity = Path(snap['report_receipt']['path']).with_name('FIDELITY.md')
    if file_hash(fidelity)!=snap['fidelity_sha256']:raise AgentError('验收报告已变化')
    from .pipeline_collection import read_receipt
    from .visual_conditions import verify_receipts
    handoff=read_receipt(snap['distilled'])
    if 'references/rules.json' in files:
        receipts=handoff.get('rule_generation')
        verify_receipts(json.loads(files['references/rules.json'])['rules'],receipts)
        if store.get(handoff.get('generation_job'),'visual_rule_generation',digest(receipts))!=receipts:
            raise AgentError('找不到与冻结规则匹配的生成步骤回执')
    files['FIDELITY.md'] = fidelity.read_bytes()
    package = write_store_package(store,job,review_id,files)
    state = store.get(job,KEY,'result')
    set_record(store,job,KEY,'result',state | {'state':'skill_accepted','package':package,
               'distilled':snap['distilled'],'fidelity_sha256':snap['fidelity_sha256'],'version':snap['skill_sha256']})
    set_record(store,snap['lineage'],KEY,'latest',{'run_id':job,'version':snap['skill_sha256'],'revision':snap['revision']})
    return {'package':package}
