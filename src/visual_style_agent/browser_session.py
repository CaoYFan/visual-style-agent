from __future__ import annotations

import hashlib
import json
import os
import random
import re
import time
from contextlib import ExitStack
from pathlib import Path
from urllib.parse import urljoin, urlsplit

from .domain import AgentError, BrowserPacing, NeedsInput, ProductUnavailable
from .storage import single_task_lock, write_json


AUTH_URLS=["https://detail.tmall.com","https://www.tmall.com","https://www.taobao.com","https://login.taobao.com","https://login.tmall.com","https://passport.taobao.com","https://h5api.m.taobao.com"]
PAUSED_STATUSES={"login":"login_required","platform_restricted":"access_restricted","captcha":"verification_required"}
LEGACY_PAGE_INTERVAL=120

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
    return parts.scheme=="https" and any(host==d or host.endswith("."+d) for d in ("taobao.com","tmall.com"))


def session_directory(options):
    account=options.get("account_id")
    if not isinstance(account,str) or not account.strip():raise NeedsInput("platform_configuration","A stable platform account ID is required")
    base=Path(options.get("session_directory",".browser-profiles")).resolve()
    directory=Path(options["profile_directory"]).resolve() if options.get("profile_directory") else base/hashlib.sha256(account.encode()).hexdigest()
    # Chrome's everyday profile must not be opened/copied as an automation profile.
    defaults=[Path.home()/"Library/Application Support/Google/Chrome",Path.home()/".config/google-chrome",Path.home()/".config/chromium"]
    if any(directory==p or directory.is_relative_to(p) for p in defaults):raise AgentError("Use a dedicated browser profile")
    return directory


def session_status(options):
    directory=session_directory(options);path=directory/"session-status.json"
    state=json.loads(path.read_text()) if path.exists() else {"status":"not_initialized"}
    risk=account_store(options)/"risk.json"
    if risk.exists():
        pause=json.loads(risk.read_text())
        if pause.get("status")=="paused":
            reason=pause.get("reason") if pause.get("reason") in PAUSED_STATUSES else "login"
            state.update(status=PAUSED_STATUSES[reason],reason=reason,verification_url=pause.get("verification_url"))
    activity=account_store(options)/"activity.json"
    navigation=json.loads(activity.read_text()) if activity.exists() else {}
    return {k:state[k] for k in ("status","last_verified_at","cookie_count","next_cookie_expiry","reason","verification_url") if k in state} | {
        "profile_directory":str(directory),"verification_required":state.get("status")!="authenticated" or time.time()-state.get("last_verified_at",0)>21600,
        "next_navigation_at":navigation.get("next_navigation_at")}


def account_store(options):
    base=Path(options.get("session_directory",session_directory(options).parent))
    return base/"accounts"/hashlib.sha256(options["account_id"].encode()).hexdigest()


