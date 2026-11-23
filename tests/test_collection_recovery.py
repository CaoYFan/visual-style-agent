import json
import os
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from visual_style_agent.browser_session import account_store
from visual_style_agent.collection_recovery import TMALL_ADAPTER, collection_hold
from visual_style_agent.domain import AgentConfig, AgentError, Limits
from visual_style_agent.scheduler import Scheduler
from visual_style_agent.service import Service
from visual_style_agent.storage import write_json


def config(account,**platform_options):
    return AgentConfig(execution='custom',platform_adapter=TMALL_ADAPTER,image_adapter='disabled',
        provider_module=str(Path(__file__).resolve().parents[1]/'services/pi-runner/providers/relay-chat.mjs'),
        collect_full_reference_set=True,learning_only=True,platform_options={'account_id':account}|platform_options,limits=Limits(image_calls=0),
        collection_design_version=None,learning_refinement_version=None,presentation_learning_version=None)


def add(queue,account,product,**platform_options):
    batch=queue.intake.submit({'items':[{'kind':'url','value':f'https://detail.tmall.com/item.htm?id={product}',
        'category':'trousers','brand':{'name':'Fixture','namespace':'user'}}],'config':config(account,**platform_options).model_dump()})
    return queue.batch(batch)['runs'][0]['id']


def settle(queue,run,status,reason=None):
    return queue.finish(run['id'],run['owner'],run['token'],{'status':status,'reason':reason})


def test_cancel_only_releases_task_hold_not_account_pause_or_checkpoints(tmp_path):
    service=Service(tmp_path/'queue')
    queue=service.scheduler
    resource='account:shared'
    options={'session_directory':str(tmp_path/'dedicated-sessions')}
    path=account_store(options|{'account_id':'shared'})/'risk.json'
    default=account_store({'session_directory':str(queue.store.root/'platform-sessions'),'account_id':'shared'})/'risk.json'
    original_url='https://detail.tmall.com/item.htm?id=103'
    paused={'status':'paused','reason':'platform_restricted','verification_url':original_url,'detected_at':100}
    verified={'status':'active','access_verified':True,'verified_at':101,'verification_url':original_url}
    try:
        first=add(queue,'shared',100,**options)
        later=add(queue,'shared',101,**options)
        unrelated=add(queue,'other',102)
        checkpoint=tmp_path/'original'/'checkpoint.json'
        write_json(checkpoint,{'completed_products':['100']})
        original=checkpoint.read_bytes()
        run=queue.claim()
        assert run['id']==first
        write_json(path,paused)
        write_json(default,verified)
        settle(queue,run,'waiting_input','platform_restricted')
        view=service.run(first)
        pending=next(item for item in service.pending() if item.get('run_id')==first)
        assert pending['actions']==['inspect_platform_restriction','cancel']
        status,result=service.write(f'/v1/runs/{first}/cancel',{},'cancel-while-restricted',view['version'])
        assert status==202 and result['run']['status']=='cancelled'
        assert collection_hold(queue.store,resource) is None
        assert queue.store.db.execute('SELECT reason FROM resource_pauses WHERE resource=?',(resource,)).fetchone()[0]=='platform_restricted'
        assert json.loads(path.read_bytes())==paused and checkpoint.read_bytes()==original
        assert queue.run(later)['status']=='queued'
        other=queue.claim()
        assert other['id']==unrelated
        settle(queue,other,'completed')
        assert queue.claim() is None
        with pytest.raises(AgentError,match='verify'):queue.unblock(resource)
        write_json(path,verified|{'verification_url':'https://detail.tmall.com/item.htm?id=999'})
        with pytest.raises(AgentError,match='verify'):queue.unblock(resource)
        write_json(path,verified)
        queue.unblock(resource)
        assert queue.claim()['id']==later and queue.run(first)['status']=='cancelled'
    finally:service.close()


