import json
import socket
import subprocess
import threading
import time
from pathlib import Path

import pytest

from visual_style_agent.domain import AgentError
from visual_style_agent.links import Ingress, LinkWorker, isolated_probe, probe_url, public_addresses
from visual_style_agent.scheduler import Scheduler
from visual_style_agent.storage import canonical
from visual_style_agent.worker import Worker


@pytest.fixture
def queue(tmp_path):
    scheduler=Scheduler(tmp_path/"data")
    yield scheduler
    scheduler.close()


def link_item(url="https://store.example/product/1",**kwargs):
    return {"value":url,"brand":{"namespace":"web","name":"Alpha"},"category":"shoes",**kwargs}


def html_page(brand="Alpha",category="shoes"):
    data={"@context":"https://schema.org","@type":"Product","brand":{"name":brand},"category":category,"sku":"one"}
    return ("<html><title>Product</title><script type='application/ld+json'>"+json.dumps(data)+"</script></html>").encode()


def test_no_product_run_before_validation_and_worker_gate(queue):
    ident=Ingress(queue.store).submit({"items":[link_item()]},"links")
    assert queue.batch(ident)["runs"]==[]
    assert queue.claim() is None
    worker=LinkWorker(queue.store.root,lambda url:probe_url(url,lambda u:(200,{"content-type":"text/html"},html_page())))
    try:assert worker.once()["status"]=="valid"
    finally:worker.close()
    assert len(queue.batch(ident)["runs"])==1
    assert queue.batch(ident)["items"][0]["status"]=="grouped"


