"""Round four acceptance fixtures. Real provider and account tests are recorded separately."""
import base64
import json
import shutil
from pathlib import Path
from contextlib import contextmanager

import pytest
from PIL import Image,ImageDraw

from visual_style_agent.domain import AgentConfig, AgentError
from visual_style_agent.pipeline_collection import collect_handoff, load_collection, read_receipt
from visual_style_agent.pipeline_workers import KEY, authorize, enqueue
from visual_style_agent.service import Service, ServiceError
from visual_style_agent.skill_acceptance import acceptance, anonymize
from visual_style_agent.skill_standard import validate_skill
from visual_style_agent.storage import file_hash,write_json
from visual_style_agent.visual_distill import package_files,partition
from visual_style_agent.worker import Worker


def album(directory,*,gap=False,fallback=False,single=False,six=False):
    products,archives=[],[]
    for idx in range(6):
        ident='seed' if idx==0 else str(idx)
        cat='外套' if single else ['外套','外套','裤子','裤子','帽','外套'][idx]
        count=(27 if six else 26) if idx==0 else 3
        gallery=[]
        for n in range(count):
            path=directory/f'image-{idx}-{n}.png'
            frame=Image.new('RGB',(24,30),(idx*30,n*8,60))
            if idx==0 and n==3:
                draw=ImageDraw.Draw(frame)
                draw.rectangle((0,10,23,27),fill='white')
                draw.text((0,12),'199',fill='black')
            frame.save(path)
            gallery.append({'path':str(path),'sha256':file_hash(path),'role':'main' if not n else 'gallery' if n<6 else 'detail',
                            'source_url':f'https://fixture.invalid/{idx}/{n}','width':24,'height':30})
        product={'id':ident,'category':cat,'brand':'Sample','series':'fixture','asset':gallery[0]['path'],
                 'sha256':gallery[0]['sha256'],'source_url':f'mock://catalog/Sample/{cat}/{idx}','is_mock':True}
        sequence=[*gallery[:2],gallery[1],*gallery[2:]] if not idx and not six else gallery
        rows=[{'role':r['role'],'source_url':r['source_url'],'source_order':i+1,
               'order_evidence':'network_fallback' if fallback and i==1 else 'dom'} for i,r in enumerate(sequence)]
        if gap and not idx:del rows[2]
        source=Path(product['asset']).with_suffix('.source.json')
        write_json(source,product | {'media_scope':'full','collection_status':'complete','gallery':gallery,'media_occurrences':rows})
        archives.append({'manifest':str(source),'sha256':file_hash(source)})
        products.append(product)
    manifest=directory/'reference-set.json'
    write_json(manifest,{'status':'collected','products':products,'product_archives':archives})
    return {'manifest':str(manifest),'sha256':file_hash(manifest)}


@pytest.mark.parametrize('gap,fallback,message',[(True,False,'第 3 位'),(False,True,'顺序依据不足')])
def test_incomplete(tmp_path,gap,fallback,message):
    # W02/W03
    with pytest.raises(AgentError,match=message):
        load_collection(collect_handoff(album(tmp_path,gap=gap,fallback=fallback),tmp_path))


def test_collection_evidence(tmp_path):
    # W04/W05/W06/W07/W15
    from visual_style_agent.tmall_discovery import diverse_catalog,sports_equipment
    assert diverse_catalog([{'title':s} for s in ('外套1','外套2','裤子','鞋')],'外套')[:2]==[{'title':'裤子'},{'title':'鞋'}]
    assert sports_equipment('unclassified','准者儿童篮球专业7号标准球')
    assert not sports_equipment('unclassified','儿童篮球训练紧身裤')
    # 默认全品类：运动器材保留，只是排在能补新品类的商品之后；apparel_only 时才排除。
    assert diverse_catalog([{'title':'儿童篮球7号'},{'title':'运动紧身裤'}],'外套')==[{'title':'运动紧身裤'},{'title':'儿童篮球7号'}]
    assert diverse_catalog([{'title':'儿童篮球7号'},{'title':'运动紧身裤'}],'外套',apparel_only=True)==[{'title':'运动紧身裤'}]
    receipt=collect_handoff(album(tmp_path,single=True),tmp_path)
    data=load_collection(receipt)
    assert data['coverage_note'] and list(data['category_coverage'])==['外套']
    assert {r['sha256'] for r in partition(data).values()}.isdisjoint(r['sha256'] for r in data['occurrences'] if r['product_id']=='seed')
    Path(receipt['path']).write_text('{}')
    with pytest.raises(AgentError,match='哈希'):load_collection(receipt)
    svc=Service(tmp_path/'data')
    try:
        for owner,cmd in [('collection','visual_author'),('acceptance','visual_author')]:
            with pytest.raises(AgentError):authorize(svc.store,'test',owner,cmd)
        assert len(svc.store.events('test'))==2
    finally:svc.close()


