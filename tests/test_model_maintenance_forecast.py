"""Unknown expiry and whole-stage predictions are exercised without live calls."""
from copy import deepcopy
import json
from pathlib import Path

import pytest

from visual_style_agent.domain import AgentConfig,AgentError,Limits,NeedsInput
from visual_style_agent.engine import Agent
from visual_style_agent.model_audit import annotate,reconcile,record,digest
from visual_style_agent.model_budget import ModelLedger
from visual_style_agent.model_maintenance import expire_unknowns,measure_input,sweep
from visual_style_agent.learning_forecast import ensure_forecast,check_burn,forecast_report,calibrated_unit,workload
from visual_style_agent.learning_optimization import check_stage_budget,increase_stage_budget
from visual_style_agent.storage import file_hash,Store
from test_production_learning import config,optimization
from test_v4_learning import PROJECT,policy


def unknown(a,j,call='lost',*,created=0,task='compare',stage='compare-1'):
    ledger=ModelLedger(a.store)
    ledger.reserve(j,call,stage,'mock-style-v1',1000,500,policy(),Limits())
    annotate(a.store,j,call,created_at=created,task=task,sub_stage=stage,budget_stage='distill')
    with pytest.raises(NeedsInput):ledger.settle(j,call,{})
    return ledger


def forecast_config(**changes):
    f={'workload':{'distill':{'compare':10}},'unit_estimates':{'compare':{'input_tokens':1000,'output_tokens':500}},'retry_factor':1.2}
    return config(forecast=f|changes)


def test_set_repairs_keep_all_costs_but_complete_only_their_actual_slots(tmp_path):
    from visual_style_agent.learning_forecast import actual_usage
    a=Agent(tmp_path,PROJECT);c=forecast_config();c.image_set_version=1;j=a.create(c);ledger=ModelLedger(a.store)
    try:
        for ident,slot,attempt in [('a','001',0),('b','001',1),('c','002',0)]:
            key=f'generation-1-attempt-{attempt}-slot-slot-{slot}-evaluate'
            ledger.reserve(j,ident,key,'mock-style-v1',1000,500,policy(),Limits())
            ledger.settle(j,ident,{'model':'mock-style-v1','prompt_tokens':100,'completion_tokens':10})
            annotate(a.store,j,ident,task='evaluate',sub_stage=key,budget_stage='eval',validation_result='passed')
            a.store.put(j,'image_operations',ident,{'stage':key.replace('-evaluate','-image'),'status':'succeeded'})
        usage=actual_usage(a.store,j,'eval')
        assert usage['completed']['evaluate']==2 and usage['actual_tokens']==330 and usage['requests']==3
        assert actual_usage(a.store,j,'render')['completed']['render_image']==2
    finally:a.close()


def test_set_qa_calibration_uses_paid_cost_per_finalized_slot_including_repairs(tmp_path):
    a=Agent(tmp_path,PROJECT);c=forecast_config(minimum_samples=2);c.image_set_version=1;j=a.create(c);ledger=ModelLedger(a.store)
    try:
        for slot in ('001','002','003'):
            for attempt in (0,1):
                key=f'generation-1-attempt-{attempt}-slot-slot-{slot}-evaluate'
                ledger.reserve(j,key,key,'mock-style-v1',1000,500,policy(),Limits())
                ledger.settle(j,key,{'model':'mock-style-v1','prompt_tokens':100,'completion_tokens':10})
                annotate(a.store,j,key,task='evaluate',sub_stage=key,budget_stage='eval')
            if slot!='003':a.store.put(j,'image_set_outputs','slot-'+slot,{'run_id':f'generation-1-attempt-1-slot-slot-{slot}'})
        result=calibrated_unit(a.store,c,'evaluate')
        assert result['basis']=='paid_history_finalized_slot_mean' and result['samples']==2 and result['paid_calls']==4
        assert result['input_tokens']==200 and result['output_tokens']==20 and result['calls_per_unit']==2
    finally:a.close()


