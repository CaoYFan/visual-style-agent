"""A dedicated Chrome session for packages that verify a rendered product page."""
from contextlib import ExitStack
import json
import os
import random
from pathlib import Path
import time
from urllib.parse import urlsplit, urlunsplit

from playwright.sync_api import Error as BrowserError, sync_playwright

from ..collection_metrics import CollectionMetrics
from .pacing import AccountPacing, effective_pacing, read_navigation_batch
from ..domain import AgentError, NeedsInput, ProductUnavailable
from ..storage import single_task_lock, write_json
from ..browser_session import account_store, navigation_batch_directory
from .alibaba_identity import linked_workbench_account, workbench_profile
from .accounts import IdentityProbe
from .admission import missing_evidence
from .registry import identify, installed, pinned


class ProductSession(AccountPacing):
    def __init__(self, options, *, pilot=False, mode=None):
        if mode not in (None, 'survey', 'survey_recheck'):
            raise AgentError('未知的浏览器模式')
        self.survey = mode in ('survey', 'survey_recheck')
        self.survey_recheck = mode == 'survey_recheck'
        self.pilot = pilot or self.survey
        self.options = options
        self.package = pinned(options)
        self.identity = None
        self.page_snapshot = None
        self.target_url = None
        self.response_gate = None
        self.risk_detail = ''
        self.stack = ExitStack()
        self.timeout=45
        self.random=random.SystemRandom()
        self.slow_navigation_count=0
        self.batch_boundary=False
        self.pacing=effective_pacing(self.package.config.model_extra.get('pacing',{}), options.get('pacing'), pilot=self.pilot)

    def __enter__(self):
        cfg = self.package.config
        if self.survey and (not cfg.model_extra.get('survey') or self.options.get('manual_product_recheck')):
            raise AgentError('该平台或账号模式不支持单页勘察')
        if not self.survey and (missing_evidence(self.package, pilot=self.pilot) or not self.pilot and os.environ.get(cfg.live_env) != '1'):
            raise NeedsInput('platform_not_admitted', cfg.display_name + '仍在勘察或尚未开放')
        try:
            directory = Path(self.options['profile_directory']).resolve()
            base = Path(self.options['session_directory']).resolve()
            # Account safety follows the installed service even for a job pinned before identity migration.
            shared = installed()[cfg.id].config.account_family == 'alibaba'
            account = self.options['account_id']
            if shared and not account.startswith('alibaba-'):
                raise NeedsInput('login','请重新核对淘宝账号')
            profile_root = base/cfg.id if shared else base
            if directory.parent != profile_root or profile_root.name != cfg.id:
                raise AgentError('专用账号配置与平台不符')
            self.account_directory = account_store(self.options)
            self.batch_directory = self.account_directory/'navigation-batch'
            if shared:
                batch_options = self.options | {'profile_directory':str(workbench_profile()),
                                                'workbench_live':bool(self.options.get('workbench_live') and linked_workbench_account(account))}
                self.batch_directory = navigation_batch_directory(batch_options)
            for lock in (self.batch_directory, self.account_directory, directory):
                self.stack.enter_context(single_task_lock(lock, reentrant=False))
            state = json.loads((directory/'account.json').read_bytes())
            binding = json.loads((directory/'account-binding.json').read_bytes())
            allowed = {'ready','paused'} if self.options.get('manual_product_recheck') else {'ready'}
            if state.get('status') not in allowed or binding != {'platform': cfg.id, 'account_id': account} or state.get('account_id') != account:
                raise NeedsInput('login', '请核对专用账号的登录状态')
            if shared:
                # Enrol once under the account lock. Both Tmall entry points keep their former batch paths.
                ledger = self.account_directory/'navigation-batch'/'batch.json'
                if not ledger.exists():
                    previous = read_navigation_batch(self.batch_directory)
                    write_json(ledger,previous)
            risk_file=self.account_directory/'risk.json'
            risk=json.loads(risk_file.read_bytes()) if risk_file.is_file() else {}
            self.check_pause_record(risk)
            self.directory = directory
            self.account_label = state['label']
            measurement=self.options.get('asset_directory') or self.account_directory
            self.metrics=self.stack.enter_context(CollectionMetrics(measurement,self.pacing.cdn_concurrency).attempt())
            self.metrics.configure_pacing(self.pacing.model_dump())
            driver = self.stack.enter_context(sync_playwright())
            self.context = driver.chromium.launch_persistent_context(str(directory/'chromium'), channel='chrome', headless=False)
            self.stack.callback(self.context.close)
            self.probe = IdentityProbe(self.context, cfg)
            self.page = self.context.new_page()
            if self.survey:
                self.denied_navigation = None
                self.page.route('**/*', self.survey_route)
            self.media_responses = {}
            self.page.on('response', self.observe_image)
            return self
        except BaseException as exc:
            self.stack.close()
            if self.survey and isinstance(exc,BrowserError):
                raise AgentError('专用 Chrome 无法启动，请核对浏览器是否正被占用') from None
            if isinstance(exc, AgentError) and 'Another task is running' in str(exc):
                raise NeedsInput('resource_busy', '专用账号正被占用') from exc
            raise

    def __exit__(self, *exc):
        self.stack.__exit__(*exc)

    def guard(self):
        callback = self.options.get('collection_guard')
        if callback:
            callback()

    def check_account_pause(self):
        path=self.account_directory/'risk.json'
        risk=json.loads(path.read_bytes()) if path.is_file() else {}
        self.check_pause_record(risk)

    def check_pause_record(self, risk):
        if (risk.get('restricted_until') or 0)>time.time():
            raise NeedsInput('platform_restricted','平台提示的限制时间尚未结束',retry_at=risk['restricted_until'])
        if self.survey_recheck:
            if (risk.get('status')!='paused' or risk.get('reason')!='platform_restricted'
                    or not risk.get('verification_url') or risk['verification_url']!=self.options.get('seed_url')):
                raise NeedsInput('platform_restricted','本次复查须与原账号暂停记录中的商品一致')
        elif risk.get('status')=='paused' and not self.options.get('manual_product_recheck'):
            raise NeedsInput(risk.get('reason','login'),'账号需要复查原商品')

    def pause(self, reason):
        path = self.directory/'account.json'
        state = json.loads(path.read_bytes())
        state.update(status='paused' if reason == 'platform_restricted' else 'needs_verification', reason=reason)
        write_json(path, state)
        risk_file=self.account_directory/'risk.json'
        prior=json.loads(risk_file.read_bytes()) if risk_file.is_file() else {}
        if prior.get('status')=='paused' and prior.get('reason')=='platform_restricted':reason='platform_restricted'
        original=prior.get('verification_url') if prior.get('status')=='paused' else None
        write_json(risk_file,prior | {'status':'paused','reason':reason,'verification_url':original or self.target_url,
                                   'detected_at':time.time()})
        detail = getattr(self,'risk_detail','')
        raise NeedsInput(reason, '专用账号需要人工复查'+('（'+detail+'）' if detail else ''))

    def confirm_access(self, canonical):
        path = self.account_directory/'risk.json'
        risk = json.loads(path.read_bytes()) if path.exists() else {}
        if risk.get('status')=='paused' and risk.get('verification_url') and risk['verification_url']!=canonical:
            raise NeedsInput('platform_restricted','请在原平台复查受限商品')
        due=time.time()+self.pacing.verification_cooldown_seconds
        state=self.navigation_activity()
        state.update(verification_cooldown_until=due,next_navigation_at=max(due,state.get('next_navigation_at',0)))
        write_json(self.account_directory/'activity.json',state)
        self.wait_until(due)
        self.check_risk()
        if identify(self.page.url)!=identify(canonical):
            self.pause('platform_restricted')
        state_path = self.directory/'account.json'
        state = json.loads(state_path.read_bytes())
        if state.get('status')=='paused':
            write_json(state_path, state | {'status':'ready','reason':None})
        write_json(self.account_directory/'risk.json',{'status':'active','access_verified':True,
                                                      'verified_at':time.time(),'verification_url':canonical})

    def observe_image(self, response):
        parts=urlsplit(response.url)
        if (response.request.resource_type in ('document','xhr','fetch') and parts.hostname and
                any(parts.hostname==host or parts.hostname.endswith('.'+host) for host in self.package.config.risk['domains'])):
            if response.status in (403,429):
                self.response_gate='platform_restricted'
                self.risk_detail=f'{parts.hostname} 的 {response.request.resource_type} 请求返回 HTTP {response.status}'
            elif response.status==401 and not self.response_gate:self.response_gate='login'
        if response.request.resource_type!='image' or response.status!=200:
            return
        if (parts.scheme=='https' and parts.hostname and not parts.username and not parts.password and
                any(parts.hostname==host or parts.hostname.endswith('.'+host) for host in self.package.config.media['hosts'])):
            # Keep handles for images actually delivered by this page, without persisting signed query strings.
            url=urlunsplit((parts.scheme,parts.netloc,parts.path,'',''))
            if len(self.media_responses)<600:self.media_responses[url]=response

    def delivered_image(self, url):
        response=self.media_responses.get(url)
        if not response:return None
        from playwright.sync_api import Error
        try:
            if int(response.headers.get('content-length') or 0)>25_000_000:
                raise NeedsInput('needs_evidence','页面图片超过归档上限')
            return response.body()
        except Error:
            return None

    def check_risk(self):
        self.guard()
        page = self.page
        if self.response_gate:self.pause(self.response_gate)
        if urlsplit(page.url).hostname == urlsplit(self.package.config.risk['login_url']).hostname:
            self.pause('login')
        for key, reason in [('login_selector','login'), ('challenge_selector','platform_restricted')]:
            selector = self.package.config.risk.get(key)
            if selector and page.locator(selector).first.is_visible():
                self.pause(reason)
        gate = page.evaluate("""blocked => {
          const visible = el => !!el.getBoundingClientRect().width && !!el.getBoundingClientRect().height;
          if ([...document.querySelectorAll('iframe')].some(el=>visible(el) && /captcha|punish|verify|passport|login\\./i.test(el.src))) return true;
          if (blocked.some(word => document.title.includes(word) || document.body.innerText.slice(0,3000).includes(word))) return true;
          return /安全验证|访问受限|访问被拒绝|验证码/.test(document.title) ||
            /请完成安全验证|当前访问受限|请拖动滑块/.test(document.body.innerText.slice(0,3000));
        }""", self.package.config.risk.get("blocked_text", []))
        if gate:
            self.risk_detail='页面出现可见验证或访问限制提示'
            self.pause('platform_restricted')
        if self.probe.current() != self.options['account_id']:
            self.pause('login')
        self.identity = {'account_id': self.options['account_id'], 'nick_display': self.account_label}

    def read(self, url):
        link = identify(url)
        if getattr(self,'survey',False) and link != identify(self.options['seed_url']):
            raise AgentError('勘察仅允许指定的单个商品链接')
        if not link or link['platform'] != self.package.config.id:
            raise ProductUnavailable('链接没有指向所选平台的商品')
        if self.survey_recheck and self.target_url is not None:
            raise AgentError('本次原商品复查已执行')
        canonical = link['canonical_url']
        if self.page_snapshot and self.page_snapshot[0] == canonical and identify(self.page.url) == link:
            self.check_risk()
            return self.page_snapshot[1]
        self.target_url = canonical
        self.before_collection_navigation('navigate',access_check=self.page_snapshot is None)
        if self.probe.rule:
            self.probe.member = None
        self.media_responses.clear()
        start=time.monotonic()
        try:
            try:
                response = self.page.goto(canonical, wait_until='domcontentloaded', timeout=45000)
            except BrowserError:
                if getattr(self,'denied_navigation',None):
                    self.pause(self.denied_navigation)
                if getattr(self,'survey',False):
                    raise AgentError('勘察商品页未能加载') from None
                raise
        finally:
            self.record_navigation_duration(time.monotonic()-start)
            self.finish_navigation_batch()
        if response and response.status in (401, 403, 429):
            self.risk_detail=f'商品页返回 HTTP {response.status}'
            self.pause('platform_restricted')
        if response and response.status in (404, 410):
            raise ProductUnavailable('商品已下架或档期结束')
        self.page.wait_for_timeout(3500)
        self.check_risk()
        if identify(self.page.url) != link:
            raise ProductUnavailable('商品已下架或跳转到其他页面')
        script = (self.package.path/'snapshot.js').read_text()
        media = self.package.config.media | ({'survey':True} if getattr(self,'survey',False) else {})
        data = self.page.evaluate(script,media)
        selector = self.package.config.model_extra.get('detail_anchor')
        if selector and not data.get('unavailable') and not any(r['role']=='detail' for r in data.get('images',[])):
            anchor=self.page.locator(selector).first
            if anchor.count():
                anchor.scroll_into_view_if_needed(timeout=5000)
                self.page.wait_for_timeout(1500)
                self.check_risk()
                data=self.page.evaluate(script,media)
        self.page_snapshot = canonical, data
        return data

    def survey_route(self, route):
        request = route.request
        if request.is_navigation_request() and request.frame == self.page.main_frame:
            if identify(request.url) != identify(self.options['seed_url']):
                self.denied_navigation = ('login' if urlsplit(request.url).hostname ==
                    urlsplit(self.package.config.risk['login_url']).hostname else 'platform_restricted')
                return route.abort()
        route.continue_()
