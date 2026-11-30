import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
import time
import uuid
import zipfile


PROJECT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(PROJECT/'src'))

from visual_style_agent.api import APIServer
from visual_style_agent.browser_session import session_status
from visual_style_agent.collection_metrics import m2_report
from visual_style_agent.delivery import export_delivery
from visual_style_agent.domain import AgentConfig,AgentError
from visual_style_agent.links import Ingress
from visual_style_agent.model_audit import reconcile
from visual_style_agent.model_budget import ModelLedger
from visual_style_agent.production import TMALL_REFERENCE_COUNT,TMALL_REFERENCE_OPTIONS,production_request
from visual_style_agent.scheduler import Scheduler
from visual_style_agent.skill_standard import validate_skill
from visual_style_agent.storage import digest,file_hash,write_json
from visual_style_agent.worker import Worker


class VerificationFailed(RuntimeError):
    pass


def source_snapshot():
    files=[path for directory in (PROJECT/'src',PROJECT/'services/pi-runner',PROJECT/'scripts',PROJECT/'config')
        for path in directory.rglob('*') if path.is_file() and path.suffix in {'.py','.js','.mjs','.html','.css','.json'}
        and not {'node_modules','__pycache__'}.intersection(path.parts)]
    files.extend(PROJECT/name for name in ('agent','pyproject.toml','requirements.lock'))
    return {str(path.relative_to(PROJECT)):file_hash(path) for path in files}


def notify(message):
    print(message,flush=True)


def options_for(request,root):
    return {'session_directory':str(root/'platform-sessions')} | request['config']['platform_options']


def resume_login(queue,options,wait_started):
    observed=session_status(options)
    if observed.get('reason')=='platform_restricted':
        raise VerificationFailed('平台限制仍然生效，停止本次验收。')
    if observed['status']!='authenticated' or observed.get('last_verified_at',0)<wait_started-2:
        return False
    queue.unblock('account:'+options['account_id'])
    return True


def wait_for_link(queue,ingress,batch,options,timeout,started,*,expected_invalid=False):
    deadline=time.monotonic()+timeout
    waiting_since=None
    while time.monotonic()<deadline:
        current=queue.batch(batch)
        item=current['items'][0]
        if expected_invalid:
            if current['runs']:
                raise VerificationFailed('无效链接创建了任务。')
            if item['status']=='invalid':
                return item['reason']
        elif current['runs']:
            if len(current['runs'])!=1:
                raise VerificationFailed('有效种子应创建一个任务。')
            return current['runs'][0]['id']
        elif item['status']=='invalid':
            raise VerificationFailed('种子预检失败：'+str(item['reason']))
        elif item['status']=='needs_identity':
            if item['reason']!='login':
                raise VerificationFailed('预检暂停：'+str(item['reason']))
            if waiting_since is None:
                waiting_since=max(started,time.time()-1)
                notify('请通过专用平台登录入口完成登录。脚本会检查已保存的授权状态。')
            if resume_login(queue,options,waiting_since):
                ingress.retry(item['id']);waiting_since=None
        time.sleep(.25 if not waiting_since else 2)
    raise VerificationFailed('等待链接预检超时。')


