"""Build traceable repair plans and enforce their byte-level scope."""
import json
import re
from pathlib import Path

from .domain import AgentError
from .pipeline_collection import freeze_file
from .storage import digest


def notes(plan,*prefixes):
    return [{'target':p['target'],'note':p['instruction']} for p in plan if p['target'].startswith(prefixes)]


def scope_for(plan):
    scope = {'slots':[],'rules':False,'sections':[],'cards':[],'inferred':[]}
    for item in plan:
        kind,_,name = item['target'].partition('/')
        if kind=='rules':scope['rules']=True
        elif kind=='slots':scope[kind].append(int(name[5:-5]))
        elif kind in scope:scope[kind].append(name)
    return scope


def target_label(target):
    group,_,name=target.partition('/')
    if group=='rules':return '视觉规则、光线和背景条件'
    if group in ('slots','cards') and (match:=re.search(r'slot-(\d+)',name)):
        return f"第 {int(match[1])} 位"+('案例卡' if group=='cards' else '图位规则')
    if group=='inferred':return name+'的跨品类推断'
    if group=='sections':return '品牌风格概要' if name=='brand-style' else name
    return target


def targets(files):
    from .visual_distill import SECTIONS
    author=json.loads(files.get('references/research/author.json',b'{}'))
    sections=author.get('sections',{})
    if not sections:
        pieces=re.split(r'^## (.+)\n',files['SKILL.md'].decode(),flags=re.M)
        sections=dict(zip(pieces[1::2],pieces[2::2]))
    names={f'sections/{s}':sections.get(s,'').strip()[:300] for s in SECTIONS if s!='主图位清单'}
    names['sections/brand-style']=(author.get('brand_style') or files.get('references/brand-style.md',b'').decode()
                                   or sections.get('品牌设计语言概要',''))[:300]
    rules=json.loads(files.get('references/rules.json',b'{}')).get('rules',[])
    names['rules']=[{'id':r['id'],'title':r.get('title') or r.get('instruction','')} for r in rules]
    cards={c['reference']:c for c in author.get('cards',[])}
    for path in files:
        if path.startswith('references/slots/'):
            slot=json.loads(files[path])
            layout=slot['layout']
            names[path.removeprefix('references/')]={'purpose':slot['purpose'],'role':layout['role'],
                'people':len(layout['people']),'observation':slot.get('observation'),'background':layout.get('background_kind',layout.get('background')),'light_direction':layout['light_direction'],
                'light_quality':layout.get('light_kind',layout.get('light_quality')),'reference':slot['reference']}
        elif path.startswith('references/images/'):names['cards/'+path]=cards.get(path,{'reference':path})
    inferred=json.loads(files['references/research/inferred.json']) if 'references/research/inferred.json' in files else json.loads(files['references/categories.json'])['inferred']
    for cat,description in inferred.items():
        names['inferred/'+cat]=description
    return names


def review_checks(files,snap,data):
    from .pipeline_collection import read_receipt
    from .skill_release import check
    report=snap['report']
    if not snap.get('distilled'):return report
    version=read_receipt(snap['distilled'])
    if version.get('layout_version',1)>=2:return report
    issues=check(files,version | {'name':Path(version['root']).name,'assets':data['assets'],'occurrences':data['occurrences']},'visual')
    return report | {'issues':issues}