def test_collection_preflight_reuses_session_and_preserves_fifo_through_pause(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from visual_style_agent import browser_session, links
    from visual_style_agent.service import Service
    from visual_style_agent.storage import write_json
    from visual_style_agent.workbench_data import WorkbenchView

    monkeypatch.setenv('VSA_TMALL_LIVE_ENABLED','1')
    monkeypatch.setenv('VSA_TMALL_PROFILE',str(tmp_path/'profile'))
    monkeypatch.setenv('VSA_TMALL_ACCOUNT','fifo')
    root=tmp_path/'data'
    urls=[f'https://detail.tmall.com/item.htm?id={ident}' for ident in (123,456)]
    entered=threading.Event()
    finish=threading.Event()
    probed=[]
    authenticated=False
    monkeypatch.setattr(browser_session,'session_status',lambda options:{'status':'authenticated' if authenticated else 'not_initialized',
        'verification_required':not authenticated})

    def probe(url,options):
        assert options['collection_auth_check']
        probed.append(url)
        if len(probed)==1:
            entered.set()
            assert finish.wait(5)
            write_json(browser_session.account_store(options)/'risk.json',{'status':'paused',
                'reason':'platform_restricted','verification_url':url})
            return {'status':'needs_input','reason':'platform_restricted','identity':{}}
        return {'status':'valid','reason':'tmall_product_evidence','identity':{
            'brand':{'namespace':'tmall','name':'实采验证'},'category':'鞋履','product_id':url.split('=')[-1]}}

    monkeypatch.setattr(links,'isolated_probe',probe)
    service=Service(root)
    worker=LinkWorker(root,probe)
    try:
        for index,url in enumerate(urls):
            assert service.write('/v1/workbench/collections',{'url':url},f'fifo-{index}')[0]==202

        def first_check():
            first=LinkWorker(root,probe)
            try:return first.once()
            finally:first.close()

        with ThreadPoolExecutor(max_workers=1) as executor:
            result=executor.submit(first_check)
            try:
                assert entered.wait(5)
                assert worker.once() is None and probed==urls[:1]
                assert [row['checking'] for row in WorkbenchView(service).overview()['pending']]==[True,False]
            finally:finish.set()
            blocked=result.result(timeout=5)
        assert blocked['reason']=='platform_restricted'
        assert worker.once() is None and probed==urls[:1]
        assert all(row['reason']=='platform_restricted' and not row['manual_verification']
            for row in WorkbenchView(service).overview()['pending'])
        assert service.scheduler.claim() is None
        assert service.store.db.execute('SELECT COUNT(*) FROM resource_pauses').fetchone()[0]==1

        options={'account_id':'fifo','session_directory':str(root/'platform-sessions'),
            'profile_directory':str(tmp_path/'profile')}
        write_json(browser_session.account_store(options)/'risk.json',{'status':'active','access_verified':True,
            'verification_url':urls[0]})
        authenticated=True
        worker.next_session_check=0
        assert worker.once()['status']=='valid' and probed==[urls[0],urls[0]]
        assert worker.once() is None
        run=service.scheduler.claim()
        assert run['snapshot']['items'][0]['value']==urls[0]
        assert worker.once() is None
        service.scheduler.finish(run['id'],run['owner'],run['token'],{'status':'completed'})
        assert worker.once()['status']=='valid' and probed==[urls[0],urls[0],urls[1]]
    finally:
        worker.close()
        service.close()


@pytest.mark.parametrize("status,verdict",[(404,"invalid"),(410,"invalid"),(401,"needs_input"),(403,"needs_input"),(429,"needs_input"),(500,"error"),(503,"error")])
def test_http_failure_classes_are_distinct(status,verdict):
    result=probe_url("https://public.example/item",lambda u:(status,{"content-type":"text/html"},b""))
    assert result["status"]==verdict


@pytest.mark.parametrize("url",["file:///etc/passwd","javascript:alert(1)","https://user:password@example.org/p","http://localhost/p","https://shop.invalid/p"])
def test_unsafe_or_reserved_links_are_rejected_without_fetch(url):
    def forbidden(url):raise AssertionError("Should not fetch")
    assert probe_url(url,forbidden)["status"]=="invalid"


@pytest.mark.parametrize("address",["127.0.0.1","10.0.0.1","169.254.169.254","::1","fc00::1","::ffff:127.0.0.1"])
def test_dns_private_and_mapped_addresses_blocked(monkeypatch,address):
    monkeypatch.setattr(socket,"getaddrinfo",lambda *args,**kwargs:[(socket.AF_INET,socket.SOCK_STREAM,6,"",(address,80))])
    with pytest.raises(AgentError,match="addresses are not allowed"):public_addresses("store.example",80)


def test_redirect_destination_is_checked_again(monkeypatch):
    monkeypatch.setattr(socket,"getaddrinfo",lambda *args,**kwargs:[(socket.AF_INET,socket.SOCK_STREAM,6,"",("127.0.0.1",80))])
    from visual_style_agent.links import fetch_page
    calls=[]
    def redirect(url):
        calls.append(url)
        if len(calls)==1:return 302,{"location":"http://127.0.0.1/private"},b""
        return fetch_page(url)
    result=probe_url("https://public.example/item",redirect)
    assert result["status"]=="invalid" and len(calls)==2


def test_redirect_loop_and_forbidden_scheme():
    assert probe_url("https://public.example/item",lambda u:(302,{"location":u},b""))["status"]=="invalid"
    assert probe_url("https://public.example/item",lambda u:(302,{"location":"file:///secret"},b""))["status"]=="invalid"


def test_accessible_page_does_not_invent_brand_identity(queue):
    ident=Ingress(queue.store).submit({"items":["https://public.example/p"]})
    worker=LinkWorker(queue.store.root,lambda url:probe_url(url,lambda u:(200,{"content-type":"text/html"},b"<title>Catalog</title>")))
    try:worker.once()
    finally:worker.close()
    assert queue.batch(ident)["items"][0]["status"]=="needs_identity" and queue.batch(ident)["runs"]==[]
    Ingress(queue.store).identify(queue.batch(ident)["items"][0]["id"],{"brand":{"name":"Alpha"},"category":"shoes"})
    assert len(queue.batch(ident)["runs"])==1


def test_login_page_and_binary_content_are_not_product_success():
    assert probe_url("https://public.example/p",lambda u:(200,{"content-type":"text/html"},b"<title>Verify you are human</title>"))["status"]=="needs_input"
    assert probe_url("https://public.example/p",lambda u:(200,{"content-type":"image/png"},b"PNG"))["status"]=="needs_input"


def test_jsonld_product_extracts_identity(queue):
    ident=Ingress(queue.store).submit({"items":["https://public.example/p"]})
    worker=LinkWorker(queue.store.root,lambda url:probe_url(url,lambda u:(200,{"content-type":"text/html"},html_page())))
    try:worker.once()
    finally:worker.close()
    item=queue.batch(ident)["items"][0]
    assert item["status"]=="grouped" and item["data"]["brand"]["name"]=="Alpha"
    assert any(e["source"]=="page_jsonld" for e in item["evidence"])


@pytest.mark.parametrize("brand,category,reason",[("Beta","shoes","brand_mismatch"),("Alpha","bags","category_mismatch")])
def test_page_identity_conflicts_do_not_queue(queue,brand,category,reason):
    ident=Ingress(queue.store).submit({"items":[link_item()]})
    worker=LinkWorker(queue.store.root,lambda url:probe_url(url,lambda u:(200,{"content-type":"text/html"},html_page(brand,category))))
    try:assert worker.once()["reason"]==reason
    finally:worker.close()
    assert not queue.batch(ident)["runs"]


def test_invalid_link_cannot_bypass_validation_by_supplying_brand(queue):
    ident=Ingress(queue.store).submit({"items":[link_item()]})
    item=queue.batch(ident)["items"][0]
    with pytest.raises(AgentError,match="must succeed"):
        Ingress(queue.store).identify(item["id"],{"brand":{"name":"Alpha"},"category":"shoes"})
    assert queue.batch(ident)["runs"]==[]


def test_validator_process_has_hard_timeout(monkeypatch):
    def timeout(*args,**kwargs):raise subprocess.TimeoutExpired(args[0],6)
    monkeypatch.setattr(subprocess,"run",timeout)
    result=isolated_probe("https://public.example/p")
    assert result["status"]=="error" and result["reason"]=="validation_timeout"


def test_stale_validation_owner_cannot_group_replaced_link(queue):
    ident=Ingress(queue.store).submit({"items":[link_item()]})
    item=queue.batch(ident)["items"][0]
    def replaced(url):
        Ingress(queue.store).replace(item["id"],{"value":"mock://catalog/Alpha/shoes/new"})
        return {"status":"valid","reason":"old_result","identity":{}}
    worker=LinkWorker(queue.store.root,replaced)
    try:assert worker.once() is None
    finally:worker.close()
    assert queue.batch(ident)["runs"]==[]
    worker=LinkWorker(queue.store.root)
    try:worker.drain(mock_only=True)
    finally:worker.close()
    assert len(queue.batch(ident)["runs"])==1


def test_retry_reclaims_expired_validation_and_bad_item_does_not_block_others(queue):
    ident=Ingress(queue.store).submit({"items":[link_item(),"mock://catalog/B/shoes/two"]})
    with queue.store.db:queue.store.db.execute("UPDATE link_checks SET status='running',owner='dead',lease_until=0,token=1")
    worker=LinkWorker(queue.store.root,lambda u:{"status":"error","reason":"timeout","identity":{}} if u.startswith("https") else probe_url(u))
    try:worker.drain()
    finally:worker.close()
    assert len(queue.batch(ident)["runs"])==1
    item=queue.batch(ident)["items"][0]
    Ingress(queue.store).retry(item["id"])
    worker=LinkWorker(queue.store.root,lambda u:{"status":"valid","reason":"reachable","identity":{}})
    try:worker.drain()
    finally:worker.close()
    assert len(queue.batch(ident)["runs"])==2


def test_target_and_brief_wait_for_valid_reference_and_join_same_run(queue):
    from visual_style_agent.adapters import MockPlatform
    image=MockPlatform(queue.store.root/"sources").collect("target")["asset"]
    hint={"namespace":"mock","id":"a","name":"A"}
    ident=Ingress(queue.store).submit({"items":[{"kind":"image","role":"target","value":image,"brand":hint,"category":"shoes"},
        {"kind":"text","value":"Use soft light","brand":hint,"category":"shoes"},"mock://catalog/A/shoes/one"]})
    assert queue.batch(ident)["runs"]==[]
    worker=LinkWorker(queue.store.root)
    try:worker.drain(mock_only=True)
    finally:worker.close()
    batch=queue.batch(ident)
    assert len(batch["runs"])==1 and all(i["status"]=="grouped" for i in batch["items"])
    worker=Worker(queue.store.root)
    try:result=worker.once()
    finally:worker.close()
    assert result["status"]=="waiting_confirmation"


def test_identity_action_cannot_swap_in_an_unvalidated_url(queue):
    ident=Ingress(queue.store).submit({"items":["https://public.example/original"]})
    worker=LinkWorker(queue.store.root,lambda u:{"status":"valid","reason":"reachable","identity":{}})
    try:worker.drain()
    finally:worker.close()
    item=queue.batch(ident)["items"][0]
    with pytest.raises(AgentError,match="cannot replace"):
        Ingress(queue.store).identify(item["id"],{"value":"http://127.0.0.1/private","brand":{"name":"A"},"category":"shoes"})
    assert not queue.batch(ident)["runs"]


def test_network_connection_pins_verified_ip_and_preserves_host(monkeypatch):
    from visual_style_agent.links import fetch_page
    import http.client
    observed={}
    class Response:
        status=200
        def getheaders(self):return [("Content-Type","text/html")]
        def read(self,limit):return b"<title>Product</title>"
    class Connection:
        def __init__(self,host,port,timeout):observed.update(host=host,port=port,timeout=timeout)
        def request(self,method,path,headers):observed.update(headers=headers,path=path)
        def getresponse(self):return Response()
        def close(self):pass
    monkeypatch.setattr(http.client,"HTTPConnection",Connection)
    result=fetch_page("http://public.example/product",resolver=lambda h,p:["93.184.216.34"])
    assert result[0]==200 and observed["host"]=="93.184.216.34" and observed["headers"]["Host"]=="public.example"


def test_https_uses_original_hostname_for_tls_verification(monkeypatch):
    from visual_style_agent.links import PinnedHTTPS
    import ssl
    observed={}
    def connect(address,timeout):observed["address"]=address;return object()
    monkeypatch.setattr(socket,"create_connection",connect)
    connection=PinnedHTTPS("public.example","93.184.216.34",443)
    assert connection._context.verify_mode==ssl.CERT_REQUIRED
    class Context:
        def wrap_socket(self,sock,server_hostname):observed["sni"]=server_hostname;return object()
    connection._context=Context();connection.connect()
    assert observed=={"address":("93.184.216.34",443),"sni":"public.example"}


@pytest.mark.parametrize('standalone_pause',[False,True])
def test_platform_restriction_gates_new_links_before_probe_without_blocking_other_accounts(queue,monkeypatch,standalone_pause):
    from visual_style_agent import links
    from visual_style_agent.browser_session import account_store
    from visual_style_agent.service import Service
    from visual_style_agent.storage import write_json
    calls=[]
    def probe(url,options=None):
        calls.append((url,options['account_id']))
        return {'status':'needs_input','reason':'platform_restricted' if options['account_id']=='shared' else 'needs_evidence','identity':{}}
    monkeypatch.setattr(links,'isolated_probe',probe)
    def add(key,account):
        return Ingress(queue.store).submit({'items':[{'value':'https://detail.tmall.com/item.htm?id=100'}],
            'config':{'execution':'custom','provider_module':'/unused-offline-provider.mjs','image_adapter':'builtins:dict',
                'platform_adapter':'visual_style_agent.tmall:TmallPlatform','platform_options':{'account_id':account}}},key)
    first=add('restricted-first','shared');second=add('restricted-second','shared');other=add('other-account','other')
    reason='platform_detail_missing' if standalone_pause else 'platform_restricted'
    if standalone_pause:
        path=account_store({'account_id':'shared','session_directory':str(queue.store.root/'platform-sessions')})/'risk.json'
        write_json(path,{'status':'paused','reason':reason})
    worker=LinkWorker(queue.store.root,probe)
    try:
        assert worker.once()['reason']==reason
        assert worker.once()['reason']==reason
        assert worker.once()['reason']=='needs_evidence'
        assert worker.once() is None
    finally:worker.close()
    assert [account for _,account in calls]==(['other'] if standalone_pause else ['shared','other'])
    assert not queue.batch(first)['runs'] and not queue.batch(second)['runs'] and not queue.batch(other)['runs']
    service=Service(queue.store.root)
    try:
        restricted=[r for r in service.pending() if r['batch_id'] in {first,second}]
        assert len(restricted)==2 and all(r['actions']==[] for r in restricted)
    finally:service.close()
    # A restarted link worker also respects the durable account pause.
    before_restart=len(calls)
    add('restricted-after-restart','shared');worker=LinkWorker(queue.store.root,probe)
    try:assert worker.once()['reason']==reason
    finally:worker.close()
    assert len(calls)==before_restart
