from __future__ import annotations

import hashlib
import json
import os
import random
import re
import time
import uuid
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qsl, unquote, urljoin, urlsplit

from .settings import CONFIG
from ..alibaba_identity import account_identity
from ..pacing import AccountPacing, LEGACY_PAGE_INTERVAL, read_navigation_batch
from ...domain import AgentError, BrowserPacing, NeedsInput, PLATFORM_ACCESS_PAUSES, ProductUnavailable
from ...storage import single_task_lock, write_json


AUTH_URLS=CONFIG['risk']['auth_urls']
PAUSED_STATUSES={"login":"login_required","platform_restricted":"access_restricted","captcha":"verification_required",
    "platform_detail_missing":"detail_review_required"}
HTTP_ACCESS_REASONS={401:'login',403:'platform_restricted',429:'platform_restricted'}
ACCESS_PATH=re.compile(r'(?:^|[/_.-])(punish|captcha|verify)(?=$|[/_.-])',re.I)
RESTRICTION_TIME=re.compile(r'预计\s*(\d{4})-(\d{1,2})-(\d{1,2})\s*(\d{1,2})\s*时')

LINK_HIT_TEST="""(element, expected) => {
    if (element.href !== expected) return null;
    const rect=element.getBoundingClientRect();
    if (!rect.width || !rect.height) return null;
    const x=rect.left+rect.width/2, y=rect.top+rect.height/2;
    if (x<0 || y<0 || x>=innerWidth || y>=innerHeight) return null;
    const hit=document.elementFromPoint(x,y);
    if (!hit || !element.contains(hit)) return null;
    return {x:x-rect.left-element.clientLeft,y:y-rect.top-element.clientTop,x_ratio:0.5,y_ratio:0.5};
}"""


def platform_origin(value):
    parts=urlsplit(value)
    host=parts.hostname or ""
    return parts.scheme=="https" and any(host==d or host.endswith("."+d) for d in CONFIG["risk"]["domains"])


def session_directory(options):
    account=options.get("account_id")
    if not options.get("profile_directory") and (not isinstance(account,str) or not account.strip()):raise NeedsInput("platform_configuration","A stable platform account ID is required")
    base=Path(options.get("session_directory",".browser-profiles")).resolve()
    directory=Path(options["profile_directory"]).resolve() if options.get("profile_directory") else base/hashlib.sha256(account.encode()).hexdigest()
    # Chrome's everyday profile must not be opened/copied as an automation profile.
    defaults=[Path.home()/"Library/Application Support/Google/Chrome",Path.home()/".config/google-chrome",Path.home()/".config/chromium"]
    if any(directory==p or directory.is_relative_to(p) for p in defaults):raise AgentError("Use a dedicated browser profile")
    return directory


def session_status(options):
    directory=session_directory(options);path=directory/"session-status.json"
    state=json.loads(path.read_text()) if path.exists() else {"status":"not_initialized"}
    directory_for_account=account_store(options)
    risk=directory_for_account/"risk.json"
    state.pop("restricted_until",None)
    if options.get("workbench_live"):
        state.pop("reason",None)
        state.pop("verification_url",None)
        if state['status'] in PAUSED_STATUSES.values():
            state['status']='not_initialized'
    if risk.exists():
        pause=json.loads(risk.read_text())
        if pause.get("status")=="paused":
            reason=pause.get("reason") if pause.get("reason") in PAUSED_STATUSES else "login"
            state.update(status=PAUSED_STATUSES[reason],reason=reason,verification_url=pause.get("verification_url"))
            if type(pause.get("restricted_until")) in (int,float):
                state["restricted_until"]=pause["restricted_until"]
    activity=directory_for_account/"activity.json"
    navigation=json.loads(activity.read_text()) if activity.exists() else {}
    batch=read_navigation_batch(navigation_batch_directory(options))
    return {k:state[k] for k in ("status","last_verified_at","cookie_count","next_cookie_expiry","reason","verification_url","restricted_until") if k in state} | {
        "profile_directory":str(directory),"verification_required":state.get("status")!="authenticated" or time.time()-state.get("last_verified_at",0)>21600,
        "next_navigation_at":max(navigation.get("next_navigation_at",0),batch.get("rest_until",0)) or None}


def profile_key(options):
    return "profile:"+hashlib.sha256(str(session_directory(options)).encode()).hexdigest()[:16]


def detect_identity(context, page=None):
    accounts=set()
    for cookie in context.cookies(AUTH_URLS):
        if cookie["name"] in CONFIG["risk"]["logged_in_probe"] and ChromiumSession.cookie_domain(cookie):
            identity=account_identity(unquote(cookie["value"]))
            if identity:accounts.add((identity["account_id"],identity["nick_display"]))
    if len(accounts)>1:return None
    if accounts:
        account,display=accounts.pop()
        return {"account_id":account,"nick_display":display}
    if page is not None and platform_origin(page.url):
        from playwright.sync_api import Error
        try:
            nick=page.evaluate("""() => document.querySelector('#J_SiteNavLogin a[href*="my_itaobao"]')?.textContent.trim() || ''""")
        except Error:return None
        if isinstance(nick,str) and nick and "登录" not in nick:return account_identity(nick)
    return None


def account_store(options):
    if not options.get("account_id"):return session_directory(options)/"unresolved"
    base=Path(options.get("session_directory",session_directory(options).parent))
    return base/"accounts"/hashlib.sha256(options["account_id"].encode()).hexdigest()


def navigation_batch_root():
    return Path.home()/".visual-style-agent"/"navigation-batches"


def navigation_batch_directory(options):
    key=profile_key(options).replace(":", "-") if options.get("workbench_live") else account_store(options).name
    root=Path(options.get("session_directory",session_directory(options).parent))
    return root/"navigation-batches"/key


