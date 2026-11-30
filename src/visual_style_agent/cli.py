from __future__ import annotations

import argparse
import json
import shutil
import sys
import time
import subprocess
from pathlib import Path

from .domain import AgentConfig, AgentError, InjectedCrash, NeedsInput, read_config
from .engine import Agent
from .review import deliver
from .storage import canonical, single_task_lock


def compact(result):
    result=dict(result)
    if result.get("review"):
        review=result["review"]
        result["review"]={"id":review["id"],"hash":review["hash"],"status":review["status"],
                          "skill":review["bundle"]["artifact"],"outputs":review["bundle"]["outputs"]}
    if result.get("config") and result.get("task_id"):
        result["config"]={k:result["config"][k] for k in ("execution","model_id","reference_count")}
    return result


def queue_main(args):
    from .scheduler import Scheduler
    from .worker import Worker
    from .links import Ingress, LinkWorker, start_link_workers
    from .service import Service
    scheduler=Scheduler(args.data_dir)
    try:
        if args.command=="serve":
            from .api import APIServer
            server=APIServer(args.data_dir,args.host,args.port,origins=args.origin,with_worker=args.with_worker)
            print(json.dumps({"url":f"http://127.0.0.1:{server.server_port}","token_file":str(args.data_dir.resolve()/"api-token")}),flush=True)
            try:server.serve_forever(poll_interval=.2)
            finally:server.server_close()
            return 0
        elif args.command=="link-worker":
            import threading
            stop=threading.Event()
            threads=start_link_workers(args.data_dir,stop)
            try:
                while True:
                    if args.once:
                        pending=scheduler.store.db.execute("""SELECT COUNT(*) FROM link_checks c
                            JOIN batch_items i ON i.id=c.item_id JOIN batches b ON b.id=i.batch_id
                            WHERE c.status IN ('pending','running') AND NOT (json_extract(b.request,'$.config.collection_only')=1
                            AND COALESCE(json_extract(b.request,'$.config.platform_options.collection_dataset_version'),0)=1)
                            AND NOT EXISTS (SELECT 1 FROM collection_holds h
                            WHERE h.resource='account:' || json_extract(b.request,'$.config.platform_options.account_id'))""").fetchone()[0]
                        if not pending:break
                    stop.wait(.1)
            finally:
                stop.set()
                for thread in threads:thread.join(timeout=7)
            return 0
        elif args.command=="worker":
            if args.max_runs<1 or args.poll_interval<=0:raise AgentError("Worker limits must be positive")
            worker=Worker(args.data_dir,args.project)
            try:
                while True:
                    results=worker.drain(args.max_runs)
                    for result in results:print(json.dumps(compact(result),ensure_ascii=False),flush=True)
                    if not args.forever:return 0
                    time.sleep(min(args.poll_interval,60))
            finally:worker.close()
        elif args.command in {'batch','production'}:
            if args.command=='production':
                from .production import production_request,production_config
                request=production_request(args.url,production_config(args.config),brief=args.brief,target=args.target,
                    product_info=json.loads(args.product_info.read_text()) if args.product_info else None)
            else:request=json.loads(args.file.read_text())
            if isinstance(request,list):request={"items":request}
            if args.command=='batch' and args.config:request["config"]=read_config(args.config).model_dump()
            ident=Ingress(scheduler.store).submit(request,args.key)
            quick=LinkWorker(args.data_dir)
            try:quick.drain(mock_only=True)
            finally:quick.close()
            if scheduler.store.db.execute("SELECT 1 FROM link_checks WHERE status='pending'").fetchone():
                subprocess.Popen([sys.executable,"-B","-m","visual_style_agent","--data-dir",str(args.data_dir.resolve()),"link-worker","--once"],
                    stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,start_new_session=True)
            service=Service(args.data_dir)
            try:result=service.batch(ident)
            finally:service.close()
        elif args.command=="batch-status":
            service=Service(args.data_dir)
            try:result=service.batch(args.id)
            finally:service.close()
        elif args.command=="queue-run":
            result=scheduler.run(args.id)
            recovery=scheduler.collection_recovery_actions(result)
            if recovery is not None:result['collection_recovery_actions']=recovery
            if scheduler.store.get(args.id,'collection_recovery','import'):
                result['collection_result']=scheduler.store.get(args.id,'reference_sets','complete')
        elif args.command=="tasks":
            service=Service(args.data_dir)
            try:result={"tasks":service.tasks()}
            finally:service.close()
        elif args.command in {"nodes","snapshot","pending","events"}:
            service=Service(args.data_dir)
            try:
                if args.command=="nodes":result={"run_id":args.run,"nodes":service.run(args.run)["nodes"]}
                elif args.command=="snapshot":result=service.snapshot()
                elif args.command=="pending":result={"pending":service.pending()}
                else:result=service.events(args.after,args.limit)
            finally:service.close()
        elif args.command=="identify":
            changes={"category":args.category}
            if args.brand_id or args.brand_name:
                changes["brand"]={"namespace":args.namespace,"id":args.brand_id,"name":args.brand_name}
            if args.product_id:changes["product_id"]=args.product_id
            result=Ingress(scheduler.store).identify(args.item,changes)
        elif args.command=='production-start':result=scheduler.enqueue(args.run,'production_start')
        elif args.command=="brand-alias":
            scheduler.intake.alias(args.task,args.alias,args.namespace)
            result={"task":args.task,"alias":args.alias}
        elif args.command=="queue-resume-autofix":
            from .model_recovery import resume_visual_autofix
            result=resume_visual_autofix(scheduler,args.run)
        elif args.command=="queue-priority":
            scheduler.priority(args.run,args.priority);result=scheduler.run(args.run)
        elif args.command=="queue-unblock":
            scheduler.unblock(args.resource);result={"resource":args.resource,"status":"unblocked"}
        elif args.command=="queue-collection-recovery":
            result=scheduler.recover_collection(args.run,args.action)
        elif args.command=="queue-import-collection":
            from .collection_recovery import import_collection
            result=import_collection(scheduler,args.directory,AgentConfig.model_validate(json.loads(args.config.read_bytes())))
        else:
            limits={k:getattr(args,k) for k in ("model_requests","tool_calls","image_calls") if getattr(args,k) is not None}
            scheduler.increase_budget(args.scope,args.id,limits);result={"budget":scheduler.budget(args.scope,args.id)}
        print(json.dumps(compact(result),ensure_ascii=False,indent=2))
        return 0
    except (AgentError,ValueError,OSError) as error:
        print(json.dumps({"error":str(error)},ensure_ascii=False),file=sys.stderr);return 2
    except KeyboardInterrupt:
        return 130
    finally:scheduler.close()