def self_check(files,report,*,automatic=False,assets=None):
    result = []
    def add(target,note):
        result.append({'target':target,'instruction':note,'source':'self_check'})
    for item in report.get('issues',[]):
        text = item['message']
        if item.get('target'):
            add(item['target'],text)
            continue
        slots = re.findall(r'第\s*(\d+)\s*位',text)
        if slots:
            for n in slots:add(f'slots/slot-{int(n):02}.json',text)
        elif item['code']=='inference_specific':add('inferred/'+text.split()[-1],text)
        elif item['code']=='slot_claims':add('sections/品牌设计语言概要',text)
        else:add('rules',text)
    for layer in report.get('layers',[]):
        if layer['passed'] or layer['name']=='完整性检查' and report.get('issues'):continue
        if layer['name']=='两臂盲评':
            if automatic or report.get('sample_only'):continue
            add('rules','两臂盲评未通过，核对规则适用条件')
            add('sections/边界','核对推断与不确定项')
        else:
            note = layer.get('reason','')
            slots = re.findall(r'第\s*(\d+)\s*位',note)
            if slots:
                for n in slots:add(f'slots/slot-{int(n):02}.json',note)
            elif not report.get('issues'):add('rules',note)
    for i,row in enumerate([] if automatic else report.get('scores',[]),1):
        for dim,score in row['skill'].items():
            baseline = row['baseline'][dim]
            if score<=baseline:
                note = f'题 {i} {dim}：Skill {score}，基线 {baseline}'
                add('rules',note)
                add('sections/品牌设计语言概要',note)
    if automatic:return result
    index = json.loads(files.get('references/slots.json',b'{"slots":[]}'))
    for slot in index['slots']:
        if slot['certainty']=='不确定':
            for n in slot['positions']:add(f'slots/slot-{n:02}.json','图位类型只有单件商品证据 '+slot['id'])
    rules_index=json.loads(files.get('references/rules.json',b'{}'))
    rules=rules_index.get('rules',[])
    if rules:
        from .visual_skill_standard import coverage_issues
        for problem in coverage_issues(rules):add('rules',problem['message'])
        for rule in rules:
            if len(set(rule['evidence']))<2:add('rules','规则 '+rule['id']+' 仅有单件商品证据')
        if rules_index.get('single_product_rules_excluded'):
            add('rules','部分单件商品规则缺少可迁移证据')
        categories=json.loads(files['references/categories.json'])
        specific={c for r in rules if r['layer']=='category' for c in r['categories']}
        for c in sorted(set(categories['covered'])-specific):add('rules',c+' 尚无专属规则')
    for warning in report.get('warnings',[]):add('rules',warning['message'])
    if assets:
        from .skill_release import suitable
        bp=json.loads(files['references/blueprint.json'])
        observations=json.loads(files['references/research/observations.json'])
        for row in bp['slots'][:bp['main_image_count']]:
            slot=json.loads(files[row['rule']])
            if slot['pure_rules'] and any(suitable(assets[sha]['size']) and obs['role']==slot['layout']['role']
                                          and obs['purpose']==slot['purpose'] for sha,obs in observations.items()):
                add(row['rule'].removeprefix('references/'),'训练集中有用途和角色匹配的候选图，请复核纯规则图位')
    return result


def build_plan(items,allowed,opinion=''):
    merged = {}
    for item in items:
        target = item['target']
        if target not in allowed:continue
        source = item['source']
        quote = item.get('quote')
        if source=='opinion' and (not quote or quote not in opinion):raise AgentError('补蒸馏计划未逐字引用意见')
        row = merged.setdefault(target,{'target':target,'instructions':[],'source':[],'quotes':[]})
        if item['instruction'] not in row['instructions']:row['instructions'].append(item['instruction'])
        if source not in row['source']:row['source'].append(source)
        if quote and quote not in row['quotes']:row['quotes'].append(quote)
    for row in merged.values():row['instruction']='\n'.join(row.pop('instructions'))
    return list(merged.values())


def resolve_plan(model,request,allowed):
    opinion=request['opinion']
    items=list(request['self_items'])
    dropped=[]
    matched=[]
    explanation=''
    calls=0
    if opinion.strip():
        from .visual_distill import task_instruction
        payload={'opinion':opinion,'allowed':allowed,'instruction':task_instruction('visual_review_plan')}
        for attempt in range(2):
            key='review-plan-v2-'+digest(request)+('-retry' if attempt else '')
            response=model(key,'visual_review_plan',payload)
            calls+=1
            explanation=response.get('explanation') or ''
            for item in response['items']:
                if item['target'] not in allowed and item['target'] not in dropped:dropped.append(item['target'])
            if all(i.get('quote','').strip() and i['quote'] in opinion for i in response['items']):
                matched=[i | {'source':'opinion'} for i in response['items'] if i['target'] in allowed]
                break
            explanation='规划中的引用与原话不符。'+explanation
            payload=payload | {'correction':'上次引用不在原文中。请重新规划全部条目，quote 必须是意见的连续原文。'}
    plan=build_plan(matched+items,allowed,opinion)
    result={'plan':plan,'dropped':dropped,'planner_calls':calls}
    if not plan:
        return result | {'state':'plan_unresolved','reason':'意见没有对应到 Skill 中的具体内容，请补充说明'+('。'+explanation if explanation else '')}
    if opinion.strip() and not matched:result['notice']='意见未能对应，本轮只执行了系统自查'
    return result | {'state':'planned'}


