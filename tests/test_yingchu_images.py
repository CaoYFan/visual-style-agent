import json
import socket
from io import BytesIO
from types import SimpleNamespace

import pytest
from PIL import Image

from visual_style_agent.domain import AgentError, NeedsInput
from visual_style_agent.relay_images import poll_command
from visual_style_agent.storage import file_hash
from visual_style_agent.yingchu_images import YingchuImages


@pytest.fixture(autouse=True)
def no_external_network(monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: pytest.fail("V3 tests must remain offline"))


class Client:
    def __init__(self, row):
        self.row = row
        self.calls = []

    def ensure_live(self):
        pass

    def send(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        if isinstance(self.row, Exception):
            raise self.row
        return self.row

    def download(self, url):
        assert url == "https://example.com/output.png"
        buf = BytesIO()
        Image.new("RGB", (1024, 1024)).save(buf, "PNG")
        return buf.getvalue()


def fixture(tmp_path, row):
    path = tmp_path / "input.png"
    Image.new("RGB", (30, 40)).save(path)
    asset = {"path": str(path), "sha256": file_hash(path)}
    payload = {"target_asset": asset, "reference_images": [],
               "plan": {"width": 1024, "height": 1024, "count": 1, "prompt": "Preserve garment"}}
    client = Client(row)
    backend = YingchuImages({"tenant_id": 1, "allow_remote_assets": True,
                            "asset_urls": {asset["sha256"]: "https://example.com/input.png"}}, client)
    state = {}
    context = SimpleNamespace(operation_id="run:image:0", check_cancel=lambda: None,
                              record_state=lambda x: state.update(external_state=json.loads(json.dumps(x))),
                              record_external_id=lambda x: state.update(external_id=x))
    return backend, client, payload, state, context


def accepted():
    return {"jobId": "job_fixture", "requestId": "req_fixture", "status": "queued", "dryRun": False}


def test_submit_freezes_body_and_key_and_yields_without_polling(tmp_path):
    backend, client, payload, state, context = fixture(tmp_path, accepted())
    with pytest.raises(NeedsInput, match="same job ID"):
        backend.generate(payload, tmp_path / "outputs", context=context)
    assert len(client.calls) == 1
    assert client.calls[0][0][0] == "POST"
    assert state["external_id"] == "job_fixture"
    assert state["external_state"]["request"] == client.calls[0][0][2]
    assert state["external_state"]["idempotency_key"] == client.calls[0][1]["idempotency_key"]
    assert poll_command(state | {"status": "running", "stage": "image"})["kind"] == "poll_image"


def test_unknown_submit_keeps_request_without_inventing_job(tmp_path):
    backend, client, payload, state, context = fixture(tmp_path, AgentError("Transport failed"))
    with pytest.raises(AgentError):
        backend.generate(payload, tmp_path, context=context)
    assert state["external_state"]["idempotency_key"]
    assert "external_id" not in state
    assert not state["external_state"]["pollable"]


@pytest.mark.parametrize("dry_run", [False, True])
def test_success_downloads_real_dimensions_and_preserves_billing(tmp_path, dry_run):
    row = accepted() | {"status": "succeeded", "dryRun": dry_run, "upstreamSubmitted": True,
                        "output": {"output_url": "https://example.com/output.png"},
                        "billing": {"priced": True, "cost": "0.051", "billing_unit": "credit"}}
    backend, client, payload, state, context = fixture(tmp_path, row)
    with pytest.raises(NeedsInput):
        backend.generate(payload, tmp_path, context=context)
    operation = state | {"payload": payload}
    result = backend.query(operation, tmp_path / "outputs")
    assert result["external_state"]["query_response"] == row
    assert result["external_state"]["usage"]["cost"] == "0.051"
    assert result["status"] == ("running" if dry_run else "succeeded")
    if dry_run:
        assert not result["external_state"]["pollable"]
        assert not (tmp_path / "outputs" / "output-1.png").exists()
    else:
        assert result["result"]["is_mock"] is False


def test_pending_throttles_query_and_does_not_invent_bill(tmp_path):
    backend, client, payload, state, context = fixture(tmp_path, accepted())
    with pytest.raises(NeedsInput):
        backend.generate(payload, tmp_path, context=context)
    first = backend.query(state | {"payload": payload}, tmp_path)
    second = backend.query(state | {"payload": payload, "external_state": first["external_state"]}, tmp_path)
    assert first["status"] == second["status"] == "running"
    assert len(client.calls) == 2
    assert "usage" not in second["external_state"]


def test_reject_missing_mapping_and_unsupported_dimensions(tmp_path):
    backend, client, payload, state, context = fixture(tmp_path, accepted())
    payload["plan"]["width"] = 2048
    with pytest.raises(AgentError):
        backend.preflight(payload)
    assert client.calls == []


@pytest.mark.parametrize("fault", ["job", "missing", "size", "billing", "unsubmitted", "failed"])
def test_invalid_result_preserves_receipt_without_new_submit(tmp_path, fault):
    row = accepted() | {"status": "succeeded", "upstreamSubmitted": True,
                        "output": {"data": [{"url": "https://example.com/output.png"}]}}
    if fault == "job":
        row["jobId"] = "job_someone_else"
    elif fault == "missing":
        row["output"] = {}
    elif fault == "billing":
        row["billing"] = {"priced": True, "cost": "NaN", "billing_unit": "credit"}
    elif fault == "unsubmitted":
        row["upstreamSubmitted"] = False
    elif fault == "failed":
        row.update(status="failed", error={"code": "UPSTREAM_TIMEOUT"})
    backend, client, payload, state, context = fixture(tmp_path, accepted())
    with pytest.raises(NeedsInput):
        backend.generate(payload, tmp_path, context=context)
    client.row = row
    if fault == "size":
        client.download = lambda url: (tmp_path / "input.png").read_bytes()
    result = backend.query(state | {"payload": payload}, tmp_path / "outputs")
    assert result["status"] == ("failed" if fault == "failed" else "running")
    assert not result["external_state"]["pollable"]
    assert result["external_state"]["query_response"] == row
    assert sum(args[0] == "POST" for args, _ in client.calls) == 1


def test_live_gate_requires_v3_business_key(monkeypatch):
    from visual_style_agent.yingchu_images import V3Client
    monkeypatch.delenv("VSA_RELAY_LIVE_ENABLED", raising=False)
    with pytest.raises(NeedsInput, match="disabled"):
        V3Client().ensure_live()
    monkeypatch.setenv("VSA_RELAY_LIVE_ENABLED", "1")
    monkeypatch.setenv("VSA_YINGCHU_IMAGE_SK", "sk-relay-is-not-a-v3-key")
    with pytest.raises(NeedsInput, match="business SK"):
        V3Client().ensure_live()


def test_actual_v3_receipt_aliases_and_native_cost_without_priced_flag(tmp_path):
    url = "https://example.com/output.png"
    row = accepted() | {"status": "succeeded", "upstreamSubmitted": True,
                        "output": {"images": [url], "image_url": url, "url": url,
                                   "model": "doubao-seedream-5-0-pro"},
                        "billing": {"cost": "0.04960000", "billing_unit": "credit",
                                    "pricing_reference": {"total_price_usd": 0.051}}}
    backend, client, payload, state, context = fixture(tmp_path, row)
    with pytest.raises(NeedsInput):
        backend.generate(payload, tmp_path, context=context)
    result = backend.query(state | {"payload": payload}, tmp_path / "outputs")
    assert result["status"] == "succeeded"
    assert result["external_state"]["usage"] == {"cost": "0.04960000", "billing_unit": "credit"}


def test_queue_wait_releases_brand_slot_and_restart_queries_same_v3_job(tmp_path, monkeypatch):
    from visual_style_agent import yingchu_images
    from visual_style_agent.adapters import MockPlatform
    from visual_style_agent.links import Ingress, LinkWorker
    from visual_style_agent.scheduler import Scheduler
    from visual_style_agent.worker import Worker
    from test_async_images import fixture_provider, due
    from test_tmall_collection import make_capture
    manifest, pages = make_capture(tmp_path / "capture")
    target = MockPlatform(tmp_path / "own").collect("target")["asset"]
    urls = {file_hash(p): "https://example.com/input.png" for p in tmp_path.rglob("*.png")}
    client = Client(accepted())
    monkeypatch.setattr(yingchu_images, "V3Client", lambda: client)
    config = {"execution": "custom", "provider_module": str(fixture_provider(tmp_path)),
              "collection_design_version": None,  # Legacy image polling fixture has no album-model responses.
              "platform_adapter": "visual_style_agent.tmall:TmallPlatform",
              "platform_options": {"capture_manifest": str(manifest)},
              "image_adapter": "visual_style_agent.yingchu_images:YingchuImages",
              "image_options": {"tenant_id": 1, "asset_urls": urls},
              "allow_remote_assets": True, "width": 1024, "height": 1024}
    queue = Scheduler(tmp_path / "data")
    worker = Worker(queue.store.root)
    try:
        batch = Ingress(queue.store).submit({"items": [p["url"] for p in pages] + [
            {"kind": "image", "role": "target", "value": target,
             "brand": {"namespace": "tmall", "name": "Alpha"}, "category": "shoes"}], "config": config})
        links = LinkWorker(queue.store.root)
        try:
            links.drain()
        finally:
            links.close()
        ident = queue.batch(batch)["runs"][0]["id"]
        first = worker.once()
        assert first["id"] == ident and first["reason"] == "image_pending"
        assert queue.store.db.execute("SELECT COUNT(*) FROM leases").fetchone()[0] == 0
        Ingress(queue.store).submit({"items": ["mock://catalog/Other/shoes/one"],
                                    "mode": "concept_design", "brief": "Offline Other"})
        links = LinkWorker(queue.store.root)
        try:
            links.drain(mock_only=True)
        finally:
            links.close()
        assert worker.once()["status"] == "waiting_confirmation"
        due(queue, ident)
        assert worker.once()["reason"] == "image_pending"
        worker.close()
        worker = Worker(queue.store.root)
        # Elapse the provider throttle without sleeping in an offline test.
        operation = queue.store.records(ident, "image_operations")[0]
        operation["external_state"]["last_polled_at"] = 0
        queue.store.put(ident, "image_operations", operation["stage"], operation)
        client.row = accepted() | {"status": "succeeded", "upstreamSubmitted": True,
                                   "output": {"output_url": "https://example.com/output.png"}}
        due(queue, ident)
        assert worker.once()["status"] == "waiting_confirmation"
        assert sum(args[0] == "POST" for args, _ in client.calls) == 1
    finally:
        worker.close()
        queue.close()


def test_lost_submission_recovers_same_key_and_reservation_without_an_extra_image_grant(tmp_path):
    from visual_style_agent.adapters import Tools
    from visual_style_agent.domain import AgentConfig,ImageCost
    from visual_style_agent.engine import Agent
    from visual_style_agent.model_budget import ModelLedger
    from test_closure import provider_file
    from test_v4_learning import policy
    class Lost(Client):
        def __init__(self):super().__init__(accepted());self.jobs={}
        def send(self,*args,**kwargs):
            self.calls.append((args,kwargs));key=kwargs['idempotency_key']
            if key not in self.jobs:
                self.jobs[key]=(args[2],accepted())
                raise AgentError('Lost response after acceptance')
            assert self.jobs[key][0]==args[2]
            return self.jobs[key][1]
    backend,_,payload,_,_=fixture(tmp_path,accepted());client=Lost();backend.client=client
    config=AgentConfig(execution='custom',provider_module=str(provider_file(tmp_path,'const result={};')),
        image_adapter='builtins:dict',model_budget=policy(),image_budget=ImageCost(model_id=backend.model,amount_per_operation='0.2'))
    agent=Agent(tmp_path/'data')
    try:
        job=agent.create(config);tools=Tools(agent.store,job,config);tools.images=backend
        agent.store.put(job,'load_receipts','fixture',{'sha256':'fixed'})
        payload['loaded_hash']='fixed'
        with pytest.raises(NeedsInput):tools.generate('image',payload)
        operation=agent.store.get(job,'image_operations','image')
        for identity,note in [('stale','explicit'),(operation['operation_id'],'')]:
            with pytest.raises(AgentError):tools.reconcile('image',recover_submission=identity,note=note)
        recovered=tools.reconcile('image',recover_submission=operation['operation_id'],note='Recover the frozen request with the same key')
        assert recovered['external_id']=='job_fixture' and len(client.jobs)==1
        assert agent.store.counters(job)['image_calls']==1
        assert len(ModelLedger(agent.store).snapshot(job)['calls'])==1
        assert client.calls[0][1]['idempotency_key']==client.calls[1][1]['idempotency_key']
        with pytest.raises(AgentError):tools.reconcile('image',recover_submission=operation['operation_id'],note='Known jobs must only be queried')
        assert len(client.calls)==2
    finally:agent.close()


def test_submission_recovery_refuses_mutated_body_before_http(tmp_path):
    backend,client,payload,state,context=fixture(tmp_path,AgentError('Lost transport'))
    with pytest.raises(AgentError):backend.generate(payload,tmp_path,context=context)
    state['operation_id']=context.operation_id
    state['external_state']['request']['input']['prompt']='Changed prompt'
    with pytest.raises(AgentError,match='Frozen'):backend.recover_submission(state,context=context)
    assert len(client.calls)==1


def test_authorized_missing_urls_upload_once_before_v3_submit_and_bind_hashes(tmp_path):
    from test_async_images import FakeRelay
    from visual_style_agent.relay_images import RelayImages
    backend,client,payload,state,context=fixture(tmp_path,accepted())
    backend.urls={};backend.allow_uploads=True;upload=FakeRelay()
    backend.uploader=RelayImages({'allow_remote_assets':True},upload)
    with pytest.raises(NeedsInput,match='accepted'):backend.generate(payload,tmp_path,context=context)
    assert len(upload.calls)==1 and upload.calls[0][1]=='/media/uploads'
    assert len(client.calls)==1 and client.calls[0][0][1]=='/v3/invocations'
    assert state['external_state']['uploads'][0]['sha256']==payload['target_asset']['sha256']
    assert client.calls[0][0][2]['input']['image_urls']==['https://media.example/input-0.png']


def test_missing_assets_without_upload_authorization_do_not_connect(tmp_path):
    backend,client,payload,state,context=fixture(tmp_path,accepted());backend.urls={}
    with pytest.raises(NeedsInput) as error:backend.generate(payload,tmp_path,context=context)
    assert error.value.reason=='image_assets' and client.calls==[]


def test_recovery_cannot_cross_business_credentials_or_expose_callback_signing_key(tmp_path,monkeypatch):
    import hashlib
    from visual_style_agent.yingchu_images import V3Client
    monkeypatch.setenv('VSA_RELAY_LIVE_ENABLED','1')
    monkeypatch.setenv('VSA_YINGCHU_IMAGE_SK','sk-mg-offline-key-a')
    value=V3Client().credential_binding()
    assert value!=hashlib.sha256(b'sk-mg-offline-key-a').hexdigest()
    backend,client,payload,state,context=fixture(tmp_path,AgentError('Lost transport'))
    client.credential_binding=lambda:'client-a'
    with pytest.raises(AgentError):backend.generate(payload,tmp_path,context=context)
    state['operation_id']=context.operation_id
    client.credential_binding=lambda:'client-b'
    with pytest.raises(AgentError,match='credentials changed'):backend.recover_submission(state,context=context)
    assert len(client.calls)==1
