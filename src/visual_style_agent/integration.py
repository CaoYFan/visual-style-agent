from __future__ import annotations

import os
import re
from pathlib import Path
from urllib.parse import urlsplit

from pydantic import Field

from .domain import AgentError, StrictModel
from .intake import canonical_url


class PlatformPreparation(StrictModel):
    name: str = ""
    site_url: str = ""
    brand: str = ""
    category: str = ""
    access_mode: str = ""
    product_urls: list[str] = Field(default_factory=list)
    account_id: str = ""
    credential_env: str = ""


class ModelPreparation(StrictModel):
    service: str = ""
    api_docs_url: str = ""
    base_url: str = ""
    api_type: str = ""
    model_id: str = ""
    api_key_env: str = ""


class AcceptancePreparation(StrictModel):
    target_url: str = ""
    target_image: str = ""
    currency: str = "CNY"
    budget_amount: float | None = Field(default=None,gt=0,allow_inf_nan=False)
    max_model_requests: int = Field(default=100,ge=1,le=10000)
    max_image_calls: int = Field(default=1,ge=1,le=100)
    allow_remote_assets: bool | None = None
    live_test_authorized: bool = False


class IntegrationPreparation(StrictModel):
    schema_version: int = Field(default=1,ge=1,le=1)
    platform: PlatformPreparation = Field(default_factory=PlatformPreparation)
    vision: ModelPreparation = Field(default_factory=ModelPreparation)
    images: ModelPreparation = Field(default_factory=ModelPreparation)
    acceptance: AcceptancePreparation = Field(default_factory=AcceptancePreparation)


def preparation_report(preparation: IntegrationPreparation, environ=None):
    """Offline checklist only: no DNS, plugin import, credential output or paid request."""
    environ=os.environ if environ is None else environ
    missing=[];invalid=[];credentials=[]

    def required(field, value):
        if not value.strip():missing.append(field);return False
        return True

    def url(field,value,base=False):
        if not required(field,value):return None
        try:
            parsed=urlsplit(value)
            canonical=canonical_url(value)
            parsed.port
            if parsed.scheme not in {"http","https"} or (base and (parsed.query or parsed.fragment)):raise ValueError()
            return canonical
        except (ValueError,AgentError):invalid.append(field)
        return None

    def credential(field, name, optional=False):
        if optional and not name:return
        if not required(field,name):return
        if not re.fullmatch(r"[A-Z_][A-Z0-9_]{0,127}",name):invalid.append(field);return
        present=bool(environ.get(name," ").strip())
        credentials.append({"field":field,"env":name,"present":present})
        if not present:missing.append(field+".value")

    platform=preparation.platform
    for field in ("name","brand","category"):required("platform."+field,getattr(platform,field))
    url("platform.site_url",platform.site_url)
    if platform.access_mode not in {"public_http","browser_session","official_api"}:
        (missing if not platform.access_mode else invalid).append("platform.access_mode")
    if platform.access_mode=="browser_session":required("platform.account_id",platform.account_id)
    credential("platform.credential_env",platform.credential_env,optional=platform.access_mode!="official_api")
    canonical=[]
    if len(platform.product_urls)<6:missing.append("platform.product_urls (six distinct products)")
    for index,value in enumerate(platform.product_urls):
        resolved=url(f"platform.product_urls[{index}]",value)
        if resolved:canonical.append(resolved)
    if len(canonical)!=len(set(canonical)):invalid.append("platform.product_urls (duplicate URLs)")
    for label,model in (("vision",preparation.vision),("images",preparation.images)):
        for field in ("service","api_type","model_id"):required(label+"."+field,getattr(model,field))
        url(label+".api_docs_url",model.api_docs_url)
        url(label+".base_url",model.base_url,base=True)
        credential(label+".api_key_env",model.api_key_env)
    acceptance=preparation.acceptance
    target=url("acceptance.target_url",acceptance.target_url) if acceptance.target_url.strip() else None
    if target and target in canonical:invalid.append("acceptance.target_url (learning product cannot be the target)")
    if required("acceptance.target_image",acceptance.target_image):
        if not Path(acceptance.target_image).expanduser().is_file():missing.append("acceptance.target_image.file")
    required("acceptance.currency",acceptance.currency)
    if acceptance.budget_amount is None:missing.append("acceptance.budget_amount")
    if acceptance.allow_remote_assets is None:missing.append("acceptance.allow_remote_assets")
    return {"preparation_complete":not missing and not invalid,"missing":missing,"invalid":invalid,
            "credentials":credentials,"live_test_authorized":acceptance.live_test_authorized,
            "live_services_verified":False,
            "notes":["This checks preparation only; adapters and live acceptance are separate steps.",
                     "Distinct URLs do not prove distinct products or verified brand/category.",
                     "budget_amount is a planning value, not an enforced monetary ceiling.",
                     "No network, DNS, plugin loading or model/image calls were performed."]}