def drive(queue,worker,job,options,timeout,smoke,transitions):
    deadline=time.monotonic()+timeout
    login_since=None
    while time.monotonic()<deadline:
        current=queue.run(job);status=current['status'];reason=current['reason']
        state={'status':status,'reason':reason}
        if not transitions or transitions[-1]!=state:
            transitions.append(state)
            notify(f'{job} {status} {reason or ""}')
        if status=='completed':
            return
        if status in {'failed','cancelled'}:
            raise VerificationFailed(f'任务结束于 {status}，原因 {reason}')
        if status=='queued':
            if not worker.once():
                time.sleep(min(max(current['next_run_at']-time.time(),.25),2))
        elif reason=='production_start':
            if smoke:queue.enqueue(job,'production_start')
            else:time.sleep(1)
        elif reason in {'learning_review','image_set_review'}:
            if smoke:
                waiting=queue.store.get(job,'waiting','current')
                reviews=queue.store.records(job,'learning_reviews')
                action='changes' if not any(row['status']=='changes_requested' for row in reviews) else 'approve'
                decision={'action':action,'hash':waiting['hash']}
                if action=='changes':decision['feedback']='MOCK 验收：明确保留商品原始颜色。'
                queue.enqueue(job,'learning_decision',{'review_id':waiting['review_id'],'decision':decision})
            else:time.sleep(1)
        elif reason=='login':
            login_since=login_since or time.time()-1
            if resume_login(queue,options,login_since):
                queue.enqueue(job);login_since=None
            else:time.sleep(2)
        elif reason in {'image_pending','image_timeout'}:
            operations=[row for row in queue.store.records(job,'image_operations') if row['status']=='running' and row.get('external_id')]
            if len(operations)!=1:
                raise VerificationFailed('缺少可查询的唯一远端图片任务，停止验收。')
            operation=operations[0]
            time.sleep(min(30,max(1,operation.get('external_state',{}).get('poll_after_seconds',2))))
            queue.enqueue(job,'reconcile',{'stage':operation['stage']})
        elif reason=='platform_budget':
            retry=(queue.store.get(job,'waiting','current') or {}).get('retry_at')
            if not retry:
                raise VerificationFailed('采集限额暂停缺少有效的恢复时间。')
            if retry<=time.time():queue.enqueue(job)
            else:time.sleep(min(2,retry-time.time()))
        elif reason=='resource_busy' or status=='running':
            time.sleep(1)
        else:
            raise VerificationFailed(f'不能继续验收，待处理原因 {reason}')
    raise VerificationFailed('任务超过验收等待上限。')


def review_checks(store,job,mode,delivery,validator,checks):
    approved=store.records(job,'accepted_store_skill_exports')
    if len(approved)!=1:
        raise VerificationFailed('完成的 v2 任务缺少唯一验收包。')
    skill=approved[0]
    archive=Path(skill['archive'])
    with zipfile.ZipFile(archive) as package:
        prefix=skill['name']+'/'
        files={name.removeprefix(prefix):package.read(name) for name in package.namelist()}
    fields,_=validate_skill(files,skill['name'])
    checks['skill_accepted']=fields['metadata'].get('accepted') is True and file_hash(archive)==skill['sha256']
    checks['skill_directory_matches']=all((Path(skill['entry']).parent/name).read_bytes()==data for name,data in files.items())
    with TemporaryDirectory(prefix='vsa-skill-verify-') as temp:
        directory=Path(temp)/skill['name']
        for name,data in files.items():
            path=directory/name;path.parent.mkdir(parents=True,exist_ok=True);path.write_bytes(data)
        check=subprocess.run([sys.executable,str(directory/'scripts/name_outputs.py'),'1','首图','确定'],
            cwd=temp,capture_output=True,text=True,timeout=10)
        checks['clean_skill_load']=check.returncode==0 and json.loads(check.stdout)['marked']=='01-首图-确定.png'
        if validator:
            check=subprocess.run([sys.executable,str(validator),str(directory)],cwd=temp,capture_output=True,text=True,timeout=30)
            checks['skill_creator']=check.returncode==0
        else:checks['skill_creator']=None
    checks['human_revision']=len(store.records(job,'learning_decisions' if mode=='A' else 'image_set_verdicts'))>=2
    if mode=='A':
        checks['no_image_generation']=store.counters(job).get('image_calls',0)==0
    else:
        with zipfile.ZipFile(delivery['archive']) as package:
            outputs=json.loads(package.read('manifest.json'))['outputs']
            report=json.loads(package.read('report.json'))
            checks['skipped_slots_explained']={row['slot_id'] for row in outputs if row['certainty']=='跳过' and row['file'].endswith('.txt') and package.read(row['file']).strip()}=={
                slot['id'] for slot in report['plan']['slots'] if slot['blocked_reason']}
            checks['outputs_labeled']=all('-'+row['certainty'] in row['file'] and package.read(row['file'])==package.read(row['clean_file'])
                for row in outputs if row['certainty']!='跳过')
    return skill


def allocate(root,ident):
    process=subprocess.run([sys.executable,str(PROJECT/'scripts/new_verification_job.py'),'--root',str(root),
        '--job-id',ident],capture_output=True,text=True)
    if process.returncode:raise VerificationFailed(process.stderr.strip())
    return Path(json.loads(process.stdout)['data_dir'])


def read_m2(metrics,*,mock,scope='references'):
    collection=json.loads(metrics.read_bytes()) if metrics.is_file() else {}
    return collection,m2_report(collection,mock=mock,scope=scope)


