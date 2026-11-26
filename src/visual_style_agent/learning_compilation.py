"""Bounded authoring context derived only from durable visual observations."""
from .domain import AgentError


def compact_frame(frame):
    result={k:frame[k] for k in ('asset_id','product_id','garments','models','uncertain','source_size') if k in frame}
    if frame.get('classification'):
        result['classification']={k:v for k,v in frame['classification'].items() if k!='reason'}
    result['labels']=[{k:v for k,v in label.items() if k!='text'} for label in frame.get('labels',[])]
    return result


def compilation_context(store,job,task,payload):
    if task=='refine_style':
        return payload|{'observations':[{k:v for k,v in o.items() if k!='presentation'}|
            {'presentation':[compact_frame(f) for f in o.get('presentation',[])]} for o in payload['observations']],
            'compilation_contract':{'version':1,'purpose':'style_delta',
                'instruction':'仅输出StyleDelta。保留未受反馈影响的规则，不重写整份Style。upsert_rules包含完整规则正文和证据；remove_rules必须给出删除理由和来源。上一版规则全文是继承依据，不把旧ID当作旧正文。全册蓝本定义数量和顺序，配方数量不是交付图片数量。'}}
    if task=='synthesize' and not payload.get('observations'):
        from .learning_refinement import durable_evidence
        evidence=durable_evidence(store,job);seed=evidence['seed']
        if not seed:raise AgentError('Automatic consolidation requires durable visual evidence')
        from .learning_refinement import effective_observations
        observations=effective_observations(evidence)
        if {o['product_id'] for o in observations}!=set(payload['style']['support_products']):raise AgentError('Compiler observations must cover the frozen studied products')
        payload=payload | {'observations':observations}
    if task=='synthesize' and payload.get('observations'):
        # Old instructions are hypotheses and often repeat every SKU fact.
        # Keep their IDs, all original facts/citations and every measured frame.
        return payload | {'style':{k:v for k,v in payload['style'].items() if k!='rules'} |
            {'rules':[{k:r[k] for k in ('id','layer','dimension')} for r in payload['style']['rules']]},
            'observations':[{k:v for k,v in o.items() if k!='presentation'} |
                {'presentation':[compact_frame(f) for f in o.get('presentation',[])]} for o in payload['observations']],
            'compilation_contract':{'version':1,'purpose':'compact_style','max_rules':18,
                'instruction':'用中文输出精炼完整JSON。规则12-18条，每条约80-180字，不逐图复述全部坐标；几何细节保留在归档模板。分别处理有证据的子风格，覆盖构图/可见光影/人物/标签/排版，目标商品事实优先，来源款式/品牌/性能不迁移。'}}
    if task=='author':
        from .presentation import compile_presentation
        from .learning_refinement import durable_evidence
        evidence=durable_evidence(store,job)|{'visual_inputs':{r['product_id']:r for r in store.records(job,'visual_inputs')}}
        if not evidence['seed']:raise AgentError('Automatic authoring requires durable visual evidence')
        layout=compile_presentation(evidence)
        if not layout:raise AgentError('Automatic authoring requires measured source templates')
        templates=[compact_frame(t) for t in layout['templates']]
        for template in templates:
            # Exact label boxes remain in the self-contained archive. Authoring
            # needs the routing/hierarchy, not a second copy of all coordinates.
            template['labels']=[{k:v for k,v in label.items() if k in {'kind','hierarchy','shape','alignment','font_weight','font_style','font_height_ratio'}} for label in template['labels']]
        return payload | {'templates':templates,
            'compilation_contract':{'version':1,'purpose':'bound_author','max_recipes':16,
                'instruction':'用中文输出完整SkillDraft JSON。instructions精炼为使用流程及边界，不复制长篇规则或观察。recipes按相容分支/图位给出9-16个完整配方，覆盖已有主要分支；36个逐图模板已另行归档，无需逐图重抄。每个配方必须有id/name/substyle/image_role/rule_ids/source_asset_id/applicability/exclusions/fixed_relationships/variables/prompt，source_asset_id精确取自templates。固定构图/光影/人物/标签关系，目标商品/品牌/批准文案为变量，不复制来源性能和款式。'}}
    return payload