def test_automatic_ttl_is_idempotent_releases_only_surplus_and_preserves_estimate(tmp_path):
    a=Agent(tmp_path,PROJECT);c=config(unknown_settlement={'input_fallback':'reservation_bound'});j=a.create(c)
    try:
        ledger=unknown(a,j)
        assert not expire_unknowns(a.store,j,now=86399)['closed']
        before=ledger.total_tokens(j)
        assert expire_unknowns(a.store,j,now=86400)['closed']==['lost']
        meta=a.store.get(j,'model_call_details','lost')
        assert meta['writeoff_basis']=='conservative_reservation_bound' and meta['estimated']
        assert ledger.total_tokens(j)['reserved']==0 and ledger.total_tokens(j)['used']==before['reserved']
        assert reconcile(a.store,j)['ok']
        assert not expire_unknowns(a.store,j,now=99999)['closed']
        assert a.store.db.execute("SELECT count(*) FROM model_entries WHERE job=? AND kind='unknown_writeoff'",(j,)).fetchone()[0]==1
    finally:a.close()


def test_ttl_uses_supplier_partial_input_and_stage_p95(tmp_path):
    a=Agent(tmp_path,PROJECT);j=a.create(config(unknown_settlement={}))
    try:
        ledger=ModelLedger(a.store)
        for i,out in enumerate((10,20,30,40)):
            ledger.reserve(j,str(i),'s','mock-style-v1',1000,500,policy(),Limits())
            ledger.settle(j,str(i),{'model':'mock-style-v1','prompt_tokens':100,'completion_tokens':out})
        unknown(a,j,stage='s');record(a.store,j,'model_usage_observations','lost',{'model':'mock-style-v1','prompt_tokens':123})
        assert expire_unknowns(a.store,j,now=90000)['closed']==['lost']
        values=a.store.get(j,'model_call_details','lost')['writeoff']
        assert values['input_tokens']==123 and values['output_tokens']==40
        assert reconcile(a.store,j)['ok']
    finally:a.close()


def test_ttl_prefers_complete_receipt_and_does_not_write_off_actual_usage(tmp_path):
    a=Agent(tmp_path,PROJECT);j=a.create(config(unknown_settlement={}))
    try:
        unknown(a,j);record(a.store,j,'model_usage_observations','lost',{'model':'mock-style-v1','prompt_tokens':100,'completion_tokens':30})
        result=expire_unknowns(a.store,j,now=5)
        assert result['reconciled']==['lost'] and not result['closed']
        assert a.store.db.execute("SELECT count(*) FROM model_entries WHERE kind='unknown_writeoff'").fetchone()[0]==0
    finally:a.close()


@pytest.mark.parametrize('missing',['time','measurement'])
def test_unverifiable_unknown_is_retained_and_reported(tmp_path,missing):
    a=Agent(tmp_path,PROJECT);j=a.create(config(unknown_settlement={}))
    try:
        unknown(a,j,created=None if missing=='time' else 0)
        result=expire_unknowns(a.store,j,now=90000)
        assert result['blocked'] and not result['closed']
        assert ModelLedger(a.store).total_tokens(j)['reserved']>0
    finally:a.close()


def test_pinned_local_counter_is_captured_and_rechecked_before_expiry(tmp_path):
    program=tmp_path/'counter';program.write_text('#!/usr/bin/env python3\nimport sys,json\njson.load(sys.stdin)\nprint(json.dumps({"tokens":17}))\n');program.chmod(0o755)
    c=config(unknown_settlement={'token_counters':{'mock-style-v1':{'command':[str(program)],'executable_sha256':file_hash(program),'revision':'fixture-character-tokenizer-v1'}}})
    a=Agent(tmp_path/'data',PROJECT);j=a.create(c)
    try:
        context={'systemPrompt':'test','messages':[]};measurement=measure_input(c,'mock-style-v1',context,0)
        unknown(a,j);annotate(a.store,j,'lost',input_measurement=measurement)
        record(a.store,j,'model_request_inputs','lost',{'actual_context':context})
        assert expire_unknowns(a.store,j,now=90000)['closed']==['lost']
        assert a.store.get(j,'model_call_details','lost')['writeoff']['input_tokens']==17
        program.write_text('changed')
        with pytest.raises(AgentError,match='changed'):measure_input(c,'mock-style-v1',context,0)
    finally:a.close()


def test_visual_text_counter_does_not_claim_complete_image_tokens(tmp_path):
    program=tmp_path/'counter';program.write_text('#!/usr/bin/env python3\nprint(\'{"tokens":17}\')\n');program.chmod(0o755)
    c=config(unknown_settlement={'token_counters':{'mock-style-v1':{'command':[str(program)],'executable_sha256':file_hash(program),'revision':'fixture-v1'}}})
    assert not measure_input(c,'mock-style-v1',{'messages':[]},1)['complete_input']


