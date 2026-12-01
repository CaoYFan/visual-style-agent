"""Product URL recognition and trusted, content-addressed collector releases."""
from dataclasses import dataclass
from functools import lru_cache
import hashlib
import importlib
import importlib.util
import json
import os
from pathlib import Path
import re
import sys
from threading import RLock
from urllib.parse import parse_qs, urljoin, urlsplit

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from ..domain import AgentError, NeedsInput
from ..http_assets import request
from ..skill_standard import validate_skill

ROOT = Path(__file__).parent
LEGACY = 'tmall'
FIELDS = ('platform','platform_package_version','platform_package_sha256')
REGIONS = {'main','detail','sku','notice'}
_IMPORT_LOCK = RLock()


class Route(BaseModel):
    host: str
    path: str
    query: str | None = None


class Capabilities(BaseModel):
    session: str
    account_hold: bool
    store_discovery: bool
    variants: bool


class Manifest(BaseModel):
    model_config = ConfigDict(extra='allow', frozen=True)
    id: str = Field(pattern=r'^[a-z][a-z0-9-]*$')
    display_name: str = Field(min_length=1)
    version: str = Field(pattern=r'^\d+\.\d+\.\d+$')
    live_env: str = Field(pattern=r'^VSA_[A-Z0-9_]+_LIVE_ENABLED$')
    adapter: str | None
    legacy_adapter: str | None = None
    match: list[Route]
    short_links: list[str]
    canonical_url: str
    regions: dict[str,str]
    media: dict
    limits: dict[str,int]
    capabilities: Capabilities
    account_family: str | None = None
    repair_suite: list[str] = Field(default_factory=lambda: ["test_platform_dom_product.py"], min_length=1)

    @model_validator(mode='after')
    def consistent(self):
        if not self.match and self.id!='manual-page':raise ValueError('Missing product route')
        if set(self.regions)!=REGIONS or '{product_id}' not in self.canonical_url:
            raise ValueError('Invalid canonical URL or collection regions')
        if any(not re.fullmatch(r'test_[a-z0-9_]+[.]py(?:::test_[a-z0-9_]+)?', name) for name in self.repair_suite):
            raise ValueError('Invalid repair test filename')
        if self.adapter and ':' in self.adapter:
            module, _, name = self.adapter.partition(':')
            if module != f'visual_style_agent.platforms.{self.id}.adapter' or not name.isidentifier():
                raise ValueError('Adapter must belong to its platform package')
        for rule in self.match:
            if re.compile(rule.path).groups != (0 if rule.query else 1):
                raise ValueError('Product route must have one unambiguous ID source')
        return self


@dataclass(frozen=True)
class Package:
    path: Path
    config: Manifest
    sha256: str

    @property
    def stamp(self):
        return dict(zip(FIELDS,(self.config.id,self.config.version,self.sha256),strict=True))

    @property
    def spec(self):
        if self.config.legacy_adapter:
            return self.config.legacy_adapter
        if self.config.adapter and ':' in self.config.adapter:
            return self.config.adapter
        return f'visual_style_agent.platforms.{self.config.id}.adapter:{self.config.adapter}'

    def module(self, component):
        name = f'{__package__}.{self.config.id}'
        if self.path.parent != ROOT:
            name = f'{__package__}._release_{self.sha256}'
            with _IMPORT_LOCK:
                if name not in sys.modules:
                    spec = importlib.util.spec_from_file_location(name,self.path/'__init__.py',submodule_search_locations=[str(self.path)])
                    module = importlib.util.module_from_spec(spec)
                    sys.modules[name] = module
                    try:spec.loader.exec_module(module)
                    except BaseException:
                        del sys.modules[name]
                        raise
        return importlib.import_module(name+'.'+component)

    def factory(self):
        if self.config.adapter is None:
            raise NeedsInput('platform_not_admitted', self.config.display_name+'尚未完成真实采集准入')
        return getattr(self.module('adapter'), self.config.adapter.rsplit(':',1)[-1])


def files(path):
    result = {}
    for entry in sorted(path.rglob('*')):
        rel = entry.relative_to(path)
        if '__pycache__' in rel.parts or entry.name in {'.DS_Store'} or entry.suffix=='.pyc':continue
        if entry.is_symlink():raise AgentError('Platform package contains a symbolic link')
        if entry.is_file():result[rel.as_posix()] = entry.read_bytes()
    return result


def read_package(path):
    contents = files(path)
    try:
        config = Manifest.model_validate_json(contents['platform.json'])
        _, body = validate_skill({'SKILL.md':contents['SKILL.md']},config.id)
        if any(f'`{region}`' not in body for region in config.regions):
            raise AgentError('Platform Skill is missing a collection region')
        if config.adapter and not {'adapter.py','__init__.py','snapshot.js'}.issubset(contents):
            raise AgentError('Platform adapter resources are incomplete')
    except (KeyError, ValueError, ValidationError) as exc:
        raise AgentError('Invalid platform package') from exc
    digest = hashlib.sha256()
    for name,content in contents.items():
        digest.update(name.encode()+b'\0'+hashlib.sha256(content).digest())
    return Package(path,config,digest.hexdigest())


