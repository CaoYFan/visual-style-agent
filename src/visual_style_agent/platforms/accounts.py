"""Private profiles and explicit manual login for survey and admitted accounts."""
import hashlib
import json
import threading
from pathlib import Path

from ..domain import AgentError, NeedsInput
from ..storage import single_task_lock, write_json
from .alibaba_identity import account_identity, carry_account_budgets, linked_workbench_account, session_root
from .admission import missing_evidence
from .registry import LEGACY, installed

_windows = {}
_lock = threading.Lock()


def account_root(root, platform):
    if platform==LEGACY or platform not in installed():raise AgentError('请选择新平台的专用账号')
    return session_root(root)/platform


def register(root, platform, label):
    if not isinstance(label,str) or not 1<=len(label.strip())<=48 or not label.isprintable():
        raise AgentError('请输入 1 至 48 字的账号备注')
    label=label.strip()
    directory=account_root(root,platform)/hashlib.sha256(label.encode()).hexdigest()
    with single_task_lock(directory):
        directory.chmod(0o700)
        if not (directory/'account.json').exists():
            write_json(directory/'account.json',{'label':label,'status':'needs_login'})
    return {'profile_id':directory.name,'platform':platform}


def profile(root, platform, ident):
    import re
    if not isinstance(ident,str) or not re.fullmatch('[0-9a-f]{64}',ident):raise AgentError('无效的专用账号')
    base=account_root(root,platform)
    path=base/ident
    if path.resolve()!=base.resolve()/ident or not (path/'account.json').is_file():raise AgentError('找不到专用账号')
    return path


def account_state(directory, config):
    path = directory/'account.json'
    state = json.loads(path.read_bytes())
    old_prefix = config.id + ':'
    if config.account_family == 'alibaba' and (state.get('account_id') or '').startswith(old_prefix):
        required = {'status':'needs_verification', 'reason':'请重新登录核对原淘宝账号'}
        if state['status'] != 'needs_verification':
            try:
                with single_task_lock(directory):
                    state = json.loads(path.read_bytes())
                    if (state.get('account_id') or '').startswith(old_prefix):
                        state.update(required)
                        write_json(path, state)
            except AgentError as exc:
                if 'Another task is running' not in str(exc):
                    raise
                # A login window owns the file until the operator confirms its identity.
                return state | required
    return state


def accounts(root):
    result=[]
    for platform,package in installed().items():
        rows=[]
        if platform!=LEGACY:
            for entry in sorted(account_root(root,platform).glob('*/account.json')):
                directory=profile(root,platform,entry.parent.name)
                value=account_state(directory, package.config)
                with _lock:opened=directory in _windows
                rows.append({'profile_id':directory.name,'label':value['label'],'status':value['status'],
                             'login_open':opened,'reason':value.get('reason'),
                             'shared_with_tmall':package.config.account_family=='alibaba' and linked_workbench_account(value.get('account_id'))})
        result.append({'id':platform,'name':package.config.display_name,'version':package.config.version,
                       'account_family':package.config.account_family,'hosts':sorted({r.host for r in package.config.match}|set(package.config.short_links)),
                       'missing':missing_evidence(package),'accounts':rows,'legacy':platform==LEGACY})
    return result


def choose(root, platform, ident=None):
    base=account_root(root,platform)
    paths=[profile(root,platform,ident)] if ident else [p.parent for p in base.glob('*/account.json')]
    config=installed()[platform].config
    ready=[]
    for directory in paths:
        row=account_state(directory,config)
        if row['status']=='ready' and row.get('account_id'):ready.append((directory,row))
    if len(ready)!=1:raise NeedsInput('login','请先登录并选择一个已就绪的专用账号')
    directory,row=ready[0]
    return {**({'category_data_directory':str(Path(root).resolve())} if platform=='vip' else {}),
            'profile_directory':str(directory),'account_id':row['account_id'],
            'session_directory':str(session_root(root) if config.account_family=='alibaba' else base),'platform':platform}


def session_report(options):
    if options.get('platform',LEGACY)==LEGACY:
        from ..browser_session import session_status
        return session_status(options)
    directory=Path(options['profile_directory'])
    try:
        state=account_state(directory, installed()[options['platform']].config)
        binding=json.loads((directory/'account-binding.json').read_bytes())
    except (OSError,ValueError):
        return {'status':'needs_login','verification_required':True}
    verified=(state.get('status')=='ready' and state.get('account_id')==options.get('account_id') and
              binding=={'platform':options['platform'],'account_id':options.get('account_id')})
    return {'status':'authenticated' if verified else 'needs_login','verification_required':not verified}


