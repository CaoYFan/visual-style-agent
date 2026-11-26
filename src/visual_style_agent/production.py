"""One-link production entry and offline, credential-free readiness checks."""
from .platforms import registry
import os
from pathlib import Path
from urllib.parse import urlsplit

from .domain import AgentConfig,AgentError,BrowserPacing
from .intake import canonical_url
from .model_budget import nano,price
from .storage import canonical


REFERENCE_COUNT = 5
REFERENCE_OPTIONS = dict(media_scope='full',max_images=60,media_limit_policy='verified_cap',
    discovery_scope='same_store',discovery_pages=2,discovery_rank='verified_sales',discovery_entry='seed_click')


TMALL_REFERENCE_COUNT = REFERENCE_COUNT
TMALL_REFERENCE_OPTIONS = REFERENCE_OPTIONS


def production_config(value):
    try:return AgentConfig.model_validate_json(value.read_text()) if isinstance(value,Path) else AgentConfig.model_validate(value)
    except (ValueError,OSError):raise AgentError('Invalid production configuration; keep credentials in environment variables') from None


def production_preflight(config: AgentConfig,environ=None):
    environ=os.environ if environ is None else environ
    missing=[]
    v2=config.production_workflow_version==2
    generation=not v2 or not config.learning_only
    if config.learning_only and generation:missing.append('generation_enabled_config')
    if config.execution=='custom':
        if not config.text_model or not config.vision_model:missing.append('text_and_vision_profiles')
        if not config.model_budget:missing.append('model_budget.prices_and_limits')
        if generation and not config.image_budget:missing.append('image_budget.amount_per_operation')
        elif generation and config.image_adapter in {'visual_style_agent.relay_images:RelayImages','visual_style_agent.yingchu_images:YingchuImages'} and config.image_budget.model_id!=config.image_options.get('model_id','doubao-seedream-5-0-pro'):missing.append('image_budget.model_id')
        if not config.allow_remote_assets:missing.append('allow_remote_assets_authorization')
        if environ.get('VSA_RELAY_LIVE_ENABLED')!='1':missing.append('VSA_RELAY_LIVE_ENABLED')
        if not environ.get('VSA_RELAY_API_KEY','').strip():missing.append('VSA_RELAY_API_KEY')
        if generation and config.image_adapter=='disabled':missing.append('image_adapter')
        if generation and config.image_adapter=='visual_style_agent.yingchu_images:YingchuImages':
            if not environ.get('VSA_YINGCHU_IMAGE_SK','').strip().startswith('sk-mg-'):missing.append('VSA_YINGCHU_IMAGE_SK')
            if type(config.image_options.get('tenant_id')) is not int or config.image_options['tenant_id']<=0:missing.append('image_options.tenant_id')
            if not config.image_options.get('asset_urls') and config.image_options.get('allow_uploads') is not True:
                missing.append('image_options.asset_urls_or_allow_uploads')
        if config.model_budget:
            output_cap=config.model_budget.per_request_output_tokens or max(
                (cap for p in [config.text_model,config.vision_model] if p
                 for cap in [p.provider_options.get('max_tokens',4096)] if type(cap) is int),default=4096)
            if not config.skill_main_only and type(output_cap) is int and output_cap>=config.total_token_limit:
                missing.append('model_budget.output_reservation_exceeds_total_token_limit')
            for profile in [config.text_model,config.vision_model]:
                if profile and profile.model_id not in config.model_budget.prices:missing.append('model_budget.prices.'+profile.model_id)
            # A single indivisible request/operation must fit each configured starting scope.
            minimum=nano(config.image_budget.amount_per_operation) if config.image_budget else 0
            for profile in [config.text_model,config.vision_model]:
                if profile and profile.model_id in config.model_budget.prices:
                    cap=profile.provider_options.get('max_tokens',4096)
                    if type(cap) is not int or not 1<=cap<=128000:missing.append('provider_options.max_tokens')
                    else:minimum=max(minimum,price(config.model_budget.per_request_input_tokens,cap,config.model_budget.prices[profile.model_id]))
            for scope in ['run','task','batch']:
                if minimum>nano(getattr(config.model_budget,scope).amount):missing.append('model_budget.'+scope+'.amount')
    profiles=[config.text_model,config.vision_model] if config.text_model else [config]
    options=[profile.provider_options for profile in profiles if profile]+[config.image_options,config.platform_options]
    for values in options:
        if any(k.casefold() in {'token','api_key','authorization','secret','sk','business_sk','api_token','password','cookies','cookie'} for k in values):
            missing.append('credentials_must_use_environment')
    return {'ready':not missing,'execution':config.execution,'missing':sorted(set(missing)),
            'require_learning_review':not v2 or config.learning_only,'target_required':generation,'live_services_verified':False,
            'network_calls':0,'notes':['Offline preflight only. No token values are returned.','Provider quota and actual prices require confirmation; local estimates do not guarantee the provider bill.']}