@contextmanager
def fixture_pipeline(directory,*,six=False,render=0):
    # W01/W09/W11/W13/W16/W17/W18/W20/W22/W23/W26/W30
    receipt=album(directory,six=six)
    worker=Worker(directory/'data',collection_links=False)
    svc=Service(worker.root)
    config=AgentConfig(limits={'model_requests':240,'image_calls':50,'tool_calls':100},acceptance_render=render)
    write_json(worker.root/'auto-distill.json',config.model_dump())
    batch=worker.scheduler.intake.submit({'items':['mock://catalog/Sample/apparel/one'],'config':config.model_dump()})
    ident=worker.scheduler.batch(batch)['runs'][0]['id']
    with worker.scheduler.store.transaction():
        worker.scheduler.store.db.execute("UPDATE runs SET snapshot=? WHERE id=?",
            (json.dumps(worker.scheduler.snapshot(worker.scheduler.run(ident)) | {'stage_owner':'collection'}),ident))
    from unittest.mock import patch
    def fixture(store,run,session):
        store.create(ident,run['config'],{'queue_run':ident,'seed':'fixture','target':None,'batch_inputs':[]})
        store.put(ident,'reference_sets','complete',receipt)
        return {'status':'completed'}
    from visual_style_agent.pi_runtime import PiRuntime
    call=PiRuntime.run
    sample_sha=file_hash(directory/'image-0-3.png')
    def model(runtime,key,task,payload):
        output=call(runtime,key,task,payload)
        if task=='visual_measure':
            for asset,frame in zip(payload['sources'],output['frames'],strict=True):
                if asset['sha256']==sample_sha:frame['source_copy']=['防泼水','¥199']
        return output
    with patch('visual_style_agent.collection_recovery.collect_only',fixture),patch.object(PiRuntime,'run',model):
        runs=worker.drain()
    owners=('collection','distill','acceptance')+(('acceptance',) if render is None or render else ())
    assert [(r['stage_owner'],r['status'],r['reason']) for r in runs]==[(s,'completed',None) for s in owners]
    collect,draft,publish=[svc.store.get(r['id'],KEY,'result') for r in runs[:3]]
    assert [collect['state'],draft['state'],publish['state']]==['collected','distilled','skill_accepted']
    assert not any(r['usage'].get('image_calls') for r in runs[:3])
    v=read_receipt(draft['distilled'])
    root=Path(publish['package']['entry']).parent
    files=package_files(root)
    slots=[json.loads(files[r['rule']]) for r in v['slots']]
    assert len(slots)==(6 if six else 7)
    if not six:assert slots[1]['observation']==slots[2]['observation']
    assert all(set(s['categories'])=={'外套','裤子','帽'} for s in slots)
    assert len(json.loads(files['references/research/observations.json']))==(39 if six else 38)
    assert len([p for p in files if p.startswith('references/images/')])==len(slots)
    timeline=json.loads((Path(v['root']).parent/'measurement-start.json').read_bytes())
    assert timeline['prior_written_ns']<=timeline['before_image_read_ns']
    assert timeline['prior_sha256']==file_hash(root/'references/research/00-prior.md')
    assert len(set(v['reference_categories'].values()))>=2
    assert '鞋' in json.loads(files['references/categories.json'])['inferred']
    assert '推理' in files['FIDELITY.md'].decode() and read_receipt(publish['report'])['score_difference']>=2
    # 第 7 项：报告分开记录作答模型与盲评打分模型（单模型配置下两者相同）。
    assert read_receipt(publish['report'])['grader']==read_receipt(publish['report'])['model']
    assert '盲评打分' in files['FIDELITY.md'].decode()
    isolated=directory/'isolated'/root.name
    shutil.copytree(root,isolated)
    shutil.rmtree(isolated/'references/research')
    validate_skill(package_files(isolated),isolated.name)
    try:yield svc,worker,runs,collect,draft,publish,root
    finally:svc.close();worker.close()


