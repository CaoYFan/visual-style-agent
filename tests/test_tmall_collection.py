import json
import socket
import subprocess
from pathlib import Path

import pytest

from visual_style_agent.adapters import MockPlatform
from visual_style_agent.domain import AgentError, NeedsInput, ProductUnavailable
from visual_style_agent.links import Ingress, LinkWorker, isolated_probe
from visual_style_agent.scheduler import Scheduler
from visual_style_agent.tmall import TmallPlatform, product_page
from visual_style_agent.storage import single_task_lock


def make_capture(root,count=6):
    root.mkdir(parents=True,exist_ok=True);pages=[]
    for i in range(count):
        ident=str(100+i);url="https://detail.tmall.com/item.htm?id="+ident
        asset=MockPlatform(root/"originals").collect("fixture-"+ident)["asset"]
        image="https://media.example/"+ident+".png"
        value={"@type":"Product","productID":ident,"brand":{"name":"Alpha"},"category":"shoes","image":{"contentUrl":image}}
        page=root/(ident+".html");page.write_text("<title>Offline fixture product</title><script type='application/ld+json'>"+json.dumps(value)+"</script>")
        pages.append({"url":url,"html_file":page.name,"asset_files":{image:str(Path(asset).relative_to(root))}})
    manifest=root/"capture.json";manifest.write_text(json.dumps({"pages":pages,"is_mock":False}))
    return manifest,pages


def test_capture_collects_six_distinct_images_and_preserves_source_receipts(tmp_path,monkeypatch):
    monkeypatch.setattr(socket,"getaddrinfo",lambda *a,**k:pytest.fail("Capture must not access DNS"))
    manifest,pages=make_capture(tmp_path/"capture")
    adapter=TmallPlatform({"capture_manifest":str(manifest),"seed_url":pages[0]["url"],"asset_directory":str(tmp_path/"assets")})
    seed=adapter.collect("seed");references=adapter.discover(seed)
    assert seed["brand"]=="Alpha" and seed["category"]=="shoes" and len(references)==5
    outputs=[seed]+[adapter.collect(p["id"]) for p in references]
    assert len({p["sha256"] for p in outputs})==6
    proof=json.loads((tmp_path/"assets/100.source.json").read_text())
    assert proof["product_id"]=="100" and proof["source"]=="capture" and proof["original_sha256"]
    assert "image_url" not in proof


def test_input_validation_uses_same_capture_before_queueing(tmp_path):
    manifest,pages=make_capture(tmp_path/"capture",1)
    queue=Scheduler(tmp_path/"data")
    try:
        config={"execution":"custom","provider_module":"/unused-offline-provider.mjs","image_adapter":"builtins:dict",
            "platform_adapter":"visual_style_agent.tmall:TmallPlatform","platform_options":{"capture_manifest":str(manifest)}}
        batch=Ingress(queue.store).submit({"items":[pages[0]["url"]],"config":config})
        assert not queue.batch(batch)["runs"]
        worker=LinkWorker(queue.store.root)
        try:assert worker.once()["status"]=="valid"
        finally:worker.close()
        item=queue.batch(batch)["items"][0]
        assert item["status"]=="grouped" and item["data"]["brand"]["namespace"]=="tmall"
        assert len(queue.batch(batch)["runs"])==1
    finally:queue.close()


@pytest.mark.parametrize("fault",["wrong_id","missing_brand","missing_category","missing_image","login","shell"])
def test_missing_or_wrong_product_evidence_never_looks_like_collection_success(tmp_path,fault):
    url="https://detail.tmall.com/item.htm?id=100"
    value={"@type":"Product","productID":"100","brand":"Alpha","category":"shoes","image":"https://media.example/a.png"}
    if fault=="wrong_id":value["productID"]="101"
    elif fault.startswith("missing_"):value.pop(fault.removeprefix("missing_"))
    body="<title>登录</title>" if fault=="login" else "<title>Shell</title>" if fault=="shell" else "<script type='application/ld+json'>"+json.dumps(value)+"</script>"
    with pytest.raises(NeedsInput) as error:product_page(url,body)
    assert error.value.reason==("login" if fault=="login" else "needs_evidence")


def test_capture_paths_cannot_escape_the_capture_directory(tmp_path):
    manifest,pages=make_capture(tmp_path/"capture",1)
    pages[0]["html_file"]="../outside.html"
    manifest.write_text(json.dumps({"pages":pages}))
    adapter=TmallPlatform({"capture_manifest":str(manifest)})
    assert adapter.validate_url(pages[0]["url"])["status"]=="error"


def test_live_collection_is_disabled_without_any_network(tmp_path,monkeypatch):
    monkeypatch.delenv("VSA_TMALL_LIVE_ENABLED",raising=False)
    monkeypatch.setattr(socket,"getaddrinfo",lambda *a,**k:pytest.fail("Live gate must precede DNS"))
    adapter=TmallPlatform({"seed_url":"https://detail.tmall.com/item.htm?id=100"})
    assert adapter.validate_url(adapter.options["seed_url"])["reason"]=="provider_disabled"
    with pytest.raises(NeedsInput):adapter.collect("seed")


