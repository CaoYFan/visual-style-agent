from __future__ import annotations

import http.client
from urllib.parse import quote, urljoin, urlsplit

from .domain import AgentError


def https_url(value):
    parts=urlsplit(value)
    if parts.scheme!="https" or not parts.hostname or parts.username or parts.password or parts.fragment or parts.port not in {None,443}:
        raise AgentError("Expected a credential-free HTTPS asset URL")
    return value


def request(url, method="GET", body=None, headers=None, limit=4_000_000, timeout=10):
    from .links import PinnedHTTPS, public_addresses
    parts=urlsplit(https_url(url))
    connection=PinnedHTTPS(parts.hostname,public_addresses(parts.hostname,443)[0],443)
    connection.timeout=timeout
    path=quote(parts.path or "/",safe="/%:@!$&'()*+,;=-._~")
    if parts.query:path+="?"+quote(parts.query,safe="=&%:/?@!$'()*+,;~-._")
    try:
        connection.request(method,path,body,headers={"Host":parts.netloc,"Accept-Encoding":"identity",**(headers or {})})
        response=connection.getresponse()
        fields={k.lower():v for k,v in response.getheaders()}
        if int(fields.get("content-length","0"))>limit:raise AgentError("HTTP response exceeds the size limit")
        data=response.read(limit+1)
        if len(data)>limit:raise AgentError("HTTP response exceeds the size limit")
        return response.status,fields,data
    except (OSError,http.client.HTTPException,ValueError) as error:
        raise AgentError("HTTP transport failed") from error
    finally:connection.close()


def download(url, limit=25_000_000):
    """Public media only: no credentials/cookies, each redirect revalidates DNS/IP."""
    for _ in range(4):
        status,headers,data=request(url,limit=limit)
        if status in {301,302,303,307,308}:
            url=https_url(urljoin(url,headers.get("location","")));continue
        if status!=200:raise AgentError("Asset download failed")
        return data
    raise AgentError("Too many asset redirects")