def review_request(opinion,items,allowed,parent):
    from .service import ServiceError
    valid=[i for i in items if i['target'] in allowed]
    if not opinion.strip() and not valid:
        raise ServiceError(400,'系统自查没有发现需要补足的地方')
    return {'opinion':opinion,'self_items':valid,'allowed':allowed,'skill_sha256':parent}


def keep_integrity(before,after,scope):
    changed = {p for p in before.keys()|after.keys() if before.get(p)!=after.get(p)}
    allow = {'SKILL.md'}
    slotpaths = {f'references/slots/slot-{n:02}.json' for n in scope['slots']}
    if slotpaths:
        allow.update(slotpaths | {f'references/images/slot-{n:02}.jpg' for n in scope['slots']} |
                     {'references/blueprint.json','references/overlays.json','references/research/observations.json',
                      'references/slots.json','references/slots.md','references/slots-detail.md','references/rules.json','references/evidence/albums.json',
                      'references/uncertainty.md','references/casebook.md','references/research/author.json'})
        allow.update(p for p in changed if p.startswith('assets/wireframes/'))
    if scope['sections'] or scope['cards'] or 'references/research/author.json' not in before:
        allow.update({'references/research/author.json','references/casebook.md','references/brand-style.md'})
    if 'references/research/author.json' not in before:
        # The first scoped pass renders the two new derived indexes for historical candidates.
        allow.update({'references/slots.md','references/slots-detail.md','references/uncertainty.md'})
    if scope['inferred'] or scope['rules']:allow.add('references/categories.json')
    if scope['inferred'] or scope['rules']:allow.update({'references/research/inferred.json','references/uncertainty.md'})
    if slotpaths:
        allow.update({'evals/evals.json','references/scenes.md'})
        allow.update(p for p in changed if p.startswith('references/briefs/'))
    if '出图步骤' in scope['sections'] and 'references/scenes.md' in before:
        allow.add('references/scenes.md')
        allow.update(p for p in changed if p.startswith('references/briefs/'))
    if scope['rules']:
        allow.add('references/research/principles.json')
        allow.update({'references/rules.json','references/slots.json','references/slots.md','references/slots-detail.md','references/principles.json',
                      'references/design-language.md','references/uncertainty.md','references/brand-style.md'})
        allow.update(p for p in changed if p.startswith('references/category-'))
        for p in changed-slotpaths:
            if not p.startswith('references/slots/'):continue
            a,b = json.loads(before[p]),json.loads(after[p])
            if a | {'design_rules':b['design_rules']}==b:allow.add(p)
    rules_path='references/rules.json'
    if rules_path in changed and not scope['rules']:
        a,b=(json.loads(pack[rules_path]) for pack in (before,after))
        if any(a.get(k)!=b.get(k) for k in (a.keys()|b.keys())-{'recipes'}):
            raise AgentError('keep_integrity：计划外的规则发生变化')
    for index_path in ('references/blueprint.json','references/overlays.json'):
        if index_path not in changed:continue
        a,b=(json.loads(pack[index_path]) for pack in (before,after))
        if index_path.endswith('blueprint.json'):
            if a.get('main_image_count')!=b.get('main_image_count'):raise AgentError('keep_integrity：主图位数发生变化')
            a,b=({str(row['position']):row for row in v['slots']} for v in (a,b))
        if any(a.get(n)!=b.get(n) for n in (a.keys()|b.keys())-{str(n) for n in scope['slots']}):
            raise AgentError('keep_integrity：计划外的图位索引发生变化')
    author_path='references/research/author.json'
    if author_path in before and author_path in changed:
        left,right=(json.loads(pack[author_path]) for pack in (before,after))
        if 'brand-style' not in scope['sections'] and left['brand_style']!=right['brand_style']:
            raise AgentError('keep_integrity：计划外的品牌概要发生变化')
        left_cards,right_cards=({c['reference']:c for c in a['cards']} for a in (left,right))
        permitted=set(scope['cards']) | {f'references/images/slot-{n:02}.jpg' for n in scope['slots']}
        if any(left_cards.get(k)!=right_cards.get(k) for k in (left_cards.keys()|right_cards.keys())-permitted):
            raise AgentError('keep_integrity：计划外的案例卡发生变化')
    if author_path in before and 'SKILL.md' in changed:
        def sections(blob):
            pieces=re.split(r'^## (.+)\n',blob.decode().split('---\n',2)[-1],flags=re.M)
            return dict(zip(pieces[1::2],pieces[2::2]))
        a,b=sections(before['SKILL.md']),sections(after['SKILL.md'])
        allowed=set(scope['sections']) | ({'主图位清单'} if scope['slots'] else set())
        if scope['slots']:allowed.add('出图步骤')
        if scope['rules']:allowed.add('规则读取顺序')
        if any(a.get(k)!=b.get(k) for k in (a.keys()|b.keys())-allowed):
            raise AgentError('keep_integrity：计划外的入口章节发生变化')
    if extra:=changed-allow:raise AgentError('keep_integrity：计划外的文件发生变化 '+'、'.join(sorted(extra)))
    for path,key,allowed in [('references/categories.json','inferred',scope['inferred']),
                             ('references/research/author.json','sections',scope['sections'])]:
        if path not in before or path not in changed:continue
        a,b = json.loads(before[path])[key],json.loads(after[path])[key]
        if key=='inferred' and scope['rules']:continue
        if any(a.get(k)!=b.get(k) for k in (a.keys()|b.keys())-set(allowed)):
            raise AgentError('keep_integrity：计划外的章节或类目发生变化')