def test_late_actual_receipt_adjusts_closed_estimate_once(tmp_path):
    a=Agent(tmp_path,PROJECT);j=a.create(config(unknown_settlement={'input_fallback':'reservation_bound'}))
    try:
        ledger=unknown(a,j);expire_unknowns(a.store,j,now=90000)
        receipt={'model':'mock-style-v1','prompt_tokens':100,'completion_tokens':20,'cost':'0.002','billing_unit':'CNY'}
        ledger.settle(j,'lost',receipt,manual=True);before=ledger.total_tokens(j);ledger.settle(j,'lost',receipt,manual=True)
        assert before==ledger.total_tokens(j) and before['used']==120 and before['reserved']==0
        assert reconcile(a.store,j)['spent']['amount']==2000000 and reconcile(a.store,j)['ok']
        assert a.store.get(j,'model_writeoff_reconciliations','lost')
    finally:a.close()


def test_idle_worker_sweep_closes_expired_calls_without_resuming_learning(tmp_path):
    a=Agent(tmp_path,PROJECT);j=a.create(config(unknown_settlement={'input_fallback':'reservation_bound'}))
    try:
        unknown(a,j);state=a.store.job(j)['status']
        assert sweep(a.store,now=90000)[j]['closed']==['lost']
        assert a.store.job(j)['status']==state
    finally:a.close()


def test_whole_forecast_includes_retry_factor_every_stage_and_frozen_budget_version(tmp_path):
    a=Agent(tmp_path,PROJECT);c=forecast_config();j=a.create(c)
    try:
        result=ensure_forecast(a.store,j,c)
        assert set(result['stages'])=={'collection_analysis','distill','revise','eval','render'}
        estimate=result['stages']['distill']['estimate']
        assert estimate=={'tokens':18000,'requests':12,'amount':24000000}
        assert result['budget_version_id'] and result['approved_to_start']
        assert ensure_forecast(a.store,j,c)==result
        assert forecast_report(a.store,j)['comparison']['distill']['actual']['spent']==0
    finally:a.close()


def test_over_budget_whole_forecast_stops_before_first_model_call(tmp_path):
    a=Agent(tmp_path,PROJECT);c=forecast_config(workload={'distill':{'compare':1000}});j=a.create(c)
    try:
        result=a.run(j)
        assert result['reason']=='stage_forecast_exceeded' and not a.store.db.execute('SELECT 1 FROM model_calls WHERE job=?',(j,)).fetchone()
        frozen=a.store.records(j,'learning_forecasts')[0]
        assert not frozen['approved_to_start'] and frozen['violations'][0]['stage']=='distill'
    finally:a.close()


def test_151_percent_actual_spend_trips_after_billing_and_grant_rebaselines(tmp_path):
    a=Agent(tmp_path,PROJECT);c=forecast_config(workload={'distill':{'compare':1}},retry_factor=1);j=a.create(c)
    try:
        old=ensure_forecast(a.store,j,c);ledger=ModelLedger(a.store)
        ledger.reserve(j,'c','compare-1','mock-style-v1',1000,500,policy(),Limits())
        annotate(a.store,j,'c',task='compare',budget_stage='distill',sub_stage='compare-1',validation_result='passed')
        ledger.settle(j,'c',{'model':'mock-style-v1','prompt_tokens':1000,'completion_tokens':500,'cost':'0.00302','billing_unit':'CNY'})
        with pytest.raises(NeedsInput,match='150%'):check_burn(a.store,j,c,'distill')
        assert reconcile(a.store,j)['ok']
        increase_stage_budget(a.store,j,'distill',{'tokens':950000,'requests':160,'amount':'11'},reason='actual supplier cost exceeded forecast',operator='test',remaining_work='no remaining compare units')
        updated=AgentConfig.model_validate(a.store.job(j)['config']);new=ensure_forecast(a.store,j,updated)
        assert new['id']!=old['id'];check_burn(a.store,j,updated,'distill')
        assert a.store.get(j,'learning_forecasts',old['id'])==old
    finally:a.close()