@lru_cache
def bundled():
    packages = {}
    for match in sorted(ROOT.glob('*/platform.json')):
        package = read_package(match.parent)
        if package.config.id!=match.parent.name:raise AgentError('Platform package directory differs from ID')
        packages[package.config.id] = package
    return packages


def installed():
    release_file=ROOT/'releases'/'active.json'
    packages=bundled()
    if not release_file.is_file() or not registry_enabled():return packages
    return active_packages(release_file.read_bytes())


@lru_cache(maxsize=8)
def active_packages(state):
    packages=bundled().copy()
    for platform,sha in json.loads(state).items():
        if platform not in packages or not re.fullmatch('[0-9a-f]{64}',sha):raise AgentError('无效的平台包发布记录')
        package=read_package(ROOT/'releases'/platform/sha)
        if package.sha256!=sha or package.config.id!=platform:raise AgentError('发布的平台包哈希不符')
        packages[platform]=package
    return packages


def registry_enabled():
    return os.environ.get('VSA_PLATFORM_REGISTRY_ENABLED','1')!='0'


def for_adapter(spec):
    return next((p for p in installed().values() if p.config.adapter and p.spec==spec),None)


def identify(value):
    parts=urlsplit(value)
    matches=[]
    for package in installed().values():
        if not registry_enabled() and package.config.id!=LEGACY:continue
        for rule in package.config.match:
            if parts.hostname!=rule.host:continue
            if (parts.scheme not in {'https','http'} or parts.username is not None or parts.password is not None
                    or parts.port not in {None,80,443}):
                raise AgentError('Invalid product URL authority')
            match=re.fullmatch(rule.path,parts.path)
            if not match:continue
            if rule.query:
                ids=parse_qs(parts.query,keep_blank_values=True).get(rule.query,[])
                if len(ids)!=1 or not re.fullmatch(r'[1-9][0-9]{0,19}',ids[0]):
                    raise AgentError('Expected one unambiguous numeric product ID')
                ident=ids[0]
            else:ident=match[1]
            matches.append({'platform':package.config.id,'product_id':ident,
                            'canonical_id':f'{package.config.id}:{ident}',
                            'canonical_url':package.config.canonical_url.format(product_id=ident)})
    if len(matches)>1:raise AgentError('unsupported_platform: ambiguous product URL')
    return matches[0] if matches else None


def resolve(value, *, fetch=request):
    short_hosts={host for package in installed().values() for host in package.config.short_links}
    seen=set()
    for step in range(6):
        link=identify(value)
        if link:return link
        parts=urlsplit(value)
        if (not registry_enabled() or parts.hostname not in short_hosts or parts.scheme!='https'
                or parts.username is not None or parts.password is not None or parts.port not in {None,443}):
            break
        if step==5 or value in seen:raise AgentError('分享链接跳转过多或循环')
        seen.add(value)
        status, headers, _ = fetch(value,method='HEAD')
        if status not in {301,302,303,307,308} or not headers.get('location'):break
        value=urljoin(value,headers['location'])
    raise AgentError('unsupported_platform: 未识别到商品详情页')


@lru_cache
def manual_package():
    return read_package(ROOT/'offline'/'manual-page')


def recorded_package(platform, sha=None):
    if platform=='manual-page' and (sha is None or sha==manual_package().sha256):return manual_package()
    current = installed().get(platform)
    if current is None:
        raise NeedsInput('platform_package_unavailable','未知的采集平台')
    if sha is None or sha == current.sha256:
        return current
    if isinstance(sha,str) and re.fullmatch('[0-9a-f]{64}',sha):
        original = bundled()[platform]
        if sha == original.sha256:
            return original
        directory = ROOT/'releases'/platform/sha
        if directory.is_dir():
            historical = read_package(directory)
            if historical.config.id == platform and historical.sha256 == sha:
                return historical
    raise NeedsInput('platform_package_unavailable','任务冻结的平台包缺失或内容哈希不符')


def pinned(options, fallback=LEGACY):
    package = recorded_package(options.get('platform',fallback), options.get('platform_package_sha256'))
    if any(k in options for k in FIELDS[1:]) and not all(options.get(k)==v for k,v in package.stamp.items()):
        raise NeedsInput('platform_package_unavailable','任务冻结的平台包缺失或内容哈希不符')
    return package


def discovery_path(platform, options):
    package = pinned(options, fallback=platform)
    if package.config.id == LEGACY:
        return package.module('discovery').discovery_path(options)
    return Path(options['asset_directory'])/'collection-progress.json'


def collector(options):
    return pinned(options).factory()(options)