def start_round(store,snap,decision):
    from .pipeline_workers import enqueue
    from .visual_distill import package_files
    from .service import ServiceError
    if snap['profile']=='learning':
        from .learning_review import start_learning_round
        return start_learning_round(store,snap,decision)
    if not snap.get('collection'):raise ServiceError(409,'请先完成对应的真实采集')
    lineage=snap['lineage']
    rows=store.db.execute("""SELECT status,snapshot FROM runs WHERE json_extract(snapshot,'$.collection_run')=?
        AND json_extract(snapshot,'$.stage_owner') IN ('distill','acceptance')""",(lineage,)).fetchall()
    if any(r['status'] in ('queued','running','waiting_input') for r in rows):raise ServiceError(409,'该采集已有蒸馏任务')
    history=store.get(lineage,'skill_lineage',lineage)
    round_no=max(r['round'] for r in history)+1
    revision=max([snap['revision']]+[json.loads(r['snapshot']).get('revision',0) for r in rows])+1
    raw=store.db.execute('SELECT * FROM runs WHERE id=?',(snap['run_id'],)).fetchone()
    if not raw:raise ServiceError(409,'找不到对应采集任务，请先完成采集')
    source=dict(raw) | {'snapshot':json.loads(raw['snapshot'])}
    if snap['is_mock'] and decision['action']=='redistill':
        from .pipeline_collection import load_collection
        products=load_collection(snap['collection'],verify_images=False)['products']
        if not products or any(p.get('is_mock',True) for p in products):raise ServiceError(409,'请先完成对应的真实采集')
    new={'collection_run':lineage,'collection':snap['collection'],'revision':revision,'round':round_no,'attempt':0,
         'parent_sha256':snap['skill_sha256'],'feedback_sha256':digest(decision)}
    if decision['action']=='second':
        files=package_files(Path(snap['root']))
        allowed=targets(files)
        opinion=decision.get('opinion','')
        items=[]
        if decision.get('self_check'):
            from .pipeline_collection import load_collection
            data=load_collection(snap['collection'],verify_images=False)
            items+=self_check(files,review_checks(files,snap,data),assets=data['assets'])
        request=review_request(opinion,items,allowed,snap['skill_sha256'])
        directory=store.root/'jobs'/lineage/'pipeline'/f'round-{round_no}'/snap['review_id']
        receipt=freeze_file(directory/'request.json',request)
        new.update(mode='second',previous=snap['distilled'],feedback=receipt,review_job=snap['run_id'],
                   review_id=snap['review_id'])
    else:
        from .pipeline_collection import read_receipt
        new.update(mode='fresh',holdout=read_receipt(snap['distilled'])['holdout'],measurements=snap['distilled'] if decision['reuse_measurements'] else None)
    child=enqueue(store,source,'distill',json.loads(raw['config']),new)
    return {'run_id':child,'round':round_no}