def production_request(url,config,*,brief='',target=None,product_info=None):
    if config.collection_only:raise AgentError('Use the collection queue for collection-only requests')
    urls=[url] if isinstance(url,str) else url
    if not isinstance(urls,list) or not 1<=len(urls)<=100 or any(not isinstance(u,str) for u in urls):raise AgentError('Provide between one and one hundred product URLs')
    v2=config.production_workflow_version==2
    values=list(urls) if v2 else [canonical_url(u) for u in urls]
    if target and len(values)>1:raise AgentError('Provide each brand target after its learning review when submitting multiple URLs')
    if not v2 and config.execution=='mock' and any(urlsplit(value).scheme!='mock' for value in values):raise AgentError('Offline production demos require an explicit mock:// link; real URLs require a custom configuration')
    if v2:
        frozen=config.platform_adapter=='visual_style_agent.frozen_platform:FrozenPlatform'
        if frozen:
            # An already collected set fixes the count; it must match the manifest exactly.
            from .frozen_platform import FrozenPlatform
            products=len(FrozenPlatform(config.platform_options).products)
            if config.reference_count!=products-1 or products<5:raise AgentError('Frozen distillation must use every collected product (at least five)')
        elif config.reference_count not in (5,6):raise AgentError('v2 requires six or seven products including the seed')
        effective=config.model_dump()
        if 'total_token_limit' not in config.model_fields_set:effective['total_token_limit']=2_000_000
        effective.update(learning_only=not target,require_learning_review=not target,controlled_production=False)
        if registry.for_adapter(config.platform_adapter) and not config.platform_options.get('capture_manifest'):
            effective['collect_full_reference_set']=True
            effective['learning_images']=True
            effective['platform_options'].update(discovery_scope='same_store',discovery_pages=2,discovery_rank='observed_sales')
            if (config.execution=='custom' and config.platform_options.get('source_mode','browser')=='browser'
                and not config.platform_options.get('reference_manifest')):
                effective['reference_count']=REFERENCE_COUNT
                effective['platform_options'].update(REFERENCE_OPTIONS)
                effective['platform_options']['pacing']=BrowserPacing.model_validate(
                    config.platform_options.get('pacing',{})).model_dump()
        if target:
            if not effective['learning_images'] or config.presentation_learning_version!=2 or not config.collection_design_version:
                raise AgentError('v2 image-set production requires full-frame image learning and collection design')
            category=product_info.get('category') if isinstance(product_info,dict) else None
            if not isinstance(category,str) or not category.strip() or any(
                not isinstance(product_info.get(key),list) or not product_info[key] or any(not isinstance(value,str) or not value.strip() for value in product_info[key])
                for key in ('colors','sizes')):
                raise AgentError('Provide target product_info with category, colors and sizes')
            effective.update(image_set_version=1,output_count=1)
            if 'image_calls' not in config.limits.model_fields_set:effective['limits']['image_calls']=45
            brief+='\n用户确认的商品资料：'+canonical(product_info)
        else:
            effective.update(image_set_version=None,image_adapter='mock' if config.execution=='mock' else 'disabled',image_budget=None,image_options={},label_content=[])
            effective['limits']['image_calls']=0
            if effective['learning_optimization']:
                effective['learning_optimization']['budgets']['render']={'tokens':0,'requests':0,'amount':'0'}
        config=AgentConfig.model_validate(effective)
    report=production_preflight(config)
    if not report['ready']:raise AgentError('Production configuration is incomplete: '+', '.join(report['missing']))
    effective=config if v2 else AgentConfig.model_validate(config.model_dump() | {'require_learning_review':True})
    items=values
    if target:items.append({'kind':'image','role':'target','value':target})
    return {'items':items,'config':effective.model_dump(),'mode':'product_art','brief':brief}