class ChromiumSession:
    """Account-locked Playwright context; auth material never leaves the private profile."""
    def __init__(self,options,*,allow_login=False):
        self.options=options;self.directory=session_directory(options)
        self.allow_login=allow_login
        self.random=random.SystemRandom()
        self.account_directory=account_store(options)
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
        self.expected_url=None
        self.verification_recoveries=0

    def navigation_activity(self):
        path=self.account_directory/'activity.json'
        state=json.loads(path.read_bytes()) if path.exists() else {}
        kind=state.pop('navigation_pause_kind',None)
        old_marker=state.pop('next_batch_rest_navigation',None)
        if kind=='batch_rest' and 'last_navigation' in state:
            now=time.time()
            interval=self.pacing.navigation_seconds if self.metrics else LEGACY_PAGE_INTERVAL
            if state.get('slow_until',0)>now:interval=max(interval,self.pacing.slow_navigation_seconds)
            state['next_navigation_at']=max(state['last_navigation']+interval,state.get('verification_cooldown_until',0))
        if kind is not None or old_marker is not None:
            write_json(path,state)
            if self.metrics:
                self.metrics.data['legacy_batch_rest_cleared']=True
                self.metrics.save()
        return state

    def check_owner(self):
        if guard := self.options.get('collection_guard'):
            guard()

    def wait_until(self, due):
        while (remaining := due - time.time()) > 0:
            self.check_owner()
            time.sleep(min(remaining, 1))
        self.check_owner()

    def __enter__(self):
        if os.environ.get("VSA_TMALL_LIVE_ENABLED")!="1":raise NeedsInput("provider_disabled","Live Tmall collection is disabled")
        self.directory.mkdir(parents=True,exist_ok=True,mode=0o700);os.chmod(self.directory,0o700)
        try:
            self.stack.enter_context(single_task_lock(self.account_directory,reentrant=False))
            self.stack.enter_context(single_task_lock(self.directory))
            binding=self.directory/"account-binding.json"
            if binding.exists() and json.loads(binding.read_text()).get("account_id")!=self.options["account_id"]:
                raise NeedsInput("platform_configuration","This private profile is bound to a different account reference")
            if not binding.exists():write_json(binding,{"account_id":self.options["account_id"],"platform":"taobao-tmall"})
            risk=self.account_directory/"risk.json"
            if not self.allow_login and risk.exists() and json.loads(risk.read_text()).get("status")=="paused":
                raise NeedsInput(session_status(self.options)["reason"],"This platform account is paused; manual access verification is required")
            legacy=self.directory/"activity.json"
            if legacy.exists() and not (self.account_directory/"activity.json").exists():write_json(self.account_directory/"activity.json",json.loads(legacy.read_text()))
            due=self.navigation_activity().get("next_navigation_at",0)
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
                if state_path.exists():
                    state=json.loads(state_path.read_text())
                    current={(c["name"],c["domain"],c["path"]) for c in self.context.cookies(AUTH_URLS) if self.cookie_domain(c) and (c.get("expires",-1)<=0 or c["expires"]>time.time())}
                    cookies=[c for c in state.get("cookies",[]) if self.cookie_domain(c) and (c.get("expires",-1)<=0 or c["expires"]>time.time()) and (c["name"],c["domain"],c["path"]) not in current]
                    if cookies:self.context.add_cookies(cookies)
                    origins=[o for o in state.get("origins",[]) if platform_origin(o.get("origin",""))]
                    if origins:self.context.add_init_script("for (const o of "+json.dumps(origins)+") { if (location.origin === o.origin) for (const e of o.localStorage || []) if (localStorage.getItem(e.name) === null) localStorage.setItem(e.name,e.value); }")
            self.page=self.context.new_page();self.page.set_default_timeout(self.timeout*1000)
            self.owned_pages.append(self.page)
            self.context.on("response",self.observe_response)
            return self
        except BaseException as error:
            self.close()
            if isinstance(error,AgentError) and "Another task is running" in str(error):raise NeedsInput("resource_busy","This platform account/profile is already in use") from error
            if isinstance(error,(AgentError,KeyboardInterrupt,SystemExit)):raise
            raise NeedsInput("platform_connection","Unable to open the configured Chromium session") from error

    @staticmethod
    def cookie_domain(cookie):
        host=cookie.get("domain","").lstrip(".")
        return any(host==d or host.endswith("."+d) for d in ("taobao.com","tmall.com"))

    def charge(self,action):
        if self.metrics and action != 'navigate':
            self.check_owner()
            return
        path=self.account_directory/"activity.json";now=time.time()
        state=json.loads(path.read_text()) if path.exists() else {}
        limits = (self.pacing.navigation_per_ten_minutes,self.pacing.navigation_per_hour) if self.metrics else (60,120)
        for key,seconds,limit in (("ten_minutes",600,limits[0]),("hour",3600,limits[1])):
            bucket=state.get(key,{"start":now,"count":0})
            if now-bucket["start"]>=seconds:bucket={"start":now,"count":0}
            if bucket["count"]>=limit:raise NeedsInput("platform_budget","Platform account operation budget exhausted; wait for the window to reset",retry_at=bucket['start']+seconds)
            bucket["count"]+=1;state[key]=bucket
        state["last_action"]=action;write_json(path,state)

    def before_navigation(self, kind='navigate'):
        if self.metrics:
            return self.before_collection_navigation(kind)
        status=session_status(self.options)
        if status.get("status") in PAUSED_STATUSES.values():raise NeedsInput(status["reason"],"Platform access is paused; manual access verification is required")
        activity=self.account_directory/"activity.json"
        state=self.navigation_activity()
        previous=state.get("last_navigation",0)
        due=state.get("next_navigation_at",previous+30)
        delay=max(0,due-time.time())
        if delay>30:raise NeedsInput("platform_budget","Account quiet period is active; resume after next_navigation_at",retry_at=due)
        if delay:time.sleep(delay)
        self.charge("navigate")
        state=json.loads(activity.read_text());now=time.time()
        interval=max(LEGACY_PAGE_INTERVAL,self.pacing.slow_navigation_seconds) if state.get('slow_until',0)>now else LEGACY_PAGE_INTERVAL
        state.update(last_navigation=now,next_navigation_at=now+interval,navigation_count=state.get('navigation_count',0)+1)
        write_json(activity,state)
        self.deadline=time.monotonic()+self.timeout

    def before_collection_navigation(self, kind):
        activity=self.account_directory/'activity.json'
        state=self.navigation_activity()
        self.wait_until(state.get('next_navigation_at', 0))
        while True:
            status=session_status(self.options)
            if status.get('status') in PAUSED_STATUSES.values():
                raise NeedsInput(status['reason'],'Platform access is paused; manual access verification is required')
            self.check_risk()
            try:
                self.charge('navigate')
                break
            except NeedsInput as error:
                if error.reason != 'platform_budget' or error.retry_at is None:
                    raise
                self.metrics.data.setdefault('budget_waits',[]).append({'at':time.time(),'retry_at':error.retry_at})
                self.metrics.save()
                self.wait_until(error.retry_at)
        now=time.time()
        state=json.loads(activity.read_bytes())
        slow=state.get('slow_until',0)>now
        delay=max(self.pacing.navigation_seconds,self.pacing.slow_navigation_seconds) if slow else self.pacing.navigation_seconds
        state.update(last_navigation=now,next_navigation_at=now+delay,navigation_count=state.get('navigation_count',0)+1)
        write_json(activity,state)
        self.metrics.navigation(kind,now,slow=slow,interval=delay,min_interval=delay,
            account_counts={key:state[key]['count'] for key in ('ten_minutes','hour')})
        self.deadline=time.monotonic()+self.timeout

    def record_navigation_duration(self, elapsed):
        if not self.metrics:
            return
        self.metrics.data['navigations'][-1]['load_seconds']=round(elapsed,3)
        self.slow_navigation_count=self.slow_navigation_count+1 if elapsed>8 else 0
        if self.slow_navigation_count>=3:
            now=time.time()
            activity=self.account_directory/'activity.json'
            state=json.loads(activity.read_bytes())
            state.update(slow_until=now+600,next_navigation_at=max(state['next_navigation_at'],state['last_navigation']+self.pacing.slow_navigation_seconds))
            write_json(activity,state)
        self.metrics.save()

    def before_media_request(self):
        if not self.metrics:
            self.charge('download_media')
            time.sleep(self.random.uniform(2,6))
            return
        path=self.account_directory/'cdn.json'
        bucket=json.loads(path.read_bytes()) if path.exists() else {'start':0,'count':0,'next_at':0}
        due=bucket['next_at']
        if bucket['count']>=self.pacing.cdn_per_ten_minutes:
            due=max(due,bucket['start']+600)
            # 媒体限额等待与换页配额等待一样计入证据，验收的“无配额等待”不能漏掉它。
            self.metrics.data.setdefault('budget_waits',[]).append({'at':time.time(),'retry_at':due,'kind':'cdn'})
            self.metrics.save()
        self.wait_until(due)
        self.check_risk()
        now=time.time()
        if now>=bucket['start']+600:
            bucket.update(start=now,count=0)
        bucket.update(count=bucket['count']+1,next_at=now+self.pacing.cdn_seconds)
        write_json(path,bucket)

    def navigate(self,url):
        if not platform_origin(url):raise AgentError("Only Taobao/Tmall pages are allowed in this collector")
        from playwright.sync_api import TimeoutError
        self.before_navigation()
        self.expected_url=url
        started=time.monotonic()
        observed_recovery=self.verification_recoveries
        try:response=self.page.goto(url,wait_until="domcontentloaded",timeout=self.timeout*1000)
        except TimeoutError:
            self.check_risk()
            if self.verification_recoveries==observed_recovery:raise
            return
        self.record_navigation_duration(time.monotonic()-started)
        if response and response.status==401:self.require_login("Platform requires login")
        if response and response.status in {403,429}:self.pause_account("platform_restricted","Platform restricted access; automatic access stopped")
        if response and response.status in {404,410}:
            from .domain import ProductUnavailable
            raise ProductUnavailable("Tmall product is unavailable")

    def check_risk(self):
        signal=self.checked_risk_signal()
        if self.response_risk=='captcha' or self.has_challenge(signal):
            if (not self.has_challenge(signal) or not self.metrics or not self.expected_url or self.options.get('headless')
                or not platform_origin(signal.get('url') or self.page.url)):
                self.pause_account("platform_restricted","No visible manual verification page can be confirmed")
            self.wait_for_manual_verification()

    def checked_risk_signal(self):
        self.enforce_access({})
        signal=self.risk_signal()
        self.enforce_access(signal)
        return signal

    def risk_signal(self):
        return self.page.evaluate("""() => {
            const res=window.__ICE_APP_CONTEXT__?.loaderData?.home?.data?.res;
            const requested=new URL(location.href).searchParams.get('id');
            const sameItem=!!requested&&String(res?.item?.itemId)===requested;
            const enabled=value=>value===true||value==='true';
            const body=(document.body?.innerText||'').slice(0,5000);
            return {title:document.title,url:location.href,login:/login\\.(taobao|tmall)\\.com/.test(location.hostname),
                detail_restricted:sameItem&&(enabled(res.feature?.pcIdentityRisk)||enabled(res.feature?.pcResistDetail)),
                blocked:/访问过于频繁|Access Denied|Too Many Requests/i.test(body),
                challenge:/滑动验证|请向右滑动|行为验证|请完成下方验证/.test(body)};
        }""")

    def enforce_access(self,signal):
        if self.response_risk=='platform_restricted' or signal.get('detail_restricted') or signal.get('blocked') or re.search(
                r'访问受限|访问过于频繁|forbidden|too many requests|access denied',signal.get('title',''),re.I):
            self.pause_account('platform_restricted','Platform reports an access restriction; automatic access stopped')
        if self.response_risk=='login' or signal.get('login'):
            self.require_login('Platform login requires user action; automatic access stopped')

    @staticmethod
    def has_challenge(signal):
        return signal.get('challenge') or signal.get('risk') or re.search(r'验证码|安全验证|captcha',signal.get('title',''),re.I)

    def manual_access_confirmed(self):
        from playwright.sync_api import Error
        from .tmall import product_link
        from .tmall_browser import SNAPSHOT_JS,parse_snapshot
        from .tmall_discovery import LISTING_JS,public_shop_url,candidate_link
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
        from .notify_desktop import desktop_notice
        from .tmall import product_link

        events=self.metrics.data.setdefault('verifications',[])
        if events:
            self.pause_account('platform_restricted','Repeated manual verification in the same collection; automatic access stopped')
        now=time.time()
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
        if desktop_notice(notice_id,'captcha',execution='custom',occurrence=self.metrics.data['collection_id'],run=bool(job)):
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
            active=self.has_challenge(signal) or self.response_risk=='captcha'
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
            if self.has_challenge(signal) or self.response_risk=='captcha' or not self.manual_access_confirmed():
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
        event.update(status='recovered',resumed_at=time.time())
        self.metrics.save()
        desktop_notice(notice_id,None,execution='custom',run=bool(job))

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
            if (resource=="document" or business) and response.status in {401,403,429}:
                if response.status!=401:self.response_risk="platform_restricted"
                elif not self.response_risk:self.response_risk="login"
            if business and response.status==200:
                body=response.body()
                if len(body)<=4_000_000:
                    if any(code in body for code in (b"USER_VALIDATE",b"RGV587")) and self.response_risk not in {'platform_restricted','login'}:
                        self.response_risk="captcha" if self.metrics else "platform_restricted"
                    elif not self.response_risk and any(code in body for code in (b"SESSION_EXPIRED",b"NEED_LOGIN")):self.response_risk="login"
        except (Error,AttributeError,ValueError):return

    def follow_link(self,locator,url):
        if not platform_origin(url):raise AgentError("Only an observed platform link may be followed")
        if urljoin(self.page.url,locator.get_attribute("href") or "")!=url:raise AgentError("Observed link changed before navigation")
        self.before_navigation('click')
        started=time.monotonic()
        point=None;outcome='interrupted';activated=False
        def record_activation():
            nonlocal activated
            activated=True
            if self.metrics:self.metrics.click(started,'clicked',point,dispatched=True)
        try:
            locator.scroll_into_view_if_needed(timeout=5000)
            self.check_risk()
            if urljoin(self.page.url,locator.get_attribute('href') or '')!=url:
                outcome='target_changed'
                raise AgentError('Observed link changed before navigation')
            point=locator.evaluate(LINK_HIT_TEST,url,timeout=5000)
            if point is None:
                outcome='blocked'
                raise NeedsInput('needs_evidence','Link activation was blocked by the viewport or another element')
            self.expected_url=url
            self.click_link(locator,record_activation,position={'x':point['x'],'y':point['y']})
        finally:
            if self.metrics and not activated:self.metrics.click(started,outcome,point)
        self.record_navigation_duration(time.monotonic()-started)

    def click_link(self, locator, record_activation, **settings):
        from playwright.sync_api import TimeoutError
        settings.setdefault('timeout', self.timeout * 1000)
        if locator.get_attribute("target")=="_blank":
            with self.page.expect_popup(timeout=self.timeout*1000) as popup:
                locator.click(**settings)
                record_activation()
            previous=self.page;self.page=popup.value
            if self.page not in self.owned_pages:self.owned_pages.append(self.page)
            previous.close()
        else:
            locator.click(**settings)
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

    def pause_account(self,reason,message):
        prior=session_status(self.options)
        # A subsequent login error must not downgrade an unresolved detail restriction.
        if prior.get("reason") in {'platform_restricted','captcha'} and reason=='login':reason='platform_restricted'
        if self.metrics:
            events=self.metrics.data.get('verifications',[])
            if events and events[-1]['status'] in {'waiting','cooldown'}:
                events[-1]['status']='stopped'
            self.metrics.data['risk_events'].append({'at':time.time(),'kind':reason})
            self.metrics.save()
        risk_path=self.account_directory/"risk.json"
        risk=json.loads(risk_path.read_text()) if risk_path.exists() else {}
        if reason=="platform_restricted" and self.page:
            from .tmall import product_link
            try:link=product_link(self.expected_url or self.page.url)
            except (AgentError,ValueError):link=None
            if link and (risk.get("status")!="paused" or not risk.get("verification_url")):risk["verification_url"]=link["canonical_url"]
        write_json(self.directory/"session-status.json",{k:v for k,v in prior.items() if k!="profile_directory"} | {"status":PAUSED_STATUSES[reason],"reason":reason})
        write_json(risk_path,risk | {"status":"paused","reason":reason,"detected_at":time.time()})
        raise NeedsInput(reason,message)

    def verify_product_access(self,url):
        """Manual recovery requires current detail evidence, never only an account header."""
        from .tmall import product_link
        from .tmall_browser import SNAPSHOT_JS,parse_snapshot,product_detail
        target=product_link(url);prior=session_status(self.options)
        if not target or (prior.get("reason") in {'platform_restricted','captcha'} and prior.get("verification_url") and target["canonical_url"]!=prior["verification_url"]):
            self.pause_account("platform_restricted","Recovery must verify the original restricted product URL")
        self.check_risk()
        snapshot=self.page.evaluate(SNAPSHOT_JS)
        if not snapshot.get("authenticated"):self.require_login("The dedicated page is not authenticated")
        try:info=parse_snapshot(url,snapshot)
        except (NeedsInput,ProductUnavailable):
            self.pause_account("platform_restricted","The requested product identity is not verifiable")
        if not (snapshot.get("properties") or snapshot.get("parameters")) or not any(product_detail(row) for row in info["images"]):
            self.pause_account("platform_restricted","Product parameters and detail images must be visible before recovery")
        self.check_risk()
        self.save(True)
        write_json(self.account_directory/"risk.json",{"status":"active","verified_at":time.time(),
            "access_verified":True,"verification_url":info["source_url"]})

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
                if not page.is_closed():page.close()
        finally:
            try:
                if self.context and not self.endpoint:self.context.close()
            finally:
                try:
                    if self.playwright:self.playwright.stop()
                finally:self.stack.close()

    def __exit__(self,*args):self.close()