def cookie_identities(context, config):
    from urllib.parse import unquote
    rule=config.risk
    names=set(rule['logged_in_probe'])
    if not names:return None, None
    found=set()
    for cookie in context.cookies([rule['login_url']]):
        domain=cookie['domain'].lstrip('.').lower()
        if cookie['name'] in names and any(domain==d or domain.endswith('.'+d) for d in rule['domains']):
            value=unquote(cookie['value']).strip()
            if value:found.add(value)
    if len(found)!=1:return None, None
    nick=found.pop()
    previous=config.id+':'+hashlib.sha256(nick.encode()).hexdigest()[:24]
    if config.account_family=='alibaba':
        identity=account_identity(nick)
        return (identity['account_id'] if identity else None), previous
    return previous, None


def observed_identity(context, config):
    return cookie_identities(context, config)[0]


class IdentityProbe:
    """Observe only the documented identity response emitted by normal page navigation."""
    def __init__(self, context, config):
        self.context = context
        self.config = config
        self.rule = config.risk.get('identity_response')
        self.member = None
        if self.rule:
            context.on('response', self.observe)

    def observe(self, response):
        from urllib.parse import urlsplit
        from playwright.sync_api import Error
        parts = urlsplit(response.url)
        if parts.scheme != 'https' or parts.hostname != self.rule['host'] or parts.path != self.rule['path']:
            return
        self.member = None
        if response.status != 200:
            return
        try:
            payload = response.json()
            value = payload['data'][self.rule['field']]
            if isinstance(value, (str, int)) and str(value).isdecimal() and int(value) > 0:
                self.member = self.config.id + ':' + hashlib.sha256(str(value).encode()).hexdigest()[:24]
        except (KeyError, ValueError, TypeError, Error):
            return

    def current(self):
        return self.member if self.rule else observed_identity(self.context, self.config)


def confirm_identity(directory, config, state, probe):
    actual, previous = ((probe.current(), None) if probe.rule else cookie_identities(probe.context, config))
    bound = state.get('account_id')
    if not actual or bound and bound not in (actual, previous):
        state.update(status='needs_verification', reason='未能核对绑定的账号身份')
        return
    if previous and previous == bound:
        # Preserve an existing access restriction when the verified identity moves accounts.
        from ..browser_session import account_store
        old = account_store({'account_id':previous,'session_directory':str(directory.parent)})
        shared = account_store({'account_id':actual,'session_directory':str(directory.parent.parent)})
        with single_task_lock(old, reentrant=False), single_task_lock(shared, reentrant=False):
            old_risk = old/'risk.json'
            if old_risk.is_file():
                risk = json.loads(old_risk.read_bytes())
                shared_risk = shared/'risk.json'
                current = json.loads(shared_risk.read_bytes()) if shared_risk.exists() else {}
                if risk.get('status')=='paused':
                    if current.get('status')=='paused' and current.get('verification_url')!=risk.get('verification_url'):
                        state.update(status='needs_verification',reason='请先复查共享账号原受限商品')
                        return
                    write_json(shared_risk,risk | {'restricted_until':max(risk.get('restricted_until') or 0,current.get('restricted_until') or 0)})
            carry_account_budgets(old, shared)
    write_json(directory/'account-binding.json',{'platform':config.id,'account_id':actual})
    state.update(status='ready',account_id=actual,reason=None)


def login(root, platform, ident, confirm=False):
    directory=profile(root,platform,ident)
    config=installed()[platform].config
    with _lock:
        if confirm:
            if directory not in _windows:raise AgentError('请先打开专用登录窗口')
            _windows[directory].set()
        elif directory not in _windows:
            event=threading.Event()
            _windows[directory]=event
            threading.Thread(target=_login_window,args=(directory,config,event),daemon=True).start()
    return {'profile_id':ident,'status':'checking' if confirm else 'awaiting_login'}


def _login_window(directory, config, confirm):
    from playwright.sync_api import sync_playwright
    try:
        with single_task_lock(directory,reentrant=False):
            state_path=directory/'account.json'
            state=json.loads(state_path.read_bytes())
            state.update(status='needs_login',reason=None)
            write_json(state_path,state)
            try:
                with sync_playwright() as playwright:
                    context=playwright.chromium.launch_persistent_context(str(directory/'chromium'),channel='chrome',headless=False)
                    try:
                        probe=IdentityProbe(context,config)
                        page=context.pages[0] if context.pages else context.new_page()
                        page.goto(config.risk['login_url'],wait_until='domcontentloaded',timeout=45000)
                        # Keep Playwright dispatching response events while the operator signs in.
                        import time
                        deadline=time.monotonic()+300
                        while not confirm.is_set() and time.monotonic()<deadline:
                            page.wait_for_timeout(250)
                        if not confirm.is_set():return
                        confirm_identity(directory,config,state,probe)
                    finally:context.close()
            except Exception:
                state.update(status='needs_login',reason='专用登录窗口已关闭或连接中断')
            finally:write_json(state_path,state)
    except AgentError:pass  # existing owner keeps its profile and status
    finally:
        with _lock:_windows.pop(directory,None)
