"""Work units for a signed second-distillation request before and after planning."""
from copy import deepcopy
from math import ceil

from .pipeline_collection import album_sequence


def visual_work(files,data,targets,planner_calls,rounds):
    from .skill_revision import scope_for
    scope=scope_for([{'target':t} for t in targets])
    sequence=album_sequence(data)
    positions=scope['slots']
    measured={sequence[n-1]['sha256'] for n in positions if 1<=n<=len(sequence)}
    author=bool(scope['sections'] or (targets and 'references/research/author.json' not in files))
    cards=bool(scope['cards'] or positions or author and 'references/research/author.json' not in files)
    return {'distill':{'visual_review_plan':planner_calls,'visual_rules':(1+rounds)*int(scope['rules']),
                       'visual_inference':(1+rounds)*int(bool(scope['rules'] or scope['inferred'])),
                       'visual_style_rules':(1+rounds)*int(scope['rules']),'patch_style':(1+rounds)*int(scope['rules']),
                       'visual_author':(1+rounds)*int(author),'visual_cards':(1+rounds)*int(cards)},
            'collection_analysis':{'visual_measure':(1+rounds)*ceil(len(measured)/4)}}


def learning_work(store,job,config,targets,planner_calls):
    work={'distill':{'visual_review_plan':planner_calls}}
    if targets:
        store_rules=config.production_workflow_version==2 and store.job(job)['request'].get('store_skill_renderer_version')==2
        work['revise']={'observe':sum(t.startswith('观察/') for t in targets),
                        'patch_style':1+(1+config.store_skill_autofix_rounds if store_rules else 0),
                        'author':len(config.learning_optimization.dimensions) if config.learning_optimization else 1}
    return work


def call_limit(config,units):
    policy=config.learning_optimization
    factor=policy.forecast.retry_factor if policy and policy.forecast else 1
    return sum(ceil(n*factor) for group in units.values() for n in group.values())


def save_learning_work(store,job,config,request,targets,calls,phase):
    from .learning_forecast import workload
    from .pipeline_workers import set_record
    ident=request['review_id']
    with store.transaction():
        base=store.get(job,'learning_review_forecast_base',ident)
        if base is None:
            previous=store.get(job,'learning_forecast_work','current')
            prior_work=previous['workload'] if previous else (workload(store,job,config)
                 if config.learning_optimization and config.learning_optimization.forecast else {})
            base={'workload':prior_work,'used':store.counters(job).get('model_requests',0)}
            set_record(store,job,'learning_review_forecast_base',ident,base)
        total=deepcopy(base['workload'])
        units=learning_work(store,job,config,targets,calls)
        for stage,group in units.items():
            tasks=total.setdefault(stage,{})
            for task,count in group.items():tasks[task]=tasks.get(task,0)+count
        saved={'phase':phase,'workload':total,'round_work':units,'request_ceiling':base['used']+call_limit(config,units)}
        if phase=='before_plan' and calls:
            planning=deepcopy(base['workload'])
            group=planning.setdefault('distill',{})
            group['visual_review_plan']=group.get('visual_review_plan',0)+calls
            saved.update(planning_workload=planning,request_ceiling=base['used']+call_limit(config,{'distill':{'visual_review_plan':calls}}))
        set_record(store,job,'learning_forecast_work','current',saved)


def finish_learning_work(store,job):
    from .pipeline_workers import set_record
    current=store.get(job,'learning_forecast_work','current',{})
    if 'request_ceiling' in current:
        current.pop('request_ceiling')
        set_record(store,job,'learning_forecast_work','current',current)