def test_verified_recovery_serializes_queue_through_new_risk_and_product_failure(tmp_path):
    root=tmp_path/'queue';queue=Scheduler(root)
    resource='account:shared'
    first=add(queue,'shared',100)
    later=add(queue,'shared',101)
    other=add(queue,'other',102)
    path=account_store({'session_directory':str(root/'platform-sessions'),'account_id':'shared'})/'risk.json'
    original_url='https://detail.tmall.com/item.htm?id=103'
    paused={'status':'paused','reason':'platform_restricted','verification_url':original_url,'detected_at':100}
    verified={'status':'active','access_verified':True,'verified_at':101,'verification_url':original_url}
    try:
        claimed=queue.claim()
        assert claimed['id']==first
        write_json(path,paused)
        settle(queue,claimed,'waiting_input','platform_restricted')
        assert collection_hold(queue.store,resource)==first
        with pytest.raises(AgentError,match='verify'):queue.recover_collection(first,'retry')
        with pytest.raises(AgentError,match='Authorize retry'):queue.unblock(resource)
        claimed=queue.claim()
        assert claimed['id']==other
        settle(queue,claimed,'completed')
        assert queue.claim() is None
        queue.close();queue=Scheduler(root)
        write_json(path,verified|{'verification_url':'https://detail.tmall.com/item.htm?id=999'})
        with pytest.raises(AgentError,match='verify'):queue.recover_collection(first,'retry')
        write_json(path,verified)
        assert queue.claim() is None
        queue.priority(later,500)
        service=Service(root)
        try:
            view=service.run(first)
            assert view['collection_recovery_actions']==['retry_collection','skip_collection']
            status,response=service.write(f'/v1/runs/{first}/collection-recovery',{'action':'retry'},'authorize-first',view['version'])
            assert status==202 and response['run']['id']==first
        finally:service.close()
        claimed=queue.claim()
        assert claimed['id']==first and queue.store.get(first,'collection_recovery','attempt')['require_checkpoint']
        write_json(path,paused|{'detected_at':102})
        settle(queue,claimed,'waiting_input','platform_restricted')
        assert queue.claim() is None
        write_json(path,verified|{'verified_at':103})
        queue.recover_collection(first,'retry')
        claimed=queue.claim()
        assert claimed['id']==first
        settle(queue,claimed,'waiting_input','needs_evidence')
        assert queue.claim() is None and not queue.run(first)['retries']
        queue.recover_collection(first,'skip')
        assert queue.run(first)['reason']=='collection_skipped'
        assert queue.claim()['id']==later
        assert json.loads(path.read_bytes())==verified|{'verified_at':103}
    finally:queue.close()


def test_damaged_checkpoint_requires_explicit_restart_without_replacing_old_files(tmp_path):
    from visual_style_agent.collection_recovery import attempt_options
    from visual_style_agent.domain import NeedsInput
    from visual_style_agent.tmall import TmallPlatform

    queue=Scheduler(tmp_path/'queue')
    try:
        ident=add(queue,'shared',100)
        run=queue.claim()
        settle(queue,run,'waiting_input','needs_evidence')
        queue.recover_collection(ident,'retry');run=queue.claim()
        old=queue.store.root/'jobs'/ident/'assets'
        old.mkdir(parents=True)
        broken=old/'.reference-set-seed.json';broken.write_text('broken checkpoint')
        options={'seed_url':'https://detail.tmall.com/item.htm?id=100','account_id':'shared'}
        with pytest.raises(NeedsInput,match='Checkpoint') as failure:
            TmallPlatform(options|attempt_options(queue.store,ident,old)).collect_reference_set()
        assert failure.value.reason=='collection_checkpoint'
        settle(queue,run,'waiting_input',failure.value.reason)
        with pytest.raises(AgentError):queue.recover_collection(ident,'retry')
        queue.recover_collection(ident,'restart')
        fresh=attempt_options(queue.store,ident,old)
        assert not fresh['require_resume_checkpoint'] and str(old)!=fresh['asset_directory']
        assert broken.read_text()=='broken checkpoint' and queue.claim()['id']==ident
    finally:queue.close()