def test_calibration_uses_matching_paid_calls_and_ignores_other_task(tmp_path):
    a=Agent(tmp_path,PROJECT);c=forecast_config(minimum_samples=2);j=a.create(c);ledger=ModelLedger(a.store)
    try:
        for i in range(3):
            ledger.reserve(j,str(i),'s','mock-style-v1',1000,500,policy(),Limits())
            annotate(a.store,j,str(i),task='compare' if i<2 else 'observe')
            ledger.settle(j,str(i),{'model':'mock-style-v1','prompt_tokens':100+i*100,'completion_tokens':20+i*10})
        unit=calibrated_unit(a.store,c,'compare')
        assert unit['basis']=='paid_history_mean' and unit['samples']==2
        assert unit['input_tokens']==150 and unit['output_tokens']==25
        assert unit['sample_sha256']
    finally:a.close()


def test_in_flight_estimate_blocks_unplanned_task(tmp_path):
    a=Agent(tmp_path,PROJECT);c=forecast_config();j=a.create(c)
    try:
        with pytest.raises(NeedsInput,match='not included'):check_stage_budget(a.store,j,c,'observe','s',1000,1000)
    finally:a.close()


def test_late_observed_receipt_is_automatically_reconciled_after_writeoff(tmp_path):
    a=Agent(tmp_path,PROJECT);j=a.create(config(unknown_settlement={'input_fallback':'reservation_bound'}))
    try:
        unknown(a,j);expire_unknowns(a.store,j,now=90000)
        record(a.store,j,'model_usage_observations','lost',{'model':'mock-style-v1','prompt_tokens':50,'completion_tokens':10})
        assert expire_unknowns(a.store,j,now=95000)['reconciled']==['lost']
        assert ModelLedger(a.store).total_tokens(j)['used']==60 and reconcile(a.store,j)['ok']
        assert not expire_unknowns(a.store,j,now=96000)['reconciled']
    finally:a.close()


def test_request_forecast_fits_stages_but_stops_when_combined_run_ceiling_is_exceeded(tmp_path):
    budgets=optimization()['budgets']
    for name in ('distill','revise'):budgets[name]['requests']=500
    data=forecast_config(workload={'distill':{'compare':400},'revise':{'compare':400}},retry_factor=1).model_dump()
    data['learning_optimization']['budgets']=budgets
    c=AgentConfig.model_validate(data)
    a=Agent(tmp_path,PROJECT);j=a.create(c)
    try:
        with pytest.raises(NeedsInput,match='run'):ensure_forecast(a.store,j,c)
        result=a.store.records(j,'learning_forecasts')[0]
        assert result['violations']==[{'stage':'run','exceeded':['tokens','requests']}]
    finally:a.close()


def test_revision_workload_is_extended_once_and_survives_resume(tmp_path):
    from visual_style_agent.learning_forecast import extend_revision_work
    c=forecast_config(unit_estimates={task:{'input_tokens':10,'output_tokens':10} for task in ('compare','patch_style','author')})
    a=Agent(tmp_path,PROJECT);j=a.create(c)
    try:
        first=ensure_forecast(a.store,j,c)
        second=extend_revision_work(a.store,j,c,2)
        assert second['workload']['revise']=={'patch_style':1,'author':5}
        assert extend_revision_work(a.store,j,c,2)==second
        assert ensure_forecast(a.store,j,c)==second
        assert a.store.get(j,'learning_forecasts',first['id'])==first
    finally:a.close()


def test_evaluation_preparation_reports_missing_inputs_without_charging(tmp_path,monkeypatch):
    from test_v4_learning import install_collection
    from visual_style_agent.learning_evaluation import prepare_evaluation
    install_collection(monkeypatch);a=Agent(tmp_path,PROJECT);j=a.create(config())
    try:
        assert a.run(j)['reason']=='learning_evaluation'
        artifact=a.store.records(j,'skill_artifacts')[0];count=a.store.counters(j)
        result=prepare_evaluation(a.store,j,artifact['sha256'])
        assert result['missing']==['candidate_artifact','whole_chain_token_limit','holdout_manifest']
        assert result['network_calls']==0 and not result['generation_performed'] and not result['ready']
        assert a.store.counters(j)==count
        with pytest.raises(AgentError,match='different'):prepare_evaluation(a.store,j,artifact['sha256'],candidate_sha256=artifact['sha256'])
    finally:a.close()


