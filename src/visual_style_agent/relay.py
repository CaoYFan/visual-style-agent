from __future__ import annotations

import re

from .domain import AgentError


def validated_usage(value):
    """Store a bounded usage receipt, never provider messages or credentials."""
    if not isinstance(value,dict):raise AgentError("Invalid relay usage receipt")
    allowed={"request_id","model","prompt_tokens","completion_tokens","total_tokens","cached_tokens","reasoning_tokens","cost","billing_unit"}
    if set(value)-allowed:raise AgentError("Unknown relay usage fields")
    for field in ("prompt_tokens","completion_tokens","total_tokens","cached_tokens","reasoning_tokens"):
        if field in value and (type(value[field]) is not int or not 0<=value[field]<=1_000_000_000):
            raise AgentError("Invalid relay token count")
    for field in ("request_id","model","billing_unit"):
        if field in value and (not isinstance(value[field],str) or len(value[field])>200):raise AgentError("Invalid relay usage identity")
    if value.get('cached_tokens',0)>value.get('prompt_tokens',1_000_000_000) or value.get('reasoning_tokens',0)>value.get('completion_tokens',1_000_000_000):raise AgentError('Invalid relay token subtotals')
    if all(k in value for k in ['prompt_tokens','completion_tokens','total_tokens']) and value['total_tokens']!=value['prompt_tokens']+value['completion_tokens']:raise AgentError('Invalid relay total tokens')
    if "cost" in value and (not isinstance(value["cost"],str) or not re.fullmatch(r"[0-9]{1,18}(?:\.[0-9]{1,18})?",value["cost"])):
        raise AgentError("Invalid relay cost receipt")
    return dict(value)
