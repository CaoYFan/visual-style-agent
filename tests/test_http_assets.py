import json
import socket
from types import SimpleNamespace

import pytest

from visual_style_agent import http_assets, links
from visual_style_agent.domain import AgentError
from visual_style_agent.relay_images import RelayClient


@pytest.mark.parametrize("url",["http://media.example/a.png","https://user:secret@media.example/a.png","https://media.example:8443/a.png","https://media.example/a.png#fragment"])
def test_media_rejects_unapproved_addresses_before_dns(monkeypatch,url):
    monkeypatch.setattr(socket,"getaddrinfo",lambda *a,**k:pytest.fail("Invalid asset URL must not reach DNS"))
    with pytest.raises(AgentError):http_assets.download(url)


def test_download_rechecks_dns_after_public_redirect_and_rejects_private_ip(monkeypatch):
    hosts=[]
    def addresses(host,*args,**kwargs):
        hosts.append(host)
        return [(socket.AF_INET,socket.SOCK_STREAM,6,"",("93.184.216.34" if host=="media.example" else "127.0.0.1",443))]
    monkeypatch.setattr(socket,"getaddrinfo",addresses)
    class Connection:
        def __init__(self,host,address,port):assert host=="media.example" and address=="93.184.216.34"
        def request(self,*args,**kwargs):pass
        def getresponse(self):return SimpleNamespace(status=302,getheaders=lambda:[("Location","https://private.example/a.png")],read=lambda limit:b"")
        def close(self):pass
    monkeypatch.setattr(links,"PinnedHTTPS",Connection)
    with pytest.raises(AgentError):http_assets.download("https://media.example/a.png")
    assert hosts==["media.example","private.example"]


@pytest.mark.parametrize("declared,actual",[("100",b"small"),("0",b"too many bytes")])
def test_response_limits_and_connection_cleanup(monkeypatch,declared,actual):
    closed=[]
    monkeypatch.setattr(links,"public_addresses",lambda *a:["93.184.216.34"])
    class Connection:
        def __init__(self,*a):pass
        def request(self,*args,**kwargs):pass
        def getresponse(self):return SimpleNamespace(status=200,getheaders=lambda:[("Content-Length",declared)],read=lambda limit:actual[:limit])
        def close(self):closed.append(True)
    monkeypatch.setattr(links,"PinnedHTTPS",Connection)
    with pytest.raises(AgentError,match="size limit"):http_assets.request("https://media.example/a",limit=5)
    assert closed==[True]


def test_relay_bearer_is_never_forwarded_to_media_downloads(monkeypatch):
    monkeypatch.setenv("VSA_RELAY_LIVE_ENABLED","1");monkeypatch.setenv("VSA_RELAY_API_KEY","fixture-secret")
    calls=[]
    def request(url,method="GET",body=None,headers=None,**options):
        calls.append((url,headers))
        return (200,{"content-type":"application/json"},json.dumps({"id":"img_fixture"}).encode()) if "/v1/" in url else (200,{},b"fixture")
    monkeypatch.setattr(http_assets,"request",request)
    monkeypatch.setattr(RelayClient,'request',lambda self,path,method,body,headers:request('https://relay-station.czyfwpla.cn/v1'+path,method,body,headers))
    client=RelayClient();client.send("GET","/images/generations/img_fixture");client.download("https://media.example/result.png")
    assert calls[0][1]["Authorization"]=="Bearer fixture-secret" and calls[1][1] is None


def test_fixed_relay_transport_verifies_tls_origin_does_not_follow_redirects_and_closes(monkeypatch):
    import http.client
    seen=[]
    class Connection:
        def __init__(self,host,timeout):assert host=='relay-station.czyfwpla.cn' and timeout==60
        def request(self,method,path,body,headers):seen.append((method,path,headers))
        def getresponse(self):return SimpleNamespace(status=302,getheaders=lambda:[('Location','http://127.0.0.1/private')],read=lambda limit:b'')
        def close(self):seen.append('closed')
    monkeypatch.setattr(http.client,'HTTPSConnection',Connection)
    monkeypatch.setenv('VSA_RELAY_LIVE_ENABLED','1');monkeypatch.setenv('VSA_RELAY_API_KEY','fixture-secret')
    from visual_style_agent.relay_images import RelayHTTPError
    with pytest.raises(RelayHTTPError):RelayClient().send('GET','/images/generations/img_fixture')
    assert seen[0][1]=='/v1/images/generations/img_fixture' and seen[-1]=='closed'
    with pytest.raises(AgentError,match='endpoint'):RelayClient().send('GET','https://other.example/private')
    assert len(seen)==2


def test_fixed_cdn_download_uses_no_credentials_and_private_redirect_still_fails(monkeypatch):
    import http.client
    seen=[];redirect=[False]
    class Connection:
        def __init__(self,host,timeout):assert host=='static.yingchukeji.com'
        def request(self,method,path,headers):seen.append(headers)
        def getresponse(self):return SimpleNamespace(status=302 if redirect[0] else 200,
            getheaders=lambda:[('Location','https://127.0.0.1/private')] if redirect[0] else [],read=lambda limit:b'fixture-image')
        def close(self):pass
    monkeypatch.setattr(http.client,'HTTPSConnection',Connection)
    monkeypatch.setenv('VSA_RELAY_LIVE_ENABLED','1');monkeypatch.setenv('VSA_RELAY_API_KEY','fixture-secret')
    assert RelayClient().download('https://static.yingchukeji.com/fixture.png')==b'fixture-image'
    assert seen==[{'Accept-Encoding':'identity'}]
    redirect[0]=True
    monkeypatch.setattr(socket,'getaddrinfo',lambda *a,**k:[(socket.AF_INET,socket.SOCK_STREAM,6,'',('127.0.0.1',443))])
    with pytest.raises(AgentError,match='addresses are not allowed'):RelayClient().download('https://static.yingchukeji.com/fixture.png')