@pytest.mark.parametrize('reason',['login','captcha'])
def test_verified_reference_page_hands_off_to_original_workbench_run(tmp_path,monkeypatch,reason):
    from visual_style_agent import browser_session,workbench_verification
    from visual_style_agent.worker import Worker

    service=Service(tmp_path/'data')
    queue=service.scheduler
    options={'account_id':'shared','session_directory':str(queue.store.root/'platform-sessions')}
    settings={'execution':'custom','collection_only':True,'collect_full_reference_set':True,'platform_adapter':TMALL_ADAPTER,
        'image_adapter':'disabled','limits':{'image_calls':0},'platform_options':options}
    urls=['https://detail.tmall.com/item.htm?id='+number for number in ('100','101','103')]
    try:
        for url in urls[:2]:
            queue.intake.submit({'items':[{'kind':'url','value':url,'category':'trousers',
                'brand':{'namespace':'tmall','name':'Fixture'}}],'config':settings})
        first=queue.claim()
        risk=account_store(options)/'risk.json'
        write_json(risk,{'status':'paused','reason':reason,'verification_url':urls[2],'detected_at':100})
        settle(queue,first,'waiting_input',reason)
        item=queue.store.db.execute('SELECT id FROM batch_items WHERE run_id=?',(first['id'],)).fetchone()[0]
        attempt={'id':'attempt','item':item,'status':'running','started_at':time.time(),'owner':os.getpid()}
        with queue.store.transaction():workbench_verification.save(queue.store,'account:shared',attempt)
        write_json(risk,{'status':'active','access_verified':True,'verification_url':urls[2],'verified_at':101})
        monkeypatch.setattr(browser_session,'session_status',lambda _: {'status':'authenticated','verification_required':False})
        session=SimpleNamespace(page=SimpleNamespace(url=urls[2]),check_risk=lambda:None)
        assert queue.claim() is None
        write_json(risk,{'status':'active','access_verified':True,'verification_url':urls[0],'verified_at':101})
        assert queue.collection_recovery_actions(queue.run(first['id']))==['inspect_platform_restriction']
        write_json(risk,{'status':'active','access_verified':True,'verification_url':urls[2],'verified_at':101})

        def continue_run(worker, *, claimed, collection_session):
            assert claimed['id']==first['id'] and claimed['snapshot']==first['snapshot']
            assert collection_session is session and collection_session.page.url==urls[2]
            return settle(worker.scheduler,claimed,'completed')

        monkeypatch.setattr(Worker,'once',continue_run)
        result=workbench_verification.continue_collection(service,options,attempt,session,{'source_url':urls[2]})
        assert result['status']=='completed' and result['id']==first['id']
        assert queue.claim()['snapshot']['items'][0]['value']==urls[1]
    finally:service.close()


def test_managed_worker_retries_same_graph_task_and_releases_after_capture(tmp_path,monkeypatch):
    from test_reference_set_entry import fixture_set
    from visual_style_agent.domain import NeedsInput
    from visual_style_agent.pi_runtime import PiRuntime
    from visual_style_agent.tmall import TmallPlatform
    from visual_style_agent.worker import Worker

    worker=Worker(tmp_path/'queue')
    queue=worker.scheduler
    calls=[]
    product=985419170484
    first=add(queue,'shared',product);later=add(queue,'shared',product+20)
    def collect(platform):
        calls.append((platform.directory.parent.name,platform.options['require_resume_checkpoint']))
        if len(calls)==1:raise NeedsInput('needs_evidence','Offline collection failure')
        return fixture_set(platform,6)
    monkeypatch.setattr(TmallPlatform,'collect_reference_set',collect)
    monkeypatch.setattr(PiRuntime,'run',lambda *args,**kwargs: (_ for _ in ()).throw(NeedsInput('fixture_stop','Stop before any model call')))
    try:
        interrupted=worker.once()
        assert interrupted['reason']=='needs_evidence',queue.store.get(first,'waiting','current')
        original=queue.store.job(first)['request']
        assert worker.once() is None
        queue.recover_collection(first,'retry')
        resumed=worker.once()
        assert resumed['id']==first and resumed['reason']=='fixture_stop' and not resumed['usage']
        assert calls==[(first,False),(first,True)] and queue.store.job(first)['request']==original
        assert collection_hold(queue.store,'account:shared') is None and queue.claim()['id']==later
    finally:worker.close()