class ChromiumSession(AccountPacing):
    """Account-locked Playwright context; auth material never leaves the private profile."""
    def __init__(self,options,*,allow_login=False):
        self.options=options.copy() if options.get("workbench_live") else options
        self.directory=session_directory(options)
        self.identity=None
        self.account_lock=ExitStack()
        self.http_status=None
        self.last_signal={}
        self.navigation_url=None
        self.preserve_tab=False
        self.allow_login=allow_login
        self.random=random.SystemRandom()
        self.account_directory=account_store(options)
        self.batch_directory=navigation_batch_directory(options)
        self.batch_boundary=False
        self.timeout=float(options.get("browser_timeout_seconds",25))
        if not 5<=self.timeout<=45:raise AgentError("Browser timeout must be between five and forty-five seconds")
        endpoint=options.get("cdp_url")
        if endpoint:
            u=urlsplit(endpoint)
            if u.scheme!="http" or u.hostname not in {"127.0.0.1","localhost","::1"} or not u.port or u.username or u.password or u.query or u.fragment or u.path not in {"","/"}:
                raise AgentError("CDP endpoint must be a local HTTP browser endpoint")
        if type(options.get("headless",False)) is not bool:raise AgentError("headless must be boolean")
        self.endpoint=endpoint;self.context=None;self.page=None;self.stack=ExitStack();self.playwright=None
        self.owned_pages=[]
        self.response_risk=False
        self.metrics=None
        self.slow_navigation_count=0
        self.pacing=BrowserPacing.model_validate(options.get('pacing',{}))
        self.pacing=self.pacing.model_copy(update={'navigation_min_seconds':max(60,self.pacing.navigation_min_seconds),
            'navigation_seconds':max(60,self.pacing.navigation_seconds)})
        self.expected_url=None
        self.verification_recoveries=0
        self.recovery_response_page=None
        self.recovery_target=None
        self.recovery_category_ids=set()

    def bind_identity(self, identity):
        account=identity["account_id"]
        if self.identity and self.identity["account_id"]==account:return
        previous=self.navigation_activity()
        marker=self.directory/'profile-identity.json'
        if not self.identity and marker.is_file():
            last=json.loads(marker.read_bytes()).get('last_account_id')
            if last and last!=account:
                prior=account_store(self.options | {'account_id':last})/'activity.json'
                if prior.is_file():previous=json.loads(prior.read_bytes())
        deadline=previous.get('next_navigation_at',0)
        self.account_lock.close()
        options=self.options | {"account_id":account}
        directory=account_store(options)
        self.account_lock.enter_context(single_task_lock(directory,reentrant=False))
        unresolved=self.directory/'unresolved'/'activity.json'
        if unresolved.is_file():
            previous=json.loads(unresolved.read_bytes())
            path=directory/'activity.json'
            state=json.loads(path.read_bytes()) if path.is_file() else {}
            for key in ('navigation_times','other_operation_times'):
                state[key]=sorted(set(state.get(key,[])) | set(previous.get(key,[])))
            for key in ('next_navigation_at','last_navigation','verification_cooldown_until','slow_until'):
                state[key]=max(state.get(key,0),previous.get(key,0))
            events={row['at']:row for r in (state,previous) for row in r.get('recent_navigations',[])}
            state['recent_navigations']=[events[k] for k in sorted(events)[-10:]]
            transfer=hashlib.sha256(unresolved.read_bytes()).hexdigest()
            if state.get('unresolved_transfer')!=transfer:
                state['navigation_count']=state.get('navigation_count',0)+previous.get('navigation_count',0)
                state['unresolved_transfer']=transfer
            write_json(path,state)
            unresolved.unlink()
        if deadline:
            path=directory/'activity.json'
            state=json.loads(path.read_bytes()) if path.is_file() else {}
            state['next_navigation_at']=max(state.get('next_navigation_at',0),deadline)
            write_json(path,state)
        self.options["account_id"]=account
        self.account_directory=directory
        self.identity=identity
        write_json(self.directory/"profile-identity.json",{"last_account_id":account,"last_seen_at":time.time()})

    def __enter__(self):
        if os.environ.get("VSA_TMALL_LIVE_ENABLED")!="1":raise NeedsInput("provider_disabled","Live Tmall collection is disabled")
        self.directory.mkdir(parents=True,exist_ok=True,mode=0o700);os.chmod(self.directory,0o700)
        try:
            self.stack.enter_context(single_task_lock(self.batch_directory,reentrant=False))
            legacy=navigation_batch_root()/self.batch_directory.name/'batch.json'
            if legacy.is_file():
                with single_task_lock(legacy.parent):
                    if legacy.is_file():
                        target=self.batch_directory/'batch.json'
                        data=legacy.read_bytes()
                        old=json.loads(data)
                        if not target.exists():
                            from ...storage import atomic_write
                            atomic_write(target,data)
                        elif (state:=read_navigation_batch(self.batch_directory))!=old and state.get('imported_legacy')!=hashlib.sha256(data).hexdigest():
                            count=state.get('count',0)+old.get('count',0)
                            due=max(state.get('rest_until',0),old.get('rest_until',0))
                            if count>=3:due=max(due,time.time()+self.pacing.batch_rest_seconds)
                            state.update(count=count%3,rest_until=due,pending=bool(state.get('pending') or old.get('pending')),
                                imported_legacy=hashlib.sha256(data).hexdigest())
                            write_json(target,state)
                        legacy.rename(legacy.with_suffix('.json.migrated'))
            if self.options.get("workbench_live"):
                self.stack.enter_context(single_task_lock(self.directory,reentrant=False))
                self.stack.enter_context(self.account_lock)
            else:
                self.stack.enter_context(single_task_lock(self.account_directory,reentrant=False))
                self.stack.enter_context(single_task_lock(self.directory))
                binding=self.directory/"account-binding.json"
                if binding.exists() and json.loads(binding.read_text()).get("account_id")!=self.options["account_id"]:
                    raise NeedsInput("platform_configuration","This private profile is bound to a different account reference")
                if not binding.exists():write_json(binding,{"account_id":self.options["account_id"],"platform":"taobao-tmall"})
                status=session_status(self.options)
                if (status.get('restricted_until') or 0)>time.time():
                    raise NeedsInput('platform_restricted','Platform restriction is still active; manual verification is required after the stated time')
                risk=self.account_directory/"risk.json"
                if not self.allow_login and risk.exists() and json.loads(risk.read_text()).get("status")=="paused":
                    raise NeedsInput(status["reason"],"This platform account is paused; manual access verification is required")
                legacy=self.directory/"activity.json"
                if legacy.exists() and not (self.account_directory/"activity.json").exists():write_json(self.account_directory/"activity.json",json.loads(legacy.read_text()))
                due=max(self.navigation_activity().get("next_navigation_at",0),self.batch_rest_due())
                if not self.allow_login and due-time.time()>30 and not self.metrics:
                    raise NeedsInput("platform_budget","Account quiet period is active; browser launch deferred until next_navigation_at",retry_at=due)
            from playwright.sync_api import sync_playwright
            self.playwright=sync_playwright().start()
            if self.metrics:
                self.metrics.data['browser_launches'] += 1
                self.metrics.save()
            if self.endpoint:
                self.browser=self.playwright.chromium.connect_over_cdp(self.endpoint,timeout=10000)
                if not self.browser.contexts:raise NeedsInput("platform_connection","CDP browser has no usable context")
                self.context=self.browser.contexts[0]
            else:
                self.context=self.playwright.chromium.launch_persistent_context(str(self.directory/"chromium"),channel="chrome",
                    headless=self.options.get("headless",False),locale="zh-CN",viewport={"width":1280,"height":900},timeout=10000)
                state_path=self.directory/"session-state.json"
                if state_path.exists() and not self.options.get("workbench_live"):
                    state=json.loads(state_path.read_text())
                    current={(c["name"],c["domain"],c["path"]) for c in self.context.cookies(AUTH_URLS) if self.cookie_domain(c) and (c.get("expires",-1)<=0 or c["expires"]>time.time())}
                    cookies=[c for c in state.get("cookies",[]) if self.cookie_domain(c) and (c.get("expires",-1)<=0 or c["expires"]>time.time()) and (c["name"],c["domain"],c["path"]) not in current]
                    if cookies:self.context.add_cookies(cookies)
                    origins=[o for o in state.get("origins",[]) if platform_origin(o.get("origin",""))]
                    if origins:self.context.add_init_script("for (const o of "+json.dumps(origins)+") { if (location.origin === o.origin) for (const e of o.localStorage || []) if (localStorage.getItem(e.name) === null) localStorage.setItem(e.name,e.value); }")
            existing=next((p for p in reversed(self.context.pages) if platform_origin(p.url)),None) if self.options.get('inspect_open_tab') else None
            self.page=existing or self.context.new_page()
            self.borrowed_page=existing
            self.page.set_default_timeout(self.timeout*1000)
            self.owned_pages.append(self.page)
            self.context.on("response",self.observe_response)
            if self.options.get("workbench_live"):
                identity=detect_identity(self.context,existing)
                if identity:self.bind_identity(identity)
            return self
        except BaseException as error:
            self.close()
            if isinstance(error,AgentError) and "Another task is running" in str(error):raise NeedsInput("resource_busy","This platform account/profile is already in use") from error
            if isinstance(error,(AgentError,KeyboardInterrupt,SystemExit)):raise
            raise NeedsInput("platform_connection","Unable to open the configured Chromium session") from error

    @staticmethod
    def cookie_domain(cookie):
        host=cookie.get("domain","").lstrip(".")
        return any(host==d or host.endswith("."+d) for d in CONFIG["risk"]["domains"])

    def check_account_pause(self):
        status=session_status(self.options)
        if status.get('status') in PAUSED_STATUSES.values():
            raise NeedsInput(status['reason'],'Platform access is paused; manual access verification is required')

    def log_operation(self,group,kind,**fields):
        callback=self.options.get('collection_event')
        if callback:callback(group,kind,**fields)

    def note_navigation(self,state,kind,now):
        previous=state.get('last_navigation')
        row={'at':now,'kind':kind,'url':self.navigation_url or self.expected_url,'dispatched':True,
            'gap_seconds':round(now-previous,3) if previous is not None else None}
        state['recent_navigations']=(state.get('recent_navigations',[])+[row])[-10:]
        self.log_operation('navigation',**row)

    def before_navigation(self, kind='navigate', *, access_check=False):
        self.wait_navigation(access_check=access_check)
        self.commit_navigation(kind)

    def wait_navigation(self, *, access_check=False):
        self.check_owner()
        if self.metrics:
            return self.wait_collection_navigation(access_check=access_check)
        status=session_status(self.options)
        if not access_check and status.get("status") in PAUSED_STATUSES.values() and not (self.options.get("workbench_live") and status.get("reason") in {"login","captcha"}):raise NeedsInput(status["reason"],"Platform access is paused; manual access verification is required")
        state=self.navigation_activity()
        previous=state.get('last_navigation')
        batch_due=self.batch_rest_due()
        due=max(state.get("next_navigation_at",0),previous+60 if previous is not None else 0,batch_due)
        now=time.time();delay=max(0,due-now)
        if delay>30 and not self.options.get('workbench_live') and not self.allow_login:raise NeedsInput("platform_budget","Account quiet period is active; resume after next_navigation_at",retry_at=due)
        if batch_due>now or self.options.get('workbench_live'):
            self.wait_until(due)
            if batch_due>now:self.log_operation('internal','batch_rest_end',at=time.time())
        elif delay:time.sleep(delay)
        self.charge('navigate',commit=False)

    def commit_navigation(self, kind):
        if self.metrics:return self.commit_collection_navigation(kind)
        activity=self.account_directory/"activity.json"
        self.charge("navigate")
        state=json.loads(activity.read_text());now=state['navigation_times'][-1]
        self.note_navigation(state,kind,now)
        self.reserve_navigation_batch(now)
        interval=max(LEGACY_PAGE_INTERVAL,self.pacing.slow_navigation_seconds) if state.get('slow_until',0)>now else LEGACY_PAGE_INTERVAL
        state.update(last_navigation=now,next_navigation_at=now+interval,navigation_count=state.get('navigation_count',0)+1)
        write_json(activity,state)
        self.deadline=time.monotonic()+self.timeout

    def navigate_for_access(self, url, *, reload=False):
        if not platform_origin(url) or (reload and not platform_origin(self.page.url)):
            raise NeedsInput("platform_restricted","The affected page is outside the permitted platform")
        self.navigation_url=url
        self.before_navigation("reload" if reload else "navigate",access_check=True)
        self.expected_url=url
        self.response_risk=False
        started=time.monotonic()
        try:
            action=self.page.reload if reload else lambda **settings:self.page.goto(url,**settings)
            response=action(wait_until="domcontentloaded",timeout=self.timeout*1000)
        finally:self.finish_navigation_batch()
        self.record_navigation_duration(time.monotonic()-started)
        if not platform_origin(self.page.url):
            raise NeedsInput('platform_restricted','Access check left the permitted platform')
        if response and self.response_risk!='platform_restricted':self.http_status=response.status
        reason=HTTP_ACCESS_REASONS.get(response.status) if response else None
        if response and response.status in {404,410}:raise ProductUnavailable('Tmall product is unavailable')
        if reason and self.response_risk!="platform_restricted":self.response_risk=reason
        if self.response_risk=='platform_restricted':self.checked_risk_signal()

    def navigate(self,url):
        if not platform_origin(url):raise AgentError("Only Taobao/Tmall pages are allowed in this collector")
        from playwright.sync_api import TimeoutError
        self.navigation_url=url
        self.before_navigation()
        self.verified_collection_page=None
        self.expected_url=url
        started=time.monotonic()
        observed_recovery=self.verification_recoveries
        try:
            try:response=self.page.goto(url,wait_until="domcontentloaded",timeout=self.timeout*1000)
            except TimeoutError:
                self.check_risk()
                if self.verification_recoveries==observed_recovery:raise
                return
        finally:self.finish_navigation_batch()
        self.record_navigation_duration(time.monotonic()-started)
        if response and self.response_risk!='platform_restricted':self.http_status=response.status
        reason=HTTP_ACCESS_REASONS.get(response.status) if response else None
        if reason and self.response_risk!='platform_restricted':
            self.response_risk=reason
        if reason:self.checked_risk_signal()
        if response and response.status in {404,410}:
            from ...domain import ProductUnavailable
            raise ProductUnavailable("Tmall product is unavailable")

    def check_risk(self):
        self.check_owner()
        signal=self.checked_risk_signal()
        if self.response_risk=='captcha' or signal.get('verification_url_signal') or self.has_challenge(signal):
            if self.options.get('workbench_live') and self.has_challenge(signal):self.pause_account('captcha','天猫弹出验证，请在专用浏览器里完成后点【继续】')
            if self.options.get('collection_auth_check') and self.has_challenge(signal) and not (self.options.get('workbench_live') and self.metrics):
                self.pause_account('captcha','Platform displays a verification challenge requiring user action')
            if (not self.has_challenge(signal) or not self.metrics or not self.expected_url or self.options.get('headless')
                or not platform_origin(signal.get('url') or self.page.url)):
                self.pause_account("platform_restricted","No visible manual verification page can be confirmed")
            self.wait_for_manual_verification()

    def checked_risk_signal(self):
        from playwright.sync_api import Error
        try:signal=self.risk_signal()
        except (Error,AttributeError):
            self.enforce_access({})
            raise
        return self.enforce_access(signal) or signal

    def risk_signal(self):
        signal=self.page.evaluate(r"""() => {
            const res=window.__ICE_APP_CONTEXT__?.loaderData?.home?.data?.res;
            const requested=new URL(location.href).searchParams.get('id');
            const sameItem=!!requested&&String(res?.item?.itemId)===requested;
            const enabled=value=>value===true||value==='true';
            const body=(document.body?.innerText||'').slice(0,5000);
            const restriction=body.match(/访问过于频繁|Access Denied|Too Many Requests|系统检测到当前访问存在异常|访问行为存在异常|不当获取使用平台商业信息|系统将限制账号|再次违规将升级处置/i)?.[0];
            const until=restriction && body.match(/预计\s*\d{4}-\d{1,2}-\d{1,2}\s*\d{1,2}\s*时/)?.[0];
            const visible=element=>element.checkVisibility({visibilityProperty:true,opacityProperty:true}) &&
                element.getBoundingClientRect().width>0 && element.getBoundingClientRect().height>0;
            const visibleChallenge=Array.from(document.querySelectorAll('#nc_1_wrapper,[id^="baxia-dialog"]')).some(visible);
            const detailChallenge=Array.from(document.querySelectorAll('iframe[src]')).some(frame=>{
                if(!visible(frame))return false;
                const url=new URL(frame.src,location.href);
                return url.protocol==='https:' && /(^|\.)(taobao|tmall)\.com$/.test(url.hostname) &&
                    url.pathname.includes('/mtop.taobao.detail.getdesc/') &&
                    url.pathname.endsWith('/_____tmd_____/punish') &&
                    url.searchParams.get('action')==='captchaclick';
            });
            return {title:document.title,url:location.href,login:/^login\.(taobao|tmall)\.com$/.test(location.hostname),
                pcIdentityRisk:sameItem?res.feature?.pcIdentityRisk:null,pcResistDetail:sameItem?res.feature?.pcResistDetail:null,
                detail_restricted:sameItem&&(enabled(res.feature?.pcIdentityRisk)||enabled(res.feature?.pcResistDetail)),
                blocked:!!restriction,restriction_excerpt:restriction,restriction_time:until,
                challenge:visibleChallenge||detailChallenge||/滑动验证|请向右滑动|行为验证|请完成下方验证/.test(body)};
        }""")
        url=signal.get('url','')
        if platform_origin(url):
            parts=urlsplit(url)
            if parts.hostname=='passport.taobao.com' and parts.path=='/iv/normal_validate.htm':
                signal['challenge']=True
            path_signals={match.casefold() for match in ACCESS_PATH.findall(parts.path)}
            signal['blocked']=bool(signal.get('blocked') or 'punish' in path_signals)
            signal['verification_url_signal']=bool(path_signals & {'captcha','verify'} or
                any(key.casefold() in {'_____tmd_____','x5sec'} for key,_ in parse_qsl(parts.query,keep_blank_values=True)))
        self.last_signal=signal
        return signal

    def enforce_access(self,signal,*,awaiting_login=False):
        if self.response_risk=='platform_restricted' or signal.get('detail_restricted') or signal.get('blocked') or re.search(
                r'访问受限|访问过于频繁|forbidden|too many requests|access denied',signal.get('title',''),re.I):
            evidence={}
            if excerpt:=signal.get('restriction_excerpt'):
                evidence['restriction_excerpt']=excerpt
                if match:=RESTRICTION_TIME.fullmatch(signal.get('restriction_time') or ''):
                    try:
                        due=datetime(*map(int,match.groups()),tzinfo=timezone(timedelta(hours=8)))
                        evidence['restricted_until']=due.timestamp()
                        evidence['restriction_excerpt']=f"{excerpt} {match[0]}"
                    except ValueError:pass
            evidence['trigger']='identity_risk' if signal.get('detail_restricted') else 'restriction_text' if (excerpt or signal.get('blocked') or self.response_risk!='platform_restricted') else 'http_status'
            self.last_signal=signal
            self.pause_account('platform_restricted','Platform reports an access restriction; automatic access stopped',**evidence)
        if not awaiting_login and (self.response_risk=='login' or signal.get('login')):
            self.require_login('Platform login requires user action; automatic access stopped')

    @staticmethod
    def has_challenge(signal):
        return signal.get('challenge') or signal.get('risk') or re.search(r'验证码|安全验证|captcha',signal.get('title',''),re.I)

    def manual_access_confirmed(self):
        from playwright.sync_api import Error
        from .adapter import product_link
        from .browser import SNAPSHOT_JS,parse_snapshot
        from .discovery import LISTING_JS,public_shop_url,candidate_link
        try:
            expected=product_link(self.expected_url)
            if expected:
                if product_link(self.page.url)!=expected:return False
                snapshot=self.page.evaluate(SNAPSHOT_JS)
                if not snapshot.get('authenticated') or snapshot.get('login_frame') or not (snapshot.get('properties') or snapshot.get('parameters')):
                    return False
                parse_snapshot(self.expected_url,snapshot,allow_unknown_category=self.options.get('discovery_scope')=='same_store')
                return True
            if public_shop_url(self.page.url)!=public_shop_url(self.expected_url):return False
            listing=self.page.evaluate(LISTING_JS)
            return bool(listing.get('authenticated') and any(candidate_link(item['url']) for item in listing['links']))
        except (Error,AgentError,ValueError,KeyError,TypeError):
            return False

    def wait_for_manual_verification(self):
        from playwright.sync_api import Error
        from ...notify_desktop import desktop_notice
        from .adapter import product_link

        events=self.metrics.data.setdefault('verifications',[])
        if events:
            self.pause_account('platform_restricted','Repeated manual verification in the same collection; automatic access stopped')
        now=time.time()
        progress=getattr(self,'workbench_progress',None)
        if progress:progress('awaiting_login',deadline=now+self.pacing.verification_timeout_seconds,reason='captcha')
        event={'detected_at':now,'status':'waiting','read_only_checks':0}
        events.append(event)
        self.metrics.data['risk_events'].append({'at':now,'kind':'captcha'})
        self.metrics.save()
        risk=self.account_directory/'risk.json'
        link=product_link(self.expected_url)
        state={'status':'paused','reason':'captcha','detected_at':now}
        if link:state['verification_url']=link['canonical_url']
        write_json(risk,state)
        self.response_risk=False
        job=self.options.get('collection_job')
        notice_id=job or self.metrics.data['collection_id']
        if desktop_notice(notice_id,'captcha',execution='custom',occurrence=self.metrics.data['collection_id'],run=bool(job),store=self.options.get('collection_notice_store')):
            event['notified_at']=time.time()
        try:self.page.bring_to_front()
        except Error:
            self.pause_account('platform_restricted','Could not show the manual verification page')
        event['fronted_at']=time.time()
        self.metrics.save()
        seen_clear=False
        deadline=now+self.pacing.verification_timeout_seconds
        while time.time()<deadline:
            self.check_owner()
            if self.page.is_closed():
                self.pause_account('platform_restricted','Manual verification window was closed')
            try:signal=self.checked_risk_signal()
            except Error:
                seen_clear=False
                self.wait_until(min(time.time()+3,deadline))
                continue
            event['read_only_checks']+=1
            active=self.has_challenge(signal) or signal.get('verification_url_signal') or self.response_risk=='captcha'
            if active:self.response_risk=False
            ready=not active and self.manual_access_confirmed()
            if ready and seen_clear:
                event['confirmed_at']=time.time()
                break
            seen_clear=ready
            self.metrics.save()
            self.wait_until(min(time.time()+3,deadline))
        else:
            event['status']='timeout';self.metrics.save()
            self.pause_account('platform_restricted','Manual verification was not confirmed within the wait limit')
        due=event['confirmed_at']+self.pacing.verification_cooldown_seconds
        event.update(status='cooldown',resume_after=due)
        activity=self.navigation_activity()
        activity.update(verification_cooldown_until=due,next_navigation_at=max(due,activity.get('next_navigation_at',0)))
        write_json(self.account_directory/'activity.json',activity)
        self.metrics.save()
        while True:
            self.wait_until(min(time.time()+3,due))
            if self.page.is_closed():self.pause_account('platform_restricted','Verification page closed during cooldown')
            signal=self.checked_risk_signal()
            event['read_only_checks']+=1
            if self.has_challenge(signal) or signal.get('verification_url_signal') or self.response_risk=='captcha' or not self.manual_access_confirmed():
                self.pause_account('platform_restricted','Verification returned or destination evidence was lost during cooldown')
            self.enforce_access({})
            if self.response_risk=='captcha':
                self.pause_account('platform_restricted','Verification returned during cooldown')
            if time.time()>=due:break
        self.check_owner()
        self.save(True)
        write_json(risk,{'status':'active','access_verified':True,'verified_at':time.time()})
        self.verification_recoveries+=1
        self.deadline=time.monotonic()+self.timeout
        if progress:progress('collecting')
        event.update(status='recovered',resumed_at=time.time())
        self.metrics.save()
        desktop_notice(notice_id,None,execution='custom',run=bool(job),store=self.options.get('collection_notice_store'))

    def observe_response(self,response):
        from playwright.sync_api import Error
        try:
            if not platform_origin(response.url):return
            page=response.request.frame.page
            if page not in self.owned_pages:
                if page.opener() not in self.owned_pages:return
                self.owned_pages.append(page)
            resource=response.request.resource_type
            path=urlsplit(response.url).path.casefold()
            business=resource in {"xhr","fetch"} and any(v in path for v in ("detail","shop","search","catalog"))
            if self.recovery_target and page is self.recovery_response_page and resource=='document' and response.request.frame is page.main_frame:
                self.recovery_category_ids.clear()
            if resource=="document" or business:
                reason=HTTP_ACCESS_REASONS.get(response.status)
                if reason and self.response_risk!='platform_restricted':
                    self.response_risk=reason
                    self.http_status=response.status
            if business and response.status==200:
                body=response.body()
                if len(body)<=4_000_000:
                    if any(code in body for code in (s.encode() for s in CONFIG["risk"]["captcha_codes"])) and self.response_risk not in {'platform_restricted','login'}:
                        self.response_risk="captcha" if self.metrics or self.options.get('collection_auth_check') else "platform_restricted"
                    elif not self.response_risk and any(code in body for code in (s.encode() for s in CONFIG["risk"]["login_codes"])):self.response_risk="login"
                    if not self.response_risk and page is self.recovery_response_page and self.recovery_target:
                        self.observe_recovery_category(response,page,path,body)
        except (Error,AttributeError,ValueError):return

    def observe_recovery_category(self,response,page,path,body):
        from .adapter import product_link
        from .browser import DETAIL_RESPONSE_NAMES,numeric_category_id,response_product
        if (response.request.frame is not page.main_frame or product_link(page.url)!=self.recovery_target
            or not any(name in path for name in DETAIL_RESPONSE_NAMES)):
            return
        try:product=response_product(body,self.recovery_target['product_id'])
        except NeedsInput:
            self.response_risk='platform_restricted'
            return
        except (TypeError,AttributeError):return
        category=numeric_category_id(product.get('category_id')) if product else None
        if category and len(self.recovery_category_ids)<2:self.recovery_category_ids.add(category)

    def follow_link(self,locator,url):
        if not platform_origin(url):raise AgentError("Only an observed platform link may be followed")
        self.check_account_pause()
        from playwright.sync_api import Error
        self.navigation_url=url
        self.wait_navigation(access_check=True)
        started=time.monotonic()
        point=None;outcome='interrupted';activated=False
        def record_activation():
            nonlocal activated
            activated=True
            self.commit_navigation('click')
            if self.metrics:self.metrics.click(started,'clicked',point,dispatched=True)
        try:
            locator.scroll_into_view_if_needed(timeout=5000)
            if urljoin(self.page.url,locator.get_attribute('href') or '')!=url:
                outcome='target_changed'
                self.diagnose_block(locator)
            point=locator.evaluate(LINK_HIT_TEST,url,timeout=5000)
            if point is None:
                outcome='blocked'
                self.diagnose_block(locator)
            self.check_risk()
            self.expected_url=url
            self.click_link(locator,record_activation,no_wait_after=True,position={'x':point['x'],'y':point['y']})
        except Error:
            if activated:raise
            outcome='blocked'
            self.diagnose_block(locator)
        finally:
            if activated:self.finish_navigation_batch()
            else:
                self.log_operation('internal','not_dispatched',at=time.time(),url=url,dispatched=False)
                if self.metrics:self.metrics.click(started,outcome)
        self.record_navigation_duration(time.monotonic()-started)

    def diagnose_block(self,locator):
        from playwright.sync_api import Error
        self.blocked_screenshot=self.screenshot()
        signal=self.risk_signal()
        try:
            box=locator.bounding_box(timeout=500)
        except Error:box=None
        obstacle=self.page.evaluate("""box=>{
            const hit=box && document.elementFromPoint(box.x+box.width/2,box.y+box.height/2);
            const el=hit?.closest('[role=dialog],dialog,[aria-modal=true],[id^=baxia-dialog],iframe') || hit ||
                document.querySelector('[role=dialog],dialog[open],[aria-modal=true]');
            if (!el || el===document.body || el===document.documentElement) return null;
            return {id:el.id,class:String(el.className),text:(el.innerText||'').slice(0,200),login:
                /login[.](taobao|tmall)[.]com/.test(el.src||'') || /登录/.test((el.innerText||'').slice(0,200))};
        }""",box)
        write_json(self.diagnostic_directory()/'obstruction.json',{'screenshot':self.blocked_screenshot,
            'risk_signal':signal,'element':obstacle,'url':self.page.url})
        self.enforce_access(signal)
        if self.has_challenge(signal) or (obstacle or {}).get('id','').startswith('baxia-dialog'):
            self.pause_account('captcha','天猫弹出验证，请在专用浏览器里完成后点【继续】')
        if (obstacle or {}).get('login'):self.require_login('请在专用浏览器里登录后点【继续】')
        self.preserve_tab=True
        raise NeedsInput('page_obstructed' if obstacle else 'page_abnormal',
            '请在专用浏览器里关闭弹窗后点【继续】' if obstacle else '页面显示异常，请查看截图后点【继续】或【取消任务】')

    def activate_control(self, locator, *, action='click', hold_ms=0, ready=None, **settings):
        self.check_owner()
        settings.setdefault('timeout', self.timeout * 1000)
        if action=='hover' and not hold_ms:
            locator.hover(**settings)
        elif action=='hold' and type(hold_ms) is int and 0<hold_ms<settings['timeout']:
            locator.click(delay=hold_ms,**settings)
        elif action=='click' and not hold_ms:
            locator.click(**settings)
        else:
            raise AgentError('Expected a standard click, hover or bounded hold')
        if ready is not None:
            self.check_risk()
            try:ready.wait_for(state='visible',timeout=settings['timeout'])
            finally:self.check_risk()

    def click_link(self, locator, record_activation, **settings):
        from playwright.sync_api import TimeoutError
        if locator.get_attribute("target")=="_blank":
            with self.page.expect_popup(timeout=self.timeout*1000) as popup:
                self.activate_control(locator,**settings)
                record_activation()
            previous=self.page;self.page=popup.value
            if self.page not in self.owned_pages:self.owned_pages.append(self.page)
            if previous is not getattr(self,'borrowed_page',None):previous.close()
        else:
            self.activate_control(locator,**settings)
            record_activation()
        observed_recovery=self.verification_recoveries
        try:self.page.wait_for_load_state("domcontentloaded",timeout=self.timeout*1000)
        except TimeoutError:
            self.check_risk()
            if self.verification_recoveries==observed_recovery:raise
            return
        self.check_risk()

    def require_login(self,message):
        self.pause_account("login",message)

    def diagnostic_directory(self):
        return Path(self.options.get('diagnostic_directory') or self.options.get('asset_directory') or self.account_directory)

    def screenshot(self):
        from playwright.sync_api import Error
        path=self.diagnostic_directory()/('pause-'+uuid.uuid4().hex+'.png')
        try:
            path.parent.mkdir(parents=True,exist_ok=True)
            self.page.screenshot(path=str(path),timeout=3000)
        except (Error,OSError,AttributeError):return None
        return str(path)

    def pause_account(self,reason,message,*,restriction_excerpt=None,restricted_until=None,trigger=None):
        self.preserve_tab=True
        prior=session_status(self.options)
        # A subsequent login error must not downgrade an unresolved detail restriction.
        if reason=='login':
            if prior.get('reason') in PLATFORM_ACCESS_PAUSES:reason=prior['reason']
            elif prior.get('reason')=='captcha':reason='platform_restricted'
        risk_path=self.account_directory/"risk.json"
        risk=json.loads(risk_path.read_text()) if risk_path.exists() else {}
        bind_login=reason=='login' and self.options.get('collection_auth_check')
        if (bind_login or reason in PLATFORM_ACCESS_PAUSES | {'captcha'}) and self.page:
            from .adapter import product_link
            try:link=product_link(self.expected_url or self.page.url)
            except (AgentError,ValueError):link=None
            if link and (risk.get("status")!="paused" or not risk.get("verification_url")):risk["verification_url"]=link["canonical_url"]
        signal=self.last_signal
        risk.update(trigger=trigger or {'login':'login','captcha':'challenge'}.get(reason) or
                    ('http_status' if self.http_status in HTTP_ACCESS_REASONS else 'challenge' if self.response_risk=='captcha' else None),
            url=signal.get('url') or getattr(self.page,'url',None),title=signal.get('title'),http_status=self.http_status,
            pcIdentityRisk=signal.get('pcIdentityRisk'),pcResistDetail=signal.get('pcResistDetail'),
            screenshot=getattr(self,'blocked_screenshot',None) or self.screenshot(),
            recent_navigations=self.navigation_activity().get('recent_navigations',[]))
        if risk.get('status')!='paused':risk.pop('restricted_until',None)
        risk['restriction_excerpt']=restriction_excerpt
        if restricted_until is not None:
            risk['restricted_until']=max(risk.get('restricted_until') or 0,restricted_until)
        risk.update(status='paused',reason=reason,detected_at=time.time())
        write_json(risk_path,risk)
        write_json(self.diagnostic_directory()/'risk.json',risk)
        if self.metrics:
            events=self.metrics.data.get('verifications',[])
            if events and events[-1]['status'] in {'waiting','cooldown'}:
                events[-1]['status']='stopped'
            self.metrics.data['risk_events'].append({'at':time.time(),'kind':reason})
            self.metrics.save()
        if reason!='platform_detail_missing':
            write_json(self.directory/"session-status.json",{k:v for k,v in prior.items() if k!="profile_directory"} | {"status":PAUSED_STATUSES[reason],"reason":reason})
        raise NeedsInput(reason,message)

    def verify_product_access(self,url,*,deadline=None):
        """Manual recovery requires current detail evidence, never only an account header."""
        from .adapter import product_link
        from .browser import SNAPSHOT_JS,ProductEvidenceMissing,parse_snapshot,product_detail
        target=product_link(url);prior=session_status(self.options)
        reason='platform_detail_missing' if prior.get('reason')=='platform_detail_missing' else 'platform_restricted'
        if not target or (prior.get("reason") in PLATFORM_ACCESS_PAUSES | {'captcha'} and prior.get("verification_url") and target["canonical_url"]!=prior["verification_url"]):
            self.pause_account(reason,"Recovery must verify the original affected product URL")
        scrolled=False
        while True:
            self.check_risk()
            snapshot=self.page.evaluate(SNAPSHOT_JS)
            if product_link(snapshot['url'])!=target:self.pause_account(reason,'Recovery page left the original product')
            if not snapshot.get("authenticated") or snapshot.get('login_frame'):
                self.require_login("The dedicated page is not authenticated")
            observed=self.recovery_category_ids if self.page is self.recovery_response_page and self.recovery_target==target else ()
            try:info=parse_snapshot(url,snapshot,verify_category_id=True,observed_category_ids=observed,
                                    allow_explicit_title_category=self.options.get('workbench_live',False))
            except ProductEvidenceMissing as error:
                missing=', '.join(error.fields)
            except (NeedsInput,ProductUnavailable):
                missing='matching structured product evidence'
            else:
                missing=', '.join(field for field,ready in (
                    ('product parameters',snapshot.get("properties") or snapshot.get("parameters")),
                    ('product detail images',any(product_detail(row) for row in info['images']))) if not ready)
                if self.options.get('reuse_verified_collection_page'):
                    if not any(row['role']=='main' for row in info['images']):
                        missing=', '.join(filter(None,(missing,'primary product image')))
                if not missing:break
            remaining=deadline-time.monotonic() if deadline is not None else 0
            if remaining>0 and self.options.get('reuse_verified_collection_page') and not scrolled:
                from playwright.sync_api import TimeoutError
                scrolled=True
                headings=self.page.get_by_text('图文详情',exact=True)
                if headings.count():
                    self.charge('scroll_detail')
                    try:headings.last.scroll_into_view_if_needed(timeout=min(remaining,5)*1000)
                    except TimeoutError:pass
            if remaining<=0:
                write_json(self.account_directory/'verification-attempt.json',{'at':time.time(),'status':'evidence_incomplete',
                    'verification_url':target['canonical_url'],'missing':missing,
                    'category_inputs':{'page_id_present':bool(snapshot.get('current_category_id')),
                        'response_ids_found':len(observed),'structured_data_present':bool(snapshot.get('jsonld'))}})
                raise NeedsInput('platform_verification_evidence',f'Recovery evidence not ready: {missing}. Account state unchanged')
            time.sleep(min(0.5,remaining))
        self.check_risk()
        self.save(True)
        write_json(self.account_directory/"risk.json",{"status":"active","verified_at":time.time(),
            "access_verified":True,"verification_url":info["source_url"]})
        write_json(self.account_directory/'verification-attempt.json',{'at':time.time(),'status':'verified',
            'verification_url':info['source_url'],'category_source':info.get('category_source')})
        return info

    def save(self,authenticated):
        # cookies(urls) excludes other accounts/sites when attached through CDP.
        cookies=[c for c in self.context.cookies(AUTH_URLS) if self.cookie_domain(c)]
        path=self.directory/"session-state.json"
        previous=json.loads(path.read_text()) if path.exists() else {}
        origins={o["origin"]:o for o in previous.get("origins",[]) if platform_origin(o.get("origin",""))}
        if self.page and platform_origin(self.page.url):
            value=self.page.evaluate("() => ({origin:location.origin,localStorage:Object.entries(localStorage).map(([name,value])=>({name,value}))})")
            origins[value["origin"]]=value
        write_json(path,{"cookies":cookies,"origins":list(origins.values())})
        expirations=[c["expires"] for c in cookies if c.get("expires",-1)>time.time()]
        metadata=self.directory/"session-status.json"
        prior=json.loads(metadata.read_text()) if metadata.exists() else {}
        write_json(metadata,{"status":"authenticated" if authenticated else "anonymous",
            "previous_verified_at":prior.get("last_verified_at"),
            "last_verified_at":time.time(),"cookie_count":len(cookies),"next_cookie_expiry":min(expirations) if expirations else None})

    def close(self):
        try:
            for page in self.owned_pages:
                if page is not getattr(self,'borrowed_page',None) and not (self.endpoint and self.preserve_tab) and not page.is_closed():page.close()
        finally:
            try:
                if self.context and not self.endpoint:self.context.close()
            finally:
                try:
                    if self.playwright:self.playwright.stop()
                finally:self.stack.close()

    def __exit__(self,*args):self.close()