def login(options,url,timeout=300):
    from playwright.sync_api import Error
    from .tmall import product_link
    if not platform_origin(url):raise AgentError("Login requires a Taobao/Tmall page")
    if not 10<=timeout<=900:raise AgentError("Login timeout must be between ten and nine hundred seconds")
    prior=session_status(options);target=product_link(url)
    if prior.get("reason") in {'platform_restricted','captcha'} and (not target or (prior.get("verification_url") and target["canonical_url"]!=prior["verification_url"])):
        raise NeedsInput("platform_restricted","Recovery must verify the original restricted product URL")
    with ChromiumSession(options | {"headless":False},allow_login=True) as session:
        session.charge("manual_login")
        session.page.goto(url,wait_until="domcontentloaded",timeout=30000)
        print(json.dumps({"status":"waiting_for_user_login","profile_directory":str(session.directory)},ensure_ascii=False),flush=True)
        until=time.monotonic()+timeout
        while time.monotonic()<until:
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
                    if target:session.verify_product_access(target["canonical_url"])
                    else:
                        session.check_risk();session.save(True)
                        write_json(session.account_directory/"risk.json",{"status":"active","verified_at":time.time()})
                    session.page=previous
                    return session_status(options)
            time.sleep(1)
        session.require_login("Login was not completed before the deadline")