@pytest.fixture(scope='module')
def accepted(tmp_path_factory):
    with fixture_pipeline(tmp_path_factory.mktemp('visual')) as pipeline:
        yield pipeline


def test_six_main_album_and_public_submission(tmp_path,monkeypatch):
    # W01/W34. First six, subsequent six, final three. Each batch needs an explicit action.
    with fixture_pipeline(tmp_path,six=True) as (service,worker,runs,_,_,published,_):
        prefix='/v1/workbench/pipeline/'
        image=base64.b64encode((tmp_path/'image-0-1.png').read_bytes()).decode()
        _,start=service.write(prefix+runs[-1]['id']+'/generate',{'category':'裤子','version':published['version'],
            'data':image,'overlays':{'use_detected':False}},'six-start')
        job=start['run_id']
        for end in (6,12,18,24,27):
            result=worker.once()
            assert result['id']==job and result['status']=='completed'
            batch=service.store.get(job,KEY,'result')['batch']
            assert len(batch['slots'])==end
            assert worker.once() is None and len(service.store.records(job,'image_operations'))==end
            if end<27:service.write(prefix+job+'/continue',{'hash':batch['hash']},'six-'+str(end))
        monkeypatch.setenv('VSA_TMALL_LIVE_ENABLED','1')
        _,submission=service.write('/v1/workbench/collections',{'url':'https://detail.tmall.com/item.htm?id=123456',
            'pipeline_version':4},'fourth-round-upload')
        from visual_style_agent.workbench_collection import row_for
        row=row_for(service.store,submission['items'][0]['id'])
        config=json.loads(row['request'])['config']
        assert config['collection_only'] and config['platform_options']['visual_pipeline']==1
        assert 'seed_category' not in config['platform_options']
        # 种子页没写品类时，提交链接可带上人工确认的品类。
        _,submission=service.write('/v1/workbench/collections',{'url':'https://detail.tmall.com/item.htm?id=1104300945757',
            'pipeline_version':4,'category':' 打底衫 '},'confirmed-category')
        config=json.loads(row_for(service.store,submission['items'][0]['id'])['request'])['config']
        assert config['platform_options']['seed_category']=='打底衫'
        for bad in ('', '很长'*11, '上\n衣'):
            with pytest.raises(ServiceError,match='品类'):
                service.write('/v1/workbench/collections',{'url':'https://detail.tmall.com/item.htm?id=1104300945758',
                    'pipeline_version':4,'category':bad},'bad-'+str(len(bad)))


def test_packaged_skill(accepted,tmp_path):
    # W14/W19/W21/W24/W25
    _,_,_,collect,draft,_,root=accepted
    files=package_files(root)
    data=json.loads(files['references/research/observations.json'])
    assert all(all(l['text'] is None for l in r['labels']) for r in data.values())
    for changed in [files | {'SKILL.md':files['SKILL.md'].replace(root.name.encode(),b'bad-name',1)},
                    {k:v for k,v in files.items() if k!='references/slots/slot-04.json'},
                    files | {'example.jpg':files['references/images/slot-01.jpg']},
                    files | {'references/casebook.md':b'/Users/example/private'},
                    files | {'SKILL.md':files['SKILL.md'].replace('## 缺项处理'.encode(),b'## Other')}]:
        with pytest.raises(AgentError):validate_skill(changed,root.name)
    assert anonymize({'composition':'根据 Skill references/slots/slot-02.json 主体居中'})['composition'].strip()=='主体居中'
    d=read_receipt(draft['distilled'])
    assert set(d['excluded_copy'])=={'防泼水','¥199'}
    assert not any(token.encode() in blob for path,blob in files.items() if path.endswith(('.json','.md'))
                   for token in d['excluded_copy'])
    from visual_style_agent.skill_acceptance import coverage
    with pytest.raises(AgentError,match='来源文字'):
        coverage(files | {'references/casebook.md':'防泼水'.encode()},load_collection(collect['collection']),d)
    source=Path(d['root'])/'SKILL.md'
    old=source.read_bytes()
    try:
        source.write_bytes(old+b'changed')
        report=read_receipt(acceptance(collect['collection'],draft['distilled'],tmp_path,lambda *a:pytest.fail('extra model call'),
                                       model_name='fixture',date='fixture',shuffle_seed=0))
        assert len(report['layers'])==1 and not report['passed']
    finally:source.write_bytes(old)