def print_m2(result):
    for key,value in result['checks'].items():
        status='NOT_APPLICABLE' if key in result['not_applicable'] else 'NOT_RUN' if value is None else 'PASS' if value else 'FAIL'
        notify(f'm2_{key}\t{status}')
    notify(f'M2\t{result["status"]}')


def collection_stage(args,config,root,ident):
    from visual_style_agent.domain import NeedsInput
    from visual_style_agent.tmall import TmallPlatform,product_link

    stage=args.stage;checks={};completed=False;initial=source_snapshot()
    report={'job_id':ident,'stage':stage,'execution':config.execution,'checks':checks,'model_calls':0,'image_generation_calls':0}
    deadline=time.monotonic()+args.timeout
    def guard():
        if time.monotonic()>=deadline:raise NeedsInput('platform_timeout','采集阶段超过验收时间上限。')
    assets=root/'assets'
    options=config.platform_options|TMALL_REFERENCE_OPTIONS|{'seed_url':product_link(args.seed)['canonical_url'],'source_mode':'browser',
        'asset_directory':str(assets),'shared_collection_session':True,'collection_guard':guard,'discovery_count':TMALL_REFERENCE_COUNT}
    try:
        state=session_status(options)
        if state['status']!='authenticated':
            raise VerificationFailed('专用浏览器尚未完成授权或账号处于暂停状态。')
        collector=TmallPlatform(options)
        products=[collector.collect_measured_seed()] if stage=='seed' else collector.collect_reference_set()['products']
        report['products']=[{'id':row['id'],'source_url':row['source_url'],'sha256':row['sha256']} for row in products]
        checks['product_count']=len(products)==(1 if stage=='seed' else TMALL_REFERENCE_COUNT+1)
        checks['distinct_products']=len({row['source_url'] for row in products})==len({row['sha256'] for row in products})==len(products)
        checks['seed_identity']=bool(products) and products[0]['source_url']==options['seed_url']
        completed=True
    except (AgentError,VerificationFailed,OSError,TypeError,ValueError,KeyError) as error:
        report['error']=str(error);report['reason']=getattr(error,'reason',None)
    except KeyboardInterrupt:
        report['error']='操作者中止验收。'
    try:
        collection,report['m2']=read_m2(assets/'collection-metrics.json',mock=False,scope=stage)
    except (OSError,ValueError,KeyError,TypeError,AttributeError):
        collection={};report['m2']=m2_report({},mock=False,scope=stage)
        report.setdefault('error','采集证据缺失或损坏。')
    report['collection']=collection
    if stage=='references':checks['collection_within_30_minutes']=within_collection_target(collection)
    events=collection.get('risk_events',[])
    checks['no_account_limit_wait']=bool(collection) and not collection.get('budget_waits') and not any(
        row.get('reason')=='platform_budget' for row in collection.get('interruptions',[]))
    navigations=collection.get('navigations',[])
    checks['navigation_under_ten_minute_cap']=bool(navigations) and all(
        type(row.get('account_counts',{}).get('ten_minutes')) is int and 0<row['account_counts']['ten_minutes']<30 for row in navigations)
    if stage=='seed':
        checks['one_seed_navigation']=len(navigations)==1 and navigations[0]['kind']=='navigate'
        checks['no_platform_signal']='risk_events' in collection and not events
    checks['source_unchanged']=initial==source_snapshot()
    report['passed']=completed and report['m2']['status']=='passed' and all(checks.values())
    path=root.parent/'report.json';write_json(path,report)
    print_m2(report['m2'])
    for key,value in checks.items():notify(f'{key}\t{"PASS" if value else "FAIL"}')
    if 'error' in report:notify(report['error'])
    notify(f'验收报告 {path}')
    return 0 if report['passed'] else 1


def within_collection_target(collection):
    elapsed=collection.get('wall_seconds')
    return collection.get('status')=='completed' and type(elapsed) in (int,float) and 0<=elapsed<=1800


QUALITY_CHECKS={
    'sequence_and_design':'对照同店实图检查图序、构图、色调与材质表达。',
    'sku_skc':'对照商品资料检查 SKU/SKC 命名是否可用及未知项是否明确。',
    'generated_comparison':'并排核对该 Skill 生成的图片与来源参考，检查风格迁移及目标商品保真。',
}