def test_unavailable_capture_and_broken_original_do_not_fake_products(tmp_path):
    manifest,pages=make_capture(tmp_path/"capture",1)
    adapter=TmallPlatform({"capture_manifest":str(manifest),"seed_url":pages[0]["url"],"asset_directory":str(tmp_path/"assets")})
    with pytest.raises(ProductUnavailable):adapter.collect("not-registered")
    original=adapter._file(next(iter(pages[0]["asset_files"].values())))
    original.write_text("not an image")
    with pytest.raises(ProductUnavailable):adapter.collect("seed")


def test_account_login_is_paused_before_production_queue(tmp_path,monkeypatch):
    manifest,pages=make_capture(tmp_path/"capture",1)
    (manifest.parent/pages[0]["html_file"]).write_text("<title>安全验证</title>")
    queue=Scheduler(tmp_path/"data")
    try:
        config={"execution":"custom","provider_module":"/unused","image_adapter":"builtins:dict","platform_adapter":"visual_style_agent.tmall:TmallPlatform",
            "platform_options":{"capture_manifest":str(manifest),"account_id":"fixture-account"}}
        batch=Ingress(queue.store).submit({"items":[pages[0]["url"]],"config":config})
        worker=LinkWorker(queue.store.root)
        try:assert worker.once()["reason"]=="login"
        finally:worker.close()
        assert not queue.batch(batch)["runs"]
        assert queue.store.db.execute("SELECT reason FROM resource_pauses WHERE resource='account:fixture-account'").fetchone()[0]=="login"
    finally:queue.close()


@pytest.mark.parametrize("declared,claimed",[("100","101"),("101","100")])
def test_conflicting_page_product_ids_do_not_pass_validation(declared,claimed):
    body={"@type":"Product","productID":declared,"url":"https://detail.tmall.com/item.htm?id="+claimed,
        "brand":"Alpha","category":"shoes","image":"https://media.example/a.png"}
    with pytest.raises(NeedsInput):product_page("https://detail.tmall.com/item.htm?id=100","<script type='application/ld+json'>"+json.dumps(body)+"</script>")


def browser_adapter(tmp_path):
    return TmallPlatform({"source_mode":"browser","account_id":"fixture-account","session_directory":str(tmp_path/"sessions")})


def test_browser_capture_uses_owned_background_session_and_readonly_extraction(tmp_path,monkeypatch):
    from test_playwright_collection import install_browser,snapshot
    from visual_style_agent.tmall_browser import SNAPSHOT_JS
    monkeypatch.setenv("VSA_TMALL_LIVE_ENABLED","1")
    calls=install_browser(monkeypatch,tmp_path)
    result=browser_adapter(tmp_path).validate_url("https://detail.tmall.com/item.htm?id=100")
    assert result["status"]=="valid" and result["identity"]["product_id"]=="100"
    assert calls==["open","navigate","ready","read","save","close"]
    assert "querySelectorAll" in SNAPSHOT_JS and "fetch(" not in SNAPSHOT_JS


@pytest.mark.parametrize("fault,reason",[("redirect","login"),("timeout","platform_timeout"),("shell","needs_evidence")])
def test_browser_incomplete_capture_yields_and_closes_its_session(tmp_path,monkeypatch,fault,reason):
    from test_playwright_collection import install_browser,snapshot
    monkeypatch.setenv("VSA_TMALL_LIVE_ENABLED","1")
    value=snapshot()
    if fault=="redirect":value["url"]="https://login.taobao.com/"
    elif fault=="shell":value.update(product_title="",parameters="",images=[])
    calls=install_browser(monkeypatch,tmp_path,value,fault)
    assert browser_adapter(tmp_path).validate_url("https://detail.tmall.com/item.htm?id=100")["reason"]==reason
    assert calls[-1]=="close"


def test_browser_default_gate_and_account_lock_precede_any_chrome_operation(tmp_path,monkeypatch):
    monkeypatch.delenv("VSA_TMALL_LIVE_ENABLED",raising=False)
    monkeypatch.setattr(subprocess,"run",lambda *a,**k:pytest.fail("Blocked collection must not operate Chrome"))
    adapter=browser_adapter(tmp_path);url="https://detail.tmall.com/item.htm?id=100"
    assert adapter.validate_url(url)["reason"]=="provider_disabled"
    monkeypatch.setenv("VSA_TMALL_LIVE_ENABLED","1")
    import hashlib
    with single_task_lock(tmp_path/"sessions"/"accounts"/hashlib.sha256(b"fixture-account").hexdigest()):
        assert adapter.validate_url(url)["reason"]=="resource_busy"


def test_platform_link_probe_has_process_deadline_and_no_unbounded_dns(monkeypatch):
    def timeout(args,**options):
        assert args[-1]=="--tmall" and options["timeout"]==70
        assert json.loads(options["input"])["source_mode"]=="browser"
        raise subprocess.TimeoutExpired(args,70)
    monkeypatch.setattr(subprocess,"run",timeout)
    assert isolated_probe("https://detail.tmall.com/item.htm?id=100",{"source_mode":"browser"})["reason"]=="validation_timeout"