def test_render_batches_and_repair(accepted,tmp_path):
    # W31/W32/W33/W34/W35/W36/W37/W38/W39
    svc,worker,runs,_,_,publish,root=accepted
    owner=runs[-1]['id'];prefix='/v1/workbench/pipeline/'
    write=lambda ident,action,body,key:svc.write(prefix+ident+'/'+action,body,key)[1]
    ver=publish['version']
    write(owner,'reference',{'version':ver,'position':1,'pure_rules':True},'switch')
    target_image=tmp_path/'target.png'
    Image.new('RGB',(42,56),'gray').save(target_image)
    blob=base64.b64encode(target_image.read_bytes()).decode()
    body={'version':ver,'data':blob,'category':'裤子','overlays':{'use_detected':False}}
    target=write(owner,'generate',body,'render')['run_id']
    path=root/'references/slots/slot-04.json';old=path.read_bytes()
    try:
        path.unlink()
        result=worker.once()
        assert result['id']==target and result['status']=='completed',result['reason']
        batch=svc.store.get(target,KEY,'result')['batch']
        assert len(batch['slots'])==7 and batch['slots'][3]['state']=='pending_distill'
        ops=svc.store.records(target,'image_operations')
        assert len(ops)==6 and ops[0]['payload']['reference_images']==[]
        assert all(len(o['payload']['reference_images'])<=1 for o in ops)
        for op in ops:
            n=int(op['stage'].split('-')[1])
            assert op['payload']['target_asset']['sha256']==file_hash(target_image)
            assert [r['sha256'] for r in op['payload']['reference_images']]==(
                [] if n==1 else [file_hash(root/f'references/images/slot-{n:02}.jpg')])
        assert all('不绘制文字' in o['payload']['plan']['prompt'] for o in ops)
        assert [r['stage_owner'] for r in worker.drain()]==['distill','acceptance']
        newer=svc.store.get(runs[0]['id'],KEY,'latest')
        assert newer['version']!=ver
        revised_root=Path(svc.store.get(newer['run_id'],KEY,'result')['package']['entry']).parent
        for name in ('slots/slot-01.json','slots/slot-03.json','slots/slot-26.json','images/slot-05.jpg'):
            assert (revised_root/'references'/name).read_bytes()==(root/'references'/name).read_bytes()
        write(target,'redo',{'hash':batch['hash']},'redo')
        worker.once()
        fixed=svc.store.get(target,KEY,'result')['batch']
        assert fixed['slots'][3]['state']=='ready' and fixed['slots'][3]['version']==newer['version']
        assert [r for r in fixed['slots'] if r['position']!=4]==[r for r in batch['slots'] if r['position']!=4]
        with pytest.raises(ServiceError):write(target,'continue',{'hash':batch['hash']},'stale')
        for end in (13,19,25,27):
            write(target,'continue',{'hash':fixed['hash']},f'continue-{end}')
            worker.once()
            fixed=svc.store.get(target,KEY,'result')['batch']
            assert len(fixed['slots'])==end
        assert worker.once() is None
        config_path=worker.root/'auto-distill.json'
        saved=config_path.read_bytes()
        try:
            limited=json.loads(saved)
            limited['limits']['image_calls']=1
            write_json(config_path,limited)
            limited_job=write(newer['run_id'],'generate',body | {'version':newer['version']},'render-one-call')['run_id']
            halted=worker.once()
            assert (halted['id'],halted['status'],halted['reason'])==(limited_job,'waiting_input','budget_exceeded')
            assert len(svc.store.records(limited_job,'image_operations'))==1
            assert svc.store.get(runs[-1]['id'],KEY,'result')['state']=='skill_accepted'
            first=svc.store.records(limited_job,'image_operations')[0]['operation_id']
            worker.scheduler.enqueue(limited_job,'budget',{'image_calls':7})
            assert worker.once()['status']=='completed'
            ops=svc.store.records(limited_job,'image_operations')
            assert len(ops)==7 and any(op['operation_id']==first for op in ops)
        finally:config_path.write_bytes(saved)
        write(owner,'offline',{'version':ver},'offline')
        with pytest.raises(ServiceError):write(owner,'generate',body,'offline-render')
    finally:path.write_bytes(old)