def quality_targets(store,job,skill,delivery,mode):
    targets={'skill':{'directory':str(Path(skill['entry']).parent),'entry':skill['entry'],
                     'path':skill['archive'],'sha256':skill['sha256']},'image_set':None}
    if mode=='B':targets['image_set']={'path':delivery['archive'],'sha256':delivery['sha256']}
    template={'skill_sha256':skill['sha256'],'image_set_sha256':delivery['sha256'] if mode=='B' else None,'reviewer':'',
        'checks':{key:{'passed':None,'notes':''} for key in QUALITY_CHECKS}}
    references=[{'id':row['id'],'source_url':row['source_url'],'path':row['asset'],'sha256':row['sha256']}
        for row in store.records(job,'products')]
    return targets,template,references


def record_quality_review(report_path,review_path):
    report=json.loads(report_path.read_bytes())
    if report.get('execution')!='custom' or report.get('mode')!='B' or not report.get('checks',{}).get('skill_accepted'):
        raise VerificationFailed('质量里程碑需要已交付的真实模式 B Skill 和套图。')
    targets=report['quality']['targets']
    review=json.loads(review_path.read_bytes())
    if not isinstance(review.get('reviewer'),str) or not review['reviewer'].strip():
        raise VerificationFailed('请记录实际评审人。')
    for key in ('skill','image_set'):
        artifact=targets[key]
        if artifact['sha256']!=review.get(key+'_sha256') or file_hash(Path(artifact['path']))!=artifact['sha256']:
            raise VerificationFailed('评审文件与当前 Skill 或套图哈希不一致。')
    skill=targets['skill']
    if 'directory' in skill:
        from visual_style_agent.skill_directory import local_directory
        actual=local_directory({'archive':skill['path'],'sha256':skill['sha256']})
        if any(actual[key]!=skill.get(key) for key in ('directory','entry')):
            raise VerificationFailed('评审目录与当前 Skill 不一致。')
    references=report['quality'].get('references',[])
    if not references or any(file_hash(Path(row['path']))!=row['sha256'] for row in references):
        raise VerificationFailed('对照原图缺失或哈希已改变。')
    rows=review['checks']
    if set(rows)!=set(QUALITY_CHECKS) or any(type(row.get('passed')) is not bool or
            not isinstance(row.get('notes'),str) or not row['notes'].strip() for row in rows.values()):
        raise VerificationFailed('三项都需要人工结论和对照说明。')
    result={'verdict':'passed' if all(row['passed'] for row in rows.values()) else 'failed',
        'report_sha256':file_hash(report_path),'review':review}
    destination=report_path.parent/'quality-review.json'
    if destination.exists():
        if json.loads(destination.read_bytes())!=result:raise VerificationFailed('已有不同评审记录，请使用新验收任务。')
    else:write_json(destination,result)
    notify(f'人工质量评审 {result["verdict"]}，记录 {destination}')
    return 0 if result['verdict']=='passed' else 1