def main(argv=None):
    parser=argparse.ArgumentParser(description="Local visual style workflow. Default is explicitly MOCK.")
    parser.add_argument("--data-dir",type=Path,default=Path(".agent-data"))
    parser.add_argument("--project",type=Path,default=Path(__file__).resolve().parents[2])
    sub=parser.add_subparsers(dest="command",required=True)
    cmd=sub.add_parser("platform-pilot",help="用已审核的平台包和专用账号冻结一套内部验收样本")
    cmd.add_argument("url",nargs="?")
    cmd.add_argument("--url",dest="pilot_url")
    cmd.add_argument("--candidate-url",action="append",default=[],help="补充一个已知的唯品会同档期参考商品，可重复")
    cmd.add_argument("--profile-id")
    sub.add_parser("platform-tmall-offline-check",help="核对天猫离线回归并登记证据")
    cmd=sub.add_parser("platform-survey",help="勘察一个商品页并冻结脱敏证据")
    cmd.add_argument("--url",required=True)
    cmd.add_argument("--platform",required=True,choices=["vip"])
    cmd.add_argument("--profile-id")
    cmd.add_argument("--recheck-original",action="store_true",help="人工恢复后复查暂停记录中的原商品一次")
    for name,help_text in [('platform-survey-rebind','离线重放快照，按当前包重建勘察记录'),
                           ('platform-survey-infer','为关键词冲突或缺失的快照取得文本模型回执')]:
        cmd=sub.add_parser(name,help=help_text)
        cmd.add_argument('--platform',required=True,choices=['vip'])
        cmd.add_argument('--from-package')
    cmd=sub.add_parser("platform-admission-review",help="导出审核页或导入人工决定")
    cmd.add_argument("--platform",required=True,choices=["vip"])
    action=cmd.add_mutually_exclusive_group()
    action.add_argument("--import",dest="decision_file",type=Path)
    action.add_argument("--job")
    cmd=sub.add_parser("platform-pilot-accept",help="用已审核的试采清单启动冻结蒸馏")
    cmd.add_argument("--manifest",type=Path,required=True)
    cmd.add_argument("--config",type=Path,required=True)
    cmd.add_argument("--provider-token-limits",action="store_true",help="仅本套已审核试采使用模型输出规格，保留金额、调用和审核限制")
    cmd=sub.add_parser("platform-admission-status",help="列出试采和正式准入的计数与缺项")
    cmd.add_argument("--platform",required=True,choices=["vip","taobao","jd","tmall"])
    cmd=sub.add_parser("platform-repair-propose",help="回放平台包修复建议并提交人工审核")
    cmd.add_argument("ticket")
    mode=cmd.add_mutually_exclusive_group(required=True)
    mode.add_argument("--proposal",type=Path)
    mode.add_argument("--config",type=Path,help="使用已授权的独立文本模型配置生成修复建议")
    for command in ["create","demo","execute"]:
        cmd=sub.add_parser(command)
        cmd.add_argument("--config",type=Path)
        cmd.add_argument("--job-id")
        cmd.add_argument("--seed",default="mock://catalog/seed")
        cmd.add_argument("--mode",choices=["product_art","concept_design","detail_page"],default="product_art")
        cmd.add_argument("--target")
        cmd.add_argument("--brief",default="")
        if command=="execute":
            cmd.add_argument("--skill",required=True)
            cmd.add_argument("--hash",required=True)
        if command=="demo":
            cmd.add_argument("--crash-after-round",type=int)
            cmd.add_argument("--hard-crash",action="store_true")
    cmd=sub.add_parser('skill-recheck',help='只读复查 Skill 目录')
    cmd.add_argument('directory',type=Path)
    cmd.add_argument('--measurement-map',type=Path,metavar='DIR',help='导出旧训练测量的逐图归并确认表')
    cmd=sub.add_parser('skill-wait',help='定向重试冻结的蒸馏等待项')
    cmd.add_argument('job')
    cmd.add_argument('hash')
    cmd.add_argument('choice',choices=['exclude','keep','retry'])
    cmd=sub.add_parser('skill-review',help='浏览、纳入候选或导入页面导出的决定')
    group=cmd.add_mutually_exclusive_group(required=True)
    group.add_argument('--run')
    group.add_argument('--adopt',type=Path)
    group.add_argument('--import',dest='decision_file',type=Path)
    cmd.add_argument('--export',action='store_true')
    cmd=sub.add_parser("skill-directory",help="查看最新蒸馏版本的标准目录，也可从原归档恢复")
    cmd.add_argument("job")
    for command in ["run","resume","status","review","cancel","notify-retry"]:
        cmd=sub.add_parser(command);cmd.add_argument("job")
    for command in ["approve","changes","reject"]:
        cmd=sub.add_parser(command);cmd.add_argument("job");cmd.add_argument("--review",required=True)
        cmd.add_argument("--hash",required=True)
        if command=="approve":
            cmd.add_argument("--scope",choices=["generation","skill"],default="generation")
            cmd.add_argument('--assessment',type=Path,help='Human style/product assessment JSON file')
        if command=="changes":
            cmd.add_argument("--feedback",required=True)
            cmd.add_argument("--change-scope",choices=["task","skill"],default="task")
    cmd=sub.add_parser("input");cmd.add_argument("job")
    cmd.add_argument("--target");cmd.add_argument("--brief");cmd.add_argument("--feedback")
    cmd.add_argument('--production',type=Path,help='Frozen template/strategy/label selection JSON file')
    cmd=sub.add_parser('learning-decision');cmd.add_argument('job');cmd.add_argument('--review',required=True);cmd.add_argument('--hash',required=True)
    cmd.add_argument('--action',choices=['approve','changes','reject'],required=True);cmd.add_argument('--feedback')
    cmd.add_argument('--refresh-observations',action='store_true')
    cmd=sub.add_parser('learning-refine');cmd.add_argument('job');cmd.add_argument('--base-hash',required=True)
    cmd.add_argument('--feedback',required=True);cmd.add_argument('--refresh-observations',action='store_true')
    cmd.add_argument('--new-reference',action='append',default=[])
    cmd=sub.add_parser('model-budget');cmd.add_argument('job');cmd.add_argument('--scope',choices=['run','task','batch']);cmd.add_argument('--limits',type=Path)
    cmd.add_argument('--call-id');cmd.add_argument('--receipt',type=Path)
    cmd.add_argument('--allow-unknown-call');cmd.add_argument('--note')
    cmd=sub.add_parser('model-reconcile');cmd.add_argument('job',nargs='?');cmd.add_argument('--call')
    report=cmd.add_mutually_exclusive_group(required=True)
    report.add_argument('--receipt',type=Path);report.add_argument('--no-charge',action='store_true')
    report.add_argument('--at-reserved',action='store_true');report.add_argument('--list',action='store_true',dest='list_calls')
    cmd.add_argument('--note')
    cmd=sub.add_parser('model-switch');cmd.add_argument('job');cmd.add_argument('--note',required=True)
    cmd=sub.add_parser('production-report');cmd.add_argument('job');cmd.add_argument('--output',type=Path)
    cmd=sub.add_parser('model-maintenance');cmd.add_argument('job',nargs='?')
    cmd.add_argument('--all',action='store_true')
    cmd=sub.add_parser('learning-forecast');cmd.add_argument('job');cmd.add_argument('--output',type=Path)
    cmd=sub.add_parser('learning-evaluate');cmd.add_argument('job');cmd.add_argument('--hash',required=True);cmd.add_argument('--file',type=Path,required=True)
    cmd=sub.add_parser('learning-eval-prepare');cmd.add_argument('job');cmd.add_argument('--base-hash',required=True)
    cmd.add_argument('--candidate-hash');cmd.add_argument('--manifest',type=Path);cmd.add_argument('--total-token-limit',type=int);cmd.add_argument('--output',type=Path)
    cmd=sub.add_parser('learning-stage-budget');cmd.add_argument('job');cmd.add_argument('--stage',required=True)
    cmd.add_argument('--limits',type=Path,required=True);cmd.add_argument('--reason',required=True)
    cmd.add_argument('--operator',required=True);cmd.add_argument('--remaining-work',required=True)
    cmd=sub.add_parser("budget");cmd.add_argument("job")
    for name in ["model-requests","tool-calls","image-calls","stage-requests","stage-tools"]:
        cmd.add_argument("--"+name,type=int)
    cmd=sub.add_parser("references");cmd.add_argument("job")
    cmd.add_argument("--candidates",type=Path)
    cmd.add_argument("--retry-unavailable",action="store_true")
    cmd=sub.add_parser("reconcile");cmd.add_argument("job");cmd.add_argument("--stage",required=True)
    cmd.add_argument("--result",type=Path);cmd.add_argument("--note",default="")
    cmd.add_argument("--retry-failed",action="store_true")
    cmd.add_argument('--retry-unknown',metavar='OPERATION_ID')
    cmd.add_argument('--recover-submission',metavar='OPERATION_ID')
    cmd=sub.add_parser("batch");cmd.add_argument("--file",type=Path,required=True)
    cmd.add_argument("--key");cmd.add_argument("--config",type=Path)
    cmd=sub.add_parser('production');cmd.add_argument('url');cmd.add_argument('--config',type=Path,required=True)
    cmd.add_argument('--key');cmd.add_argument('--brief',default='');cmd.add_argument('--target')
    cmd.add_argument('--product-info',type=Path)
    cmd=sub.add_parser('production-start');cmd.add_argument('run')
    cmd=sub.add_parser('image-set-decision');cmd.add_argument('job');cmd.add_argument('--review',required=True);cmd.add_argument('--file',required=True,type=Path)
    cmd=sub.add_parser('image-set-export');cmd.add_argument('job')
    cmd=sub.add_parser('production-preflight');cmd.add_argument('--config',type=Path,required=True)
    cmd=sub.add_parser('delivery');cmd.add_argument('job');cmd.add_argument('--export',action='store_true')
    cmd=sub.add_parser('acceptance-compare');cmd.add_argument('jobs',nargs='+')
    for name in ("batch-status","queue-run"):
        cmd=sub.add_parser(name);cmd.add_argument("id")
    sub.add_parser("tasks")
    cmd=sub.add_parser("worker");cmd.add_argument("--max-runs",type=int,default=100)
    cmd.add_argument("--forever",action="store_true");cmd.add_argument("--poll-interval",type=float,default=1)
    cmd=sub.add_parser("identify");cmd.add_argument("item")
    cmd.add_argument("--brand-id");cmd.add_argument("--brand-name");cmd.add_argument("--namespace",default="user")
    cmd.add_argument("--category",required=True);cmd.add_argument("--product-id")
    cmd=sub.add_parser("brand-alias");cmd.add_argument("task");cmd.add_argument("--alias",required=True)
    cmd.add_argument("--namespace",default="user")
    cmd=sub.add_parser("queue-resume-autofix",help="从已结算并拒绝的自动修正补丁续跑原蒸馏任务");cmd.add_argument("run")
    cmd=sub.add_parser("queue-priority");cmd.add_argument("run");cmd.add_argument("--priority",type=int,required=True)
    cmd=sub.add_parser("queue-unblock");cmd.add_argument("resource")
    cmd=sub.add_parser("queue-collection-recovery");cmd.add_argument("run");cmd.add_argument("action",choices=['retry','restart','skip'])
    cmd=sub.add_parser("queue-import-collection");cmd.add_argument("directory",type=Path);cmd.add_argument("--config",required=True,type=Path)
    cmd=sub.add_parser("queue-budget");cmd.add_argument("--scope",choices=["task","batch"],required=True)
    cmd.add_argument("--id",required=True)
    for name in ("model-requests","tool-calls","image-calls"):cmd.add_argument("--"+name,type=int)
    cmd=sub.add_parser("serve");cmd.add_argument("--host",default="127.0.0.1");cmd.add_argument("--port",type=int,default=8765)
    cmd.add_argument("--origin",action="append",default=[])
    cmd.add_argument('--with-worker',action='store_true')
    cmd=sub.add_parser("link-worker");cmd.add_argument("--once",action="store_true")
    cmd=sub.add_parser("nodes");cmd.add_argument("run")
    sub.add_parser("snapshot");sub.add_parser("pending")
    cmd=sub.add_parser("events");cmd.add_argument("--after",type=int,default=0);cmd.add_argument("--limit",type=int,default=100)
    cmd=sub.add_parser("integration-check");cmd.add_argument("--file",type=Path,required=True)
    cmd=sub.add_parser('reference-review',help='Review previously collected images locally, without platform/model calls')
    cmd.add_argument('--manifest',type=Path,required=True);cmd.add_argument('--review',type=Path)
    cmd.add_argument('--output',type=Path,required=True)
    cmd=sub.add_parser('collection-design',help='Distill complete frozen albums using an existing job and its original budget')
    cmd.add_argument('--analysis-id',help='Run a separate, resumable candidate analysis without replacing the active blueprint')
    cmd.add_argument('job');cmd.add_argument('--manifest',type=Path,required=True)
    cmd.add_argument('--output',type=Path,required=True);cmd.add_argument('--batch-size',type=int,default=4)
    cmd=sub.add_parser('collection-review',help='Import a source-bound visual review without model calls or user acceptance')
    cmd.add_argument('job');cmd.add_argument('--review',type=Path,required=True);cmd.add_argument('--output',type=Path,required=True)
    for name in ("platform-login","platform-session","platform-collect","platform-reference-collect"):
        cmd=sub.add_parser(name);cmd.add_argument("--account",required=True)
        cmd.add_argument("--profile",type=Path);cmd.add_argument("--cdp-url")
        if name!="platform-session":cmd.add_argument("--url",required=True)
        if name=="platform-login":
            cmd.add_argument("--timeout",type=int,default=300)
            cmd.add_argument('--collection-auth-check',action='store_true',help=argparse.SUPPRESS)
        if name in {"platform-collect","platform-reference-collect"}:
            cmd.add_argument("--output",type=Path,required=True);cmd.add_argument("--headless",action="store_true")
            cmd.add_argument("--max-images",type=int,default=1 if name=="platform-reference-collect" else 20)
            cmd.add_argument("--media-scope",choices=["full","main"],default="main" if name=="platform-reference-collect" else "full")
        if name=="platform-reference-collect":
            cmd.add_argument("--count",type=int,default=5);cmd.add_argument("--max-pages",type=int,default=3)
            cmd.add_argument("--references-from",type=Path)
    sub.add_parser("doctor")
    args=parser.parse_args(argv)
    if args.command in {'platform-survey','platform-survey-rebind','platform-survey-infer','platform-admission-review','platform-admission-status',
                        'platform-tmall-offline-check','platform-pilot-accept'}:
        from .platforms import admission_records, admission_review, offline_regression, pilot_acceptance, survey
        from .platforms.registry import installed
        package=installed()[getattr(args,'platform','vip')]
        try:
            if args.command=='platform-tmall-offline-check':
                result=offline_regression.run()
            elif args.command=='platform-survey':
                result=survey.observe(args.data_dir,args.platform,args.url,args.profile_id,recheck=args.recheck_original)
            elif args.command in {'platform-survey-rebind','platform-survey-infer'}:
                from .platforms.survey_rebind import run
                result=run(package,args.data_dir,args.from_package,allow_call=args.command=='platform-survey-infer')
            elif args.command=='platform-admission-review':
                if args.decision_file:
                    result=admission_review.apply_decision(package,args.data_dir,json.loads(args.decision_file.read_bytes()),args.project)
                else:
                    result=admission_review.export(package,args.data_dir,args.job)
            elif args.command=='platform-pilot-accept':
                from .production import production_config
                result=compact(pilot_acceptance.start(args.data_dir,args.project,args.manifest,production_config(args.config),provider_token_limits=args.provider_token_limits))
            else:
                result={}
            print(json.dumps(result | {'admission':admission_records.status(installed()[package.config.id])},ensure_ascii=False,indent=2))
            return 0
        except (AgentError,ValueError,OSError) as error:
            print(json.dumps({'reason':getattr(error,'reason','error'),'error':str(error),'admission':admission_records.status(package)},
                             ensure_ascii=False),file=sys.stderr)
            return 1
    if args.command=='platform-pilot':
        from .platforms.accounts import choose
        from .platforms.admission import missing_evidence
        from .platforms.dom_session import ProductSession
        from .platforms.registry import installed, LEGACY, resolve
        from .storage import digest
        try:
            if bool(args.url)==bool(args.pilot_url):raise AgentError('请提供一个试采商品链接')
            link=resolve(args.url or args.pilot_url)
            package=installed()[link['platform']]
            if args.candidate_url and package.config.id!='vip':raise AgentError('补充候选仅适用于唯品会试采')
            if package.config.id==LEGACY:raise AgentError('天猫使用现有工作台复查和采集入口')
            if missing:=missing_evidence(package,pilot=True):raise AgentError('内部试采缺少'+'、'.join(missing))
            options=choose(args.data_dir,package.config.id,args.profile_id) | package.stamp
            directory=args.data_dir/'platform-pilots'/package.config.id/package.sha256/digest([link['canonical_id'],options['account_id']])
            options.update(seed_url=link['canonical_url'],asset_directory=str(directory))
            with ProductSession(options,pilot=True) as session:
                try:
                    candidate_args={'pilot_candidates':args.candidate_url} if args.candidate_url else {}
                    result=package.factory()(options).collect_reference_set(session=session,**candidate_args)
                except (AgentError,ValueError,OSError):
                    if package.config.id=='vip':
                        from .platforms.pilot_acceptance import capture
                        capture(package,link,directory/'reference-set.json',failed=True)
                    raise
            admission_status={}
            if package.config.id=='vip':
                from .platforms.pilot_acceptance import capture
                from .platforms.admission_records import status
                row=capture(package,link,directory/'reference-set.json')
                admission_status={'capture_id':row['capture_id'],'complete':row['complete'],'admission':status(package)}
            print(json.dumps(admission_status | {'manifest':str(directory/'reference-set.json'),'products':len(result['products']),
                              'insufficient_products':result['insufficient_products']},ensure_ascii=False))
            return 0
        except (AgentError,ValueError,OSError) as error:
            print(str(error),file=sys.stderr)
            return 1
    if args.command=='platform-repair-propose':
        from .platforms.repair import propose,generate
        if args.config:
            record=generate(args.data_dir,args.ticket,read_config(args.config),args.project)
        else:
            proposal=json.loads(args.proposal.read_bytes())
            record=propose(args.data_dir,args.ticket,proposal['files'],proposal['explanation'])
        print(json.dumps({k:record[k] for k in ('id','status','candidate_version','report')},ensure_ascii=False))
        return 0
    if args.command=='reference-review':
        from .reference_selection import export_review
        try:result=export_review(args.manifest,args.output,args.review)
        except (AgentError,ValueError,OSError,TypeError,KeyError) as error:
            print(json.dumps({'error':str(error)},ensure_ascii=False),file=sys.stderr);return 2
        print(json.dumps(result,ensure_ascii=False,indent=2));return 0
    if args.command in {"platform-login","platform-session","platform-collect","platform-reference-collect"}:
        from .browser_session import login,session_status
        from .domain import NeedsInput
        options={"account_id":args.account,"session_directory":str(args.data_dir.resolve()/"platform-sessions")}
        if args.profile:options["profile_directory"]=str(args.profile.resolve())
        if args.cdp_url:options["cdp_url"]=args.cdp_url
        try:
            if args.command=="platform-login":
                if args.collection_auth_check:options['collection_auth_check']=True
                result=login(options,args.url,args.timeout)
            elif args.command=="platform-session":result=session_status(options)
            else:
                from .platforms.registry import collector
                options.update(seed_url=args.url,source_mode="browser",asset_directory=str(args.output.resolve()),headless=args.headless,max_images=args.max_images,media_scope=args.media_scope)
                if args.command=="platform-reference-collect":
                    options.update(discovery_count=args.count,discovery_pages=args.max_pages)
                    if args.references_from:options["reference_manifest"]=str(args.references_from.resolve())
                    result=collector(options).collect_reference_set()|{"session":session_status(options)}
                else:
                    result=collector(options).collect("seed")
                    manifest=Path(result["asset"]).with_suffix(".source.json")
                    result={"product":result,"source_manifest":str(manifest),"collection":json.loads(manifest.read_text()),"session":session_status(options)}
            print(json.dumps(result,ensure_ascii=False,indent=2));return 0
        except (AgentError,ValueError,OSError) as error:
            print(json.dumps({"error":str(error),"reason":error.reason if isinstance(error,NeedsInput) else type(error).__name__},ensure_ascii=False),file=sys.stderr);return 2
    if args.command=="integration-check":
        from pydantic import ValidationError
        from .integration import IntegrationPreparation, preparation_report
        try:result=preparation_report(IntegrationPreparation.model_validate_json(args.file.read_text()))
        except ValidationError as error:
            # Pydantic's normal text includes input values, which may contain an accidental secret.
            result={"preparation_complete":False,"error":"Invalid preparation fields",
                    "fields":[{"path":".".join(map(str,item["loc"])),"type":item["type"]} for item in error.errors()]}
        except (OSError,ValueError):result={"preparation_complete":False,"error":"Cannot read preparation JSON"}
        print(json.dumps(result,ensure_ascii=False,indent=2))
        return 0 if result["preparation_complete"] else 2
    if args.command=="doctor":
        node=shutil.which("node")
        print(json.dumps({"python":sys.version.split()[0],"node":node,
            "runner_exists":(args.project/"services/pi-runner/runner.mjs").is_file(),
            "pi_installed":(args.project/"services/pi-runner/node_modules/@earendil-works/pi-agent-core").exists()},indent=2))
        return 0
    if args.command=='production-preflight':
        from .production import production_preflight,production_config
        try:result=production_preflight(production_config(args.config))
        except (AgentError,ValueError,OSError):result={'ready':False,'missing':['invalid_configuration'],'network_calls':0}
        print(json.dumps(result,ensure_ascii=False,indent=2));return 0 if result['ready'] else 2
    queue_commands={"batch","production","production-start","batch-status","queue-run","tasks","worker","identify","brand-alias","queue-priority","queue-unblock","queue-collection-recovery","queue-import-collection","queue-resume-autofix","queue-budget","serve","link-worker","nodes","snapshot","pending","events"}
    if args.command in queue_commands:
        return queue_main(args)
    if args.command=='skill-recheck':
        from .skill_review_page import recheck
        try:result=recheck(args.directory,args.measurement_map)
        except (AgentError,ValueError,OSError) as error:
            print(str(error),file=sys.stderr)
            return 2
        print(json.dumps(result,ensure_ascii=False,indent=2))
        return 0
    if args.command=='skill-review' and args.decision_file and not sys.stdin.isatty():
        print('导入决定须由审核人在交互终端确认。',file=sys.stderr)
        return 2
    agent=Agent(args.data_dir,args.project)
    try:
        if args.command=='skill-wait':
            from .visual_wait import resolve
            result=resolve(agent.store,args.job,args.hash,args.choice,via='CLI',actor='user' if sys.stdin.isatty() else 'agent')
        elif args.command=='skill-review':
            from .skill_review_page import adopt, export_page, find_review
            from .skill_release import decide
            if args.decision_file:
                decision=json.loads(args.decision_file.read_text())
                from datetime import datetime
                if (not isinstance(decision,dict) or decision.get('submitted_via')!='review_page'
                        or decision.get('personal_confirmation') is not True or not isinstance(decision.get('reviewer'),str)
                        or not decision['reviewer'].strip() or not isinstance(decision.get('exported_at'),str)
                        or datetime.fromisoformat(decision['exported_at'].replace('Z','+00:00')).tzinfo is None):
                    raise AgentError('请由审核人从新版审核页重新导出决定')
                jobs=agent.store.db.execute("SELECT job FROM records WHERE kind='skill_reviews' AND key=? AND json_extract(data,'$.hash')=?",
                                            (decision.get('review_id'),decision.get('hash'))).fetchall()
                if len(jobs)!=1:raise AgentError('找不到唯一匹配的审核快照')
                job=jobs[0][0]
                print('审核人',decision['reviewer'],'动作',decision.get('action'))
                print('意见原文',decision.get('opinion',''))
                if 'redistill_reason' in decision:print('重新蒸馏原因',decision['redistill_reason'])
                print(json.dumps(decision,ensure_ascii=False,indent=2))
                if input('由本人确认提交，请输入 yes：')!='yes':raise AgentError('未确认，决定未导入')
                result=decide(agent.store,job,decision)
                from .learning_review import resume_review
                resume_review(agent,job,find_review(agent.store,job,decision['review_id']),decision,result)
            else:
                row=adopt(agent.store,args.adopt) if args.adopt else find_review(agent.store,args.run)
                result=export_page(agent.store,row)
        elif args.command in {"demo","create","execute"}:
            job=agent.create(read_config(args.config),args.seed,args.mode,args.target,args.brief,
                             demo_target=args.command=="demo" and args.mode!="concept_design" and not args.target,
                             job_id=args.job_id,skill_archive=getattr(args,"skill",None),skill_hash=getattr(args,"hash",None))
            result=agent.run(job,crash_after_round=getattr(args,"crash_after_round",None),hard_crash=getattr(args,"hard_crash",False)) if args.command in {"demo","execute"} else agent.summary(job)
        elif args.command=='skill-directory':
            from .skill_directory import latest_directory
            result=latest_directory(agent.store,args.job)
        elif args.command=='collection-design':
            result=agent.collection_design(args.job,args.manifest,args.output,batch_size=args.batch_size,analysis_id=args.analysis_id)
        elif args.command=='collection-review':
            result=agent.review_collections(args.job,json.loads(args.review.read_text()),args.output)
        elif args.command=='learning-refine':
            result=agent.refine_learning(args.job,args.base_hash,args.feedback,args.refresh_observations,args.new_reference)
        elif args.command in {"run","resume"}:
            result=agent.run(args.job)
        elif args.command in {'delivery','acceptance-compare'}:
            from .delivery import delivery_summary,export_delivery,compare_deliveries
            result=compare_deliveries(agent.store,args.jobs) if args.command=='acceptance-compare' else export_delivery(agent.store,args.job) if args.export else delivery_summary(agent.store,args.job)
        elif args.command in {"status","review"}:
            if args.command=="status" and agent._managed(args.job):
                from .scheduler import Scheduler
                scheduler=Scheduler(args.data_dir)
                try:result=scheduler.run(args.job)
                finally:scheduler.close()
                if agent.store.db.execute('SELECT 1 FROM jobs WHERE id=?',(args.job,)).fetchone():
                    summary=agent.summary(args.job)
                    result.update({k:summary[k] for k in ['learning_reviews','accepted_learning','model_budget']})
            else:result=agent.summary(args.job)
            if args.command=="review":
                learning=result.get('learning_reviews',[])
                current=learning[-1] if learning and (result.get('reason')=='learning_review' or not result.get('review')) else result['review']
                print(json.dumps(current,ensure_ascii=False,indent=2));return 0
        elif args.command in {"approve","changes","reject"}:
            decision={"action":args.command if args.command!="approve" else "approve","hash":args.hash}
            if args.command=="approve":decision["scope"]=args.scope
            if args.command=='approve' and args.assessment:decision['assessment']=json.loads(args.assessment.read_text())
            if args.command=="changes":decision.update(feedback=args.feedback,change_scope=args.change_scope)
            result=agent.decide(args.job,args.review,decision)
        elif args.command=="input":
            result=agent.provide_input(args.job,args.target,args.brief,args.feedback,production=json.loads(args.production.read_text()) if args.production else None)
        elif args.command=='image-set-decision':result=agent.decide_image_set(args.job,args.review,json.loads(args.file.read_text()))
        elif args.command=='image-set-export':result=agent.export_image_set(args.job)
        elif args.command=='learning-decision':
            decision={'action':args.action,'hash':args.hash}
            if args.feedback is not None:decision['feedback']=args.feedback
            if args.refresh_observations:decision['refresh_observations']=True
            result=agent.decide_learning(args.job,args.review,decision)
        elif args.command=='model-maintenance':
            from .model_maintenance import sweep,expire_unknowns
            if args.all and args.job or not args.all and not args.job:raise AgentError('Specify one job or --all')
            if args.all:result=sweep(agent.store)
            else:
                with agent._lock(args.job):result=expire_unknowns(agent.store,args.job)
        elif args.command=='learning-forecast':
            from .learning_forecast import ensure_forecast,forecast_report
            from .domain import AgentConfig
            with agent._lock(args.job):
                try:ensure_forecast(agent.store,args.job,AgentConfig.model_validate(agent.store.job(args.job)['config']))
                except NeedsInput as error:
                    result=forecast_report(agent.store,args.job) or {'approved_to_start':False}
                    result=result|{'reason':error.reason,'message':str(error)}
                else:result=forecast_report(agent.store,args.job)
            if args.output:
                from .storage import write_json
                write_json(args.output,result)
        elif args.command=='production-report':
            from .model_audit import report
            from .storage import write_json
            result=report(agent.store,args.job)
            if args.output:write_json(args.output,result)
        elif args.command=='learning-eval-prepare':
            from .learning_evaluation import prepare_evaluation
            result=prepare_evaluation(agent.store,args.job,args.base_hash,candidate_sha256=args.candidate_hash,manifest=args.manifest,total_token_limit=args.total_token_limit)
            if args.output:
                from .storage import write_json
                write_json(args.output,result)
        elif args.command=='learning-evaluate':
            from .learning_evaluation import record_evaluation
            with agent._lock(args.job):result=record_evaluation(agent.store,args.job,args.hash,json.loads(args.file.read_text()))
        elif args.command=='learning-stage-budget':
            from .learning_optimization import increase_stage_budget
            with agent._lock(args.job):result=increase_stage_budget(agent.store,args.job,args.stage,json.loads(args.limits.read_text()),reason=args.reason,operator=args.operator,remaining_work=args.remaining_work)
        elif args.command=='model-reconcile':
            from .model_budget import reconcile_unknown_call,unknown_calls
            if args.list_calls:
                if args.call or args.note:raise AgentError('--list cannot be combined with a call or note')
                result={'calls':unknown_calls(agent.store,[args.job] if args.job else None)}
            else:
                if not args.job or not args.call:raise AgentError('Provide a job and --call for reconciliation')
                receipt=json.loads(args.receipt.read_text(),parse_float=str) if args.receipt else None
                with agent._lock(args.job):
                    result=reconcile_unknown_call(agent.store,args.job,args.call,args.note,receipt,
                                                  no_charge=args.no_charge,at_reserved=args.at_reserved)
        elif args.command=='model-switch':
            from .model_recovery import configure_text_replacement
            with agent._lock(args.job):result=configure_text_replacement(agent.store,args.job,args.note)
        elif args.command=='model-budget':
            result=agent.model_budget_action(args.job,scope=args.scope,limits=json.loads(args.limits.read_text()) if args.limits else None,
                                            call_id=args.call_id,receipt=json.loads(args.receipt.read_text()) if args.receipt else None,
                                            allow_unknown_call=args.allow_unknown_call,note=args.note)
        elif args.command=="budget":
            result=agent.increase_budget(args.job,args.model_requests,tool_calls=args.tool_calls,
                                         image_calls=args.image_calls,stage_requests=args.stage_requests,stage_tools=args.stage_tools)
        elif args.command=="notify-retry":
            review=agent.summary(args.job)["review"]
            if not review:raise AgentError("No review to notify")
            with single_task_lock(agent.root):deliver(agent.store,args.job,review["id"])
            result=agent.summary(args.job)
        elif args.command=="cancel":
            result=agent.cancel(args.job)
        elif args.command=="references":
            candidates=json.loads(args.candidates.read_text()) if args.candidates else None
            if candidates is not None and not isinstance(candidates,list):
                raise AgentError("Candidate file must contain a JSON array")
            result=agent.refresh_references(args.job,candidates,args.retry_unavailable)
        elif args.command=="reconcile":
            manual=json.loads(args.result.read_text()) if args.result else None
            result=agent.reconcile_image(args.job,args.stage,manual,args.note,args.retry_failed,args.retry_unknown,args.recover_submission)
        print(json.dumps(compact(result),ensure_ascii=False,indent=2))
        return 0
    except InjectedCrash as error:
        print(json.dumps({"error":str(error),"recover_with":"./agent resume JOB_ID"}),file=sys.stderr)
        return 75
    except (AgentError,ValueError,OSError) as error:
        print(json.dumps({"error":str(error)},ensure_ascii=False),file=sys.stderr)
        return 2
    finally:agent.close()


if __name__=="__main__":
    raise SystemExit(main())