def test_promote_cross_product_evidence(accepted):
    # W12. Two images from a single product alone cannot establish a brand principle.
    from visual_style_agent.visual_distill import qualify_principles
    rules=json.loads((accepted[-1]/'references/principles.json').read_text())
    rules.pop('support')
    for rule in rules['principles']:rule['evidence']=['a','b','c']
    weak=rules['principles'][0] | {'rule':'单件商品特有裁切','evidence':['a','d']}
    rules['principles'].append(weak)
    result=qualify_principles(rules,{'a':{'coat-1'},'b':{'coat-2'},'c':{'pants-1'},'d':{'coat-1'}})
    assert len(result)==3 and weak not in result
    assert weak['rule'] in rules['heuristics'] and all('鞋' in r['transfer'] for r in result)


@pytest.mark.parametrize('flaw,expected',[('score','两臂总分差'),('boundary','边界题')])
def test_blind_rejection_and_retry_limit(accepted,monkeypatch,tmp_path,flaw,expected):
    # W27/W28/W29. Each retry gets an independent run and an immutable report.
    from visual_style_agent.pi_runtime import PiRuntime
    svc,worker,runs,collect,draft,_,_=accepted
    original=PiRuntime.run
    def respond(runtime,key,task,payload):
        answer=original(runtime,key,task,payload)
        if task=='visual_grade' and flaw=='score':
            return answer | {'second':answer['first']}
        if task=='visual_boundary' and flaw=='boundary':
            return answer | {'inferred':False}
        return answer
    monkeypatch.setattr(PiRuntime,'run',respond)
    source=runs[-1]
    snapshot={k:source['snapshot'][k] for k in ('collection_run','collection','distilled')}
    snapshot.update(attempt=0,revision=10 if flaw=='score' else 20)
    with svc.store.transaction():
        enqueue(svc.store,source,'acceptance',source['config'],snapshot)
    result=worker.drain()
    states=[svc.store.get(r['id'],KEY,'result') for r in result]
    assert [s['state'] for s in states]==['skill_rejected','distilled','skill_rejected','distilled','skill_blocked']
    assert all(expected in read_receipt(s['report'])['layers'][-1]['reason'] for s in states[::2])
    assert len({s['report']['path'] for s in states[::2]})==3
    assert not any(r['usage'].get('image_calls') for r in result)


def test_measured_slot_and_format(accepted,tmp_path):
    # W10/W19/W24
    from visual_style_agent.skill_acceptance import check_slot,coverage,load_rules
    from io import BytesIO
    _,_,_,collect,draft,_,root=accepted
    files=package_files(root)
    bp=json.loads(files['references/blueprint.json'])
    row=bp['slots'][3]
    slot=json.loads(files[row['rule']])
    slot['layout']['people']=[{'facing':'front','pose':'standing'}]
    with pytest.raises(ValueError,match='box'):check_slot(slot,row,slot['categories'])
    img=BytesIO()
    Image.new('RGB',(2000,20)).save(img,format='JPEG')
    with pytest.raises(AgentError,match='尺寸'):
        validate_skill(files | {'references/images/slot-04.jpg':img.getvalue()},root.name)
    files.pop(row['rule'])
    with pytest.raises(AgentError,match='第 4 位规则缺失'):
        load_rules(files,bp['slots'][:bp['main_image_count']])
    from visual_style_agent.skill_acceptance import SlotError
    with pytest.raises(SlotError,match='第 4 位') as error:
        coverage(files,load_collection(collect['collection']),read_receipt(draft['distilled']))
    assert error.value.position==4  # 返修图位以结构化字段交给蒸馏 Worker


def test_acceptance_categories_follow_collection():
    from visual_style_agent.skill_acceptance import boundary_category,load_category
    data={'products':[{'category':'外套'}],'category_coverage':{'外套':10,'裤子':4}}
    assert load_category(data)=='裤子'
    assert load_category({'products':[{'category':'箱包'}],'category_coverage':{'箱包':3}})=='箱包'
    assert boundary_category(['外套','鞋'])=='帽'
    assert boundary_category(['鞋','帽','围巾','手套','腰带','泳装','运动护具'])=='箱包'