def test_holdout_preparation_rejects_same_product_colour_variants(tmp_path,monkeypatch):
    from test_v4_learning import install_collection
    from visual_style_agent.learning_evaluation import prepare_evaluation
    install_collection(monkeypatch);a=Agent(tmp_path/'data',PROJECT);j=a.create(config())
    try:
        a.run(j);artifact=a.store.records(j,'skill_artifacts')[0]
        from PIL import Image
        products=[]
        for i in (1,2):
            path=tmp_path/f'{i}.png';Image.new('RGB',(20,20),(i,0,0)).save(path)
            products.append({'product_id':f'colour{i}','source_url':f'https://detail.tmall.com/item.htm?id=123456&skuId={i}',
                'images':[{'path':path.name,'sha256':file_hash(path)}]})
        manifest=tmp_path/'holdouts.json';manifest.write_text(json.dumps({'version':1,'products':products}))
        with pytest.raises(AgentError,match='independent'):prepare_evaluation(a.store,j,artifact['sha256'],manifest=manifest,total_token_limit=100000)
    finally:a.close()


def test_idle_sweep_recovers_crashed_reserved_call_but_never_touches_live_owner(tmp_path):
    from visual_style_agent.storage import single_task_lock
    a=Agent(tmp_path,PROJECT);j=a.create(config(unknown_settlement={'input_fallback':'reservation_bound'}));ledger=ModelLedger(a.store)
    try:
        ledger.reserve(j,'lost','s','mock-style-v1',1000,500,policy(),Limits());annotate(a.store,j,'lost',created_at=0)
        a.store.status(j,'running')
        with single_task_lock(a.store.root):assert sweep(a.store,now=90000)=={}
        assert a.store.db.execute('SELECT status FROM model_calls WHERE id=?',('lost',)).fetchone()[0]=='reserved'
        assert sweep(a.store,now=90000)[j]['closed']==['lost']
        assert a.store.job(j)['status']=='waiting_input' and a.store.job(j)['reason']=='model_recovery'
        assert reconcile(a.store,j)['ok']
    finally:a.close()


def test_node_context_capture_and_whole_forecast_survive_complete_offline_learning(tmp_path,monkeypatch):
    from test_v4_learning import install_collection
    install_collection(monkeypatch)
    tasks={'observe':6,'initialize':1,'choose':5,'compare':5,'revise':5,'synthesize':5,'author':5}
    budgets=optimization()['budgets'];budgets['distill']['tokens']=3000000
    data=config(budgets=budgets,unknown_settlement={'input_fallback':'reservation_bound'},forecast={
        'workload':{'distill':tasks},'unit_estimates':{task:{'input_tokens':50000,'output_tokens':6144} for task in tasks}}).model_dump()
    data['total_token_limit']=4000000;c=AgentConfig.model_validate(data)
    a=Agent(tmp_path,PROJECT);j=a.create(c)
    try:
        result=a.run(j);assert result['reason']=='learning_evaluation'
        assert forecast_report(a.store,j)['approved_to_start']
        saved=a.store.records(j,'model_request_inputs');assert saved and all('actual_context' in row for row in saved)
        images=[part for row in saved for msg in row['actual_context']['messages'] for part in msg['content'] if part.get('type')=='image']
        assert images and all('data' not in im for im in images)
        assert reconcile(a.store,j)['ok']
        original=a.store.counters(j)['model_requests'];a.run(j)
        assert a.store.counters(j)['model_requests']==original
    finally:a.close()

def test_second_round_budgets_the_planner_before_its_selected_work(tmp_path):
    config=forecast_config(unit_estimates={'author':{'input_tokens':100,'output_tokens':30}})
    agent=Agent(tmp_path,PROJECT)
    try:
        job=agent.create(config)
        planner={'distill':{'visual_review_plan':2}}
        expensive={'distill':{'visual_review_plan':2,'visual_author':10000}}
        agent.store.put(job,'learning_forecast_work','current',{'workload':expensive,'planning_workload':planner})
        forecast=ensure_forecast(agent.store,job,config)
        assert forecast['approved_to_start'] and forecast['workload']==planner
        assert calibrated_unit(agent.store,config,'visual_review_plan')['input_tokens']==100
        agent.store.put(job,'learning_forecast_work','current',{'workload':expensive})
        with pytest.raises(NeedsInput,match='forecast'):ensure_forecast(agent.store,job,config)
    finally:agent.close()