def main(argv=None):
    parser=argparse.ArgumentParser(description='Drive a fresh v2 verification job and record its evidence.')
    parser.add_argument('--stage',choices=['seed','references','full'],default='full')
    parser.add_argument('--mode',choices=['A','B'],default='A')
    parser.add_argument('--seed')
    parser.add_argument('--config',type=Path)
    parser.add_argument('--record-quality',type=Path,metavar='REPORT')
    parser.add_argument('--quality-review',type=Path,metavar='REVIEW_JSON')
    parser.add_argument('--verification-root',type=Path,default=PROJECT/'verification')
    parser.add_argument('--job-id')
    parser.add_argument('--target',type=Path)
    parser.add_argument('--category')
    parser.add_argument('--colors')
    parser.add_argument('--sizes')
    parser.add_argument('--workbench-port',type=int,default=8765)
    parser.add_argument('--timeout',type=int,default=1800)
    parser.add_argument('--skill-validator',type=Path)
    parser.add_argument('--live',action='store_true')
    parser.add_argument('--smoke',action='store_true',help='Use fixture-only review decisions for a MOCK mode A smoke test')
    args=parser.parse_args(argv)
    if args.record_quality or args.quality_review:
        if not (args.record_quality and args.quality_review):parser.error('Supply both --record-quality and --quality-review')
        try:return record_quality_review(args.record_quality,args.quality_review)
        except (VerificationFailed,OSError,ValueError,KeyError,TypeError,AttributeError) as error:parser.error(str(error))
    if not args.seed or not args.config:parser.error('Supply --seed and --config')
    if args.stage!='full' and (args.mode!='A' or args.target or args.smoke):parser.error('Collection stages accept only a live seed and configuration')
    if args.mode=='A' and args.target:parser.error('Mode A does not take a target image')
    if args.mode=='B' and not all((args.target,args.category,args.colors,args.sizes)):parser.error('Mode B requires --target, --category, --colors and --sizes')
    config=AgentConfig.model_validate(json.loads(args.config.read_bytes())|{'production_workflow_version':2})
    mock=config.execution=='mock'
    if args.stage!='full' and mock:parser.error('Collection stages require the live browser configuration')
    if args.smoke and (not mock or args.mode!='A'):parser.error('--smoke is only supported for MOCK mode A')
    if not mock and (not args.live or os.environ.get('VSA_TMALL_LIVE_ENABLED')!='1'):
        parser.error('Live verification requires --live and an already authorized platform configuration')
    if not mock and not config.platform_options.get('session_directory'):
        parser.error('Live verification requires the dedicated shared platform_options.session_directory for account limits')
    if not mock and config.platform_adapter!='visual_style_agent.tmall:TmallPlatform':
        parser.error('Live verification currently requires the Tmall browser collector')
    if not mock and (config.platform_options.get('capture_manifest') or config.platform_options.get('reference_manifest')):
        parser.error('Live verification requires a fresh collection rather than a saved capture')
    if not mock:
        from visual_style_agent.tmall import product_link
        seed=product_link(args.seed)
        if not seed or seed['product_id']=='985419170484':
            parser.error('Live verification requires a new Tmall product link')
        if config.platform_options.get('source_mode','browser')!='browser':
            parser.error('Live verification requires browser collection')
    if args.stage!='full':
        ident=args.job_id or f'e2e-{args.stage}-{uuid.uuid4().hex[:8]}'
        try:root=allocate(args.verification_root,ident)
        except VerificationFailed as error:parser.error(str(error))
        return collection_stage(args,config,root,ident)
    if args.skill_validator:args.skill_validator=args.skill_validator.resolve()
    if not mock and not args.skill_validator:parser.error('Supply --skill-validator pointing to the official quick_validate.py')
    product_info={'category':args.category,'colors':(args.colors or '').split(','),'sizes':(args.sizes or '').split(',')}
    request=production_request(args.seed,config,target=str(args.target.resolve()) if args.target else None,product_info=product_info)
    if request['config']['total_token_limit']!=2_000_000:parser.error('Verification requires a 2,000,000 combined token ceiling')
    ident=args.job_id or f'e2e-{args.mode.lower()}-{uuid.uuid4().hex[:8]}'
    try:root=allocate(args.verification_root,ident)
    except VerificationFailed as error:parser.error(str(error))
    initial=source_snapshot()
    checks={};report={'job_id':ident,'mode':args.mode,'execution':config.execution,'checks':checks,
        'baseline':json.loads((PROJECT/'verification/baseline-v2.json').read_bytes()),'source_sha256':digest(initial),'passed':False}
    completed=False
    queue=worker=server=thread=None
    prior_port=os.environ.get('VSA_WORKBENCH_PORT')
    try:
        queue=Scheduler(root);worker=Worker(root);ingress=Ingress(queue.store)
        server=APIServer(root,port=args.workbench_port)
        os.environ['VSA_WORKBENCH_PORT']=str(server.server_port)
        thread=threading.Thread(target=server.serve_forever,kwargs={'poll_interval':.2},daemon=True);thread.start()
        notify(f'操作工作台 http://127.0.0.1:{server.server_port}/operator，连接令牌文件 {root / "api-token"}')
        invalid=ingress.submit(request|{'items':['https://detail.tmall.com/item.htm']})
        wait_for_link(queue,ingress,invalid,{},min(30,args.timeout),time.time(),expected_invalid=True)
        checks['invalid_link_no_run']=True
        started=time.time();batch=ingress.submit(request)
        job=wait_for_link(queue,ingress,batch,options_for(request,root),args.timeout,started)
        report['run_id']=job
        report['states']=[]
        drive(queue,worker,job,options_for(request,root),args.timeout,args.smoke,report['states'])
        delivery=export_delivery(queue.store,job)
        skill=review_checks(queue.store,job,args.mode,delivery,args.skill_validator,checks)
        if not mock:
            targets,template,references=quality_targets(queue.store,job,skill,delivery,args.mode)
            report['quality']={'status':'pending_human' if args.mode=='B' else 'needs_real_image_set',
                'targets':targets,'criteria':QUALITY_CHECKS,'references':references}
            if args.mode=='B':write_json(root.parent/'quality-review-template.json',template)
        ledger=ModelLedger(queue.store).snapshot(job)
        tokens=ledger['total_tokens'];report['tokens']=tokens
        checks['combined_tokens']=not tokens['overrun'] and tokens['used']<=2_000_000
        checks['ledger_reconciled']=reconcile(queue.store,job)['ok'] and all(row['status']=='settled' for row in ledger['calls'])
        details=[queue.store.get(job,'model_call_details',row['id'],{}) for row in ledger['calls'] if row['reservation'].get('kind')!='image_calls']
        attempts=sum(row.get('attempt',1)>1 for row in details);rate=attempts/len(details) if details else None
        report['protocol_retries']={'count':attempts,'model_calls':len(details),'ratio':rate}
        checks['protocol_retry_ratio']=None if mock else rate is not None and rate<=.10
        products=queue.store.records(job,'products')
        checks['collection_product_count']=len(products)==request['config']['reference_count']+1
        checks['apparel_scope']=None if mock else bool(products) and all(
            re.search(r'服|衣|裤|裙|衫|西装|背心|套装|马甲|夹克|冲锋|风衣|大衣',row['category'])
            and not re.search(r'被套|家纺|鞋|帽类|斜挎包|床品',row['category']) for row in products)
        checks['no_midrun_approval']=not any(state['status']=='waiting_input' and state['reason'] not in {
            'production_start','learning_review','image_set_review','login','image_pending','image_timeout','platform_budget','resource_busy'} for state in report['states'])
        report['delivery']={key:delivery[key] for key in ('directory','entry','archive','sha256') if key in delivery}
        completed=True
    except (AgentError,VerificationFailed,OSError,ValueError,KeyError,TypeError,zipfile.BadZipFile,subprocess.SubprocessError) as error:
        report['error']=str(error)
    except KeyboardInterrupt:
        report['error']='操作者中止验收。'
    finally:
        metrics=root/'jobs'/report.get('run_id','missing')/'assets'/'collection-metrics.json'
        try:
            report['collection'],report['m2']=read_m2(metrics,mock=mock)
        except (OSError,ValueError,KeyError,TypeError,AttributeError):
            report.pop('collection',None)
            report.setdefault('error','采集指标无法读取或结构无效。')
            completed=False
            report['m2']=m2_report({},mock=mock)
        collection=report.get('collection',{})
        report['comparison']={
            'wall_seconds':{'current':collection.get('wall_seconds'),'baseline':report['baseline']['collection']['wall_seconds_first_attempt_through_successful_graph_checkpoint']},
            'collection_reentries':{'current':max(0,collection['attempts']-1) if type(collection.get('attempts')) is int else None,'baseline':report['baseline']['collection']['reentries_before_forecast']},
            'protocol_retries':{'current':report.get('protocol_retries',{}).get('count'),'baseline':report['baseline']['format_retries_reported_by_technical_plan']},
        }
        checks['source_unchanged']=source_snapshot()==initial
        report['workflow_passed']=completed and all(value is True or (mock and value is None) for value in checks.values())
        report['passed']=report['workflow_passed'] and (mock or report['m2']['status']=='passed')
        report['live_acceptance']=not mock and report['passed']
        path=root.parent/'report.json';write_json(path,report)
        for key,value in checks.items():
            notify(f'{key}\t{("PASS" if value else "FAIL") if value is not None else "NOT_RUN"}')
        print_m2(report['m2'])
        if 'error' in report:notify(report['error'])
        notify(f'验收报告 {path}')
        if thread:server.shutdown();thread.join()
        if server:server.server_close()
        if worker:worker.close()
        if queue:queue.close()
        if prior_port is None:os.environ.pop('VSA_WORKBENCH_PORT',None)
        else:os.environ['VSA_WORKBENCH_PORT']=prior_port
    return 0 if report['passed'] else 1


if __name__=='__main__':
    raise SystemExit(main())