def test_recover_submitted_visual_call(tmp_path):
    # W08. Simulate a crash between durable provider settlement and stage commit.
    from test_v4_learning import policy
    from visual_style_agent.adapters import Tools
    from visual_style_agent.engine import Agent
    from visual_style_agent.pi_runtime import PiRuntime
    from visual_style_agent.domain import NeedsInput
    agent=Agent(tmp_path/'data')
    config=AgentConfig(model_budget=policy(per_request_input_tokens=100000,per_request_output_tokens=4096))
    job=agent.create(config)
    pi=PiRuntime(agent.store,job,config,agent.project,Tools(agent.store,job,config))
    args=('question','visual_answer',{'category':'裤子','purpose':'主视觉'})
    try:
        value=pi.run(*args)
        db=agent.store.db
        for state in ('settled','unknown'):
            db.execute("UPDATE stages SET status='running',result=NULL WHERE job=? AND key=?",(job,args[0]))
            db.execute("UPDATE model_calls SET status=? WHERE job=?",(state,job))
            db.commit()
            if state=='settled':assert pi.run(*args)==value
            else:
                with pytest.raises(NeedsInput,match='对账'):pi.run(*args)
            assert db.execute('SELECT count(*) FROM model_calls WHERE job=?',(job,)).fetchone()[0]==1
        call=db.execute('SELECT id FROM model_calls WHERE job=?',(job,)).fetchone()[0]
        db.execute("UPDATE model_calls SET status='settled' WHERE job=?",(job,))
        saved=agent.store.get(job,'provider_responses',call)
        agent.store.put(job,'provider_responses',call,saved | {'stop_reason':'error','text':'','diagnostics':{'finish_reason':'length'}})
        with pytest.raises(NeedsInput) as truncated:pi.run(*args)
        assert truncated.value.reason=='model_output_truncated'
        assert db.execute('SELECT count(*) FROM model_calls WHERE job=?',(job,)).fetchone()[0]==1
    finally:pi.close();agent.close()


def test_pipeline_workbench_chrome(accepted,tmp_path):
    # W31/W34/W39. The authenticated operator can inspect mocked fixtures.
    import threading
    from playwright.sync_api import expect,sync_playwright
    from visual_style_agent.api import APIServer
    from visual_style_agent.links import probe_url
    svc,worker,runs,_,_,_,_=accepted
    latest=svc.store.get(runs[0]['id'],KEY,'latest')['run_id']
    server=APIServer(svc.store.root,port=0,token='test-pipeline',validator=probe_url)
    thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
    try:
        with sync_playwright() as p:
            browser=p.chromium.launch(channel='chrome',headless=True)
            origin=f'http://127.0.0.1:{server.server_port}'
            page=browser.new_page(extra_http_headers={'Authorization':'Bearer test-pipeline'})
            page.route('**/*',lambda route:route.continue_() if route.request.url.startswith(origin) else route.abort())
            page.goto(origin)
            expect(page.locator('#pipeline-stages')).to_contain_text('Skill 可用')
            page.get_by_role('link',name='全部 Skill').click()
            card=page.locator(f'[data-pipeline="{latest}"]')
            card.get_by_text('FIDELITY.md 验收报告').click()
            expect(card.locator('pre')).to_contain_text('两臂总分差')
            with page.expect_download() as download:
                card.get_by_role('button',name='下载 Skill').click()
            assert download.value.suggested_filename.endswith('.skill')
            card.get_by_text('生成主图',exact=True).first.click()
            image=tmp_path/'target.png';Image.new('RGB',(48,48),'gray').save(image)
            card.get_by_label('目标商品原图').set_input_files(image)
            card.get_by_label('品类',exact=True).fill('裤子')
            with page.expect_response(lambda r:r.url.endswith('/generate')) as sent:
                card.get_by_role('button',name='生成主图').click()
            assert sent.value.status==202,sent.value.text()
            job=sent.value.json()['run_id']
            worker.once()
            page.reload()
            batch=page.locator(f'[data-pipeline="{job}"]')
            expect(batch).to_contain_text('已处理 7/27 位')
            with page.expect_response(lambda r:r.url.endswith('/continue')) as next_batch:
                batch.get_by_role('button',name='继续').click()
            assert next_batch.value.status==202
            worker.once()
            page.reload()
            expect(batch).to_contain_text('已处理 13/27 位')
            page.once('dialog',lambda popup:popup.accept())
            card.get_by_role('button',name='下线版本').click()
            expect(card).to_contain_text('已下线')
            expect(card.get_by_role('button',name='生成主图')).to_have_count(0)
            browser.close()
    finally:server.shutdown();server.server_close();thread.join()