def login(options,url,timeout=300,*,on_verified=None):
    from playwright.sync_api import Error
    from .adapter import product_link
    if not platform_origin(url):raise AgentError("Login requires a Taobao/Tmall page")
    if not 10<=timeout<=900:raise AgentError("Login timeout must be between ten and nine hundred seconds")
    prior=session_status(options);target=product_link(url)
    if prior.get("reason") in PLATFORM_ACCESS_PAUSES | {'captcha'} and (not target or (prior.get("verification_url") and target["canonical_url"]!=prior["verification_url"])):
        reason='platform_detail_missing' if prior['reason']=='platform_detail_missing' else 'platform_restricted'
        raise NeedsInput(reason,"Recovery must verify the original affected product URL")
    with ChromiumSession(options | {"headless":False,'reuse_verified_collection_page':on_verified is not None},allow_login=True) as session:
        session.recovery_target=target
        session.recovery_response_page=session.page
        session.navigation_url=session.expected_url=url
        session.before_navigation(access_check=True)
        try:response=session.page.goto(url,wait_until="domcontentloaded",timeout=30000)
        finally:session.finish_navigation_batch()
        if response:session.http_status=response.status
        if response and HTTP_ACCESS_REASONS.get(response.status)=='platform_restricted':
            session.response_risk='platform_restricted'
            session.checked_risk_signal()
        print(json.dumps({"status":"waiting_for_user_login","profile_directory":str(session.directory)},ensure_ascii=False),flush=True)
        until=time.monotonic()+timeout
        while time.monotonic()<until:
            if on_verified:
                session.enforce_access({},awaiting_login=True)
                try:session.enforce_access(session.risk_signal(),awaiting_login=True)
                except Error:pass
            for page in session.context.pages:
                if not platform_origin(page.url):continue
                try:
                    authenticated=page.evaluate("() => { const a=document.querySelector('#J_SiteNavLogin a[href*=\"my_itaobao\"]'); return !!a && !!a.textContent.trim() && !/登录/.test(a.textContent); }")
                except Error:continue
                if authenticated:
                    if target:
                        try:current=product_link(page.url)
                        except (AgentError,ValueError):continue
                        if not current or current["product_id"]!=target["product_id"]:continue
                    previous=session.page;session.page=page
                    if target:
                        if options.get('collection_auth_check'):
                            signal=session.risk_signal()
                            if session.has_challenge(signal):
                                session.page=previous
                                continue
                            # Once the original product page shows the signed-in account, validate its
                            # current evidence. Explicit platform restrictions remain sticky.
                            if session.response_risk in {'captcha','login'}:session.response_risk=False
                        info=session.verify_product_access(target["canonical_url"],deadline=min(until,time.monotonic()+15))
                        if on_verified:
                            ids=tuple(session.recovery_category_ids) if page is session.recovery_response_page else ()
                            session.verified_collection_page=(page,info,ids)
                            return on_verified(session,info)
                    else:
                        session.check_risk();session.save(True)
                        write_json(session.account_directory/"risk.json",{"status":"active","verified_at":time.time()})
                    session.page=previous
                    return session_status(options)
            time.sleep(1)
        session.require_login("Login was not completed before the deadline")
