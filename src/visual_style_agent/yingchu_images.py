"""V3 business image jobs; callbacks are optional, polling never submits again."""
from __future__ import annotations

import hashlib
import http.client
import json
import os
import re
import time
from io import BytesIO
from pathlib import Path

from PIL import Image

from . import http_assets
from .domain import AgentError, NeedsInput
from .relay_images import RelayClient, RelayHTTPError, RelayImages
from .storage import atomic_write, file_hash, digest
from .validation import validate_images


ADAPTER = "yingchu_seedream_v3"


class V3Client(RelayClient):
    def credential_binding(self):
        self.ensure_live()
        # Domain separated: SHA256(raw SK) itself is the gateway's webhook
        # signing key and must never be exposed as an operation fingerprint.
        return hashlib.sha256(b'vsa-v3-operation-credential-binding-v1\0'+os.environ['VSA_YINGCHU_IMAGE_SK'].strip().encode()).hexdigest()

    def ensure_live(self):
        if os.environ.get("VSA_RELAY_LIVE_ENABLED") != "1":
            raise NeedsInput("provider_disabled", "Live calls are disabled")
        if not os.environ.get("VSA_YINGCHU_IMAGE_SK", "").strip().startswith("sk-mg-"):
            raise NeedsInput("image_auth", "V3 business SK is missing")

    def send(self, method, path, data=None, *, idempotency_key=None):
        self.ensure_live()
        valid = (method == "POST" and path == "/v3/invocations") or (
            method == "GET" and re.fullmatch(r"/v3/jobs/job_[A-Za-z0-9_-]{1,128}", path))
        if not valid:
            raise AgentError("Unknown V3 image endpoint")
        headers = {"Authorization": "Bearer " + os.environ["VSA_YINGCHU_IMAGE_SK"].strip(),
                   "Content-Type": "application/json"}
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        connection = http.client.HTTPSConnection("test.v3.model.yingchukeji.com", timeout=60)
        try:
            connection.request(method, path, json.dumps(data).encode() if data is not None else None, headers)
            response = connection.getresponse()
            raw = response.read(4_000_001)
            if len(raw) > 4_000_000:
                raise AgentError("V3 response exceeds size limit")
            if response.status != 200:
                raise RelayHTTPError(response.status)
            result = json.loads(raw)
            if not isinstance(result, dict):
                raise AgentError("Invalid V3 response")
            return result
        except (OSError, http.client.HTTPException, ValueError) as error:
            raise AgentError("V3 HTTP transport failed (" + type(error).__name__ + ")") from error
        finally:
            connection.close()


class YingchuImages(RelayImages):
    def __init__(self, options, client=None):
        options = dict(options)
        if "base_url" in options:
            raise AgentError("V3 image origin is fixed to the verified test gateway")
        self.tenant = options.pop("tenant_id", None)
        self.urls = options.pop("asset_urls", {})
        self.allow_uploads=options.pop('allow_uploads',False)
        if type(self.allow_uploads) is not bool:raise AgentError('allow_uploads must be a boolean')
        if type(self.tenant) is not int or self.tenant <= 0:
            raise AgentError("V3 requires a positive integer tenant_id")
        if not isinstance(self.urls, dict):
            raise AgentError("V3 asset_urls must map frozen SHA-256 to public URLs")
        options.setdefault("poll_interval_seconds", 5)
        super().__init__(options, client=client or V3Client())
        self.uploader=RelayImages({'allow_remote_assets':self.allowed,'model_id':self.model})
        if self.interval < 3:
            raise AgentError("V3 polling interval must be at least three seconds")

    def preflight(self, payload):
        assets = super().preflight(payload)
        if len(payload["plan"]["prompt"]) > 32000:
            raise AgentError("V3 prompt exceeds the published input contract")
        if (payload["plan"]["width"], payload["plan"]["height"]) != (1024, 1024):
            raise AgentError("This V3 adapter currently supports exact 1024 square output")
        for asset in assets:
            if file_hash(Path(asset["path"])) != asset["sha256"]:
                raise AgentError("Frozen V3 input image changed")
            if asset['sha256'] in self.urls:http_assets.https_url(self.urls[asset['sha256']])
            elif not self.allow_uploads:raise NeedsInput('image_assets','Input has no frozen public URL and uploads are disabled')
            else:self.uploader.client.ensure_live()
        return assets

    def generate(self, payload, directory, *, context):
        assets = self.preflight(payload)
        state={"adapter":ADAPTER,"model":self.model,"state":"uploading","progress":0,
               "started_at":time.time(),"pollable":False,"poll_after_seconds":self.interval,
               "wait_reason":"uncertain_external"}
        context.record_state(state)
        missing=[a for a in assets if a['sha256'] not in self.urls]
        urls=dict(self.urls)
        if missing:
            uploaded=self.uploader.upload_assets(missing,context)
            urls.update({a['sha256']:url for a,url in zip(missing,uploaded,strict=True)})
        request = {"tenantId": self.tenant, "model": self.model, "capability": "image.generate",
                   "input": {"prompt": payload["plan"]["prompt"],
                             "image_urls": [urls[a["sha256"]] for a in assets],
                             "size": "1:1", "aspect_ratio": "1:1", "resolution": "1K", "n": 1,
                             "response_format": "url", "output_format": "png", "watermark": False},
                   "metadata": {"client_request_id": context.operation_id}}
        state.update({"state": "submitting",
                 'credential_binding':self.client.credential_binding() if hasattr(self.client,'credential_binding') else None,
                 "wait_reason": "uncertain_external", "request": request,
                 "request_sha256": digest(request),
                 "uploads":[{'sha256':a['sha256'],'url':urls[a['sha256']]} for a in assets],
                 "idempotency_key": "vsa-" + hashlib.sha256(context.operation_id.encode()).hexdigest()})
        # Freeze both body and key before the only billable submit. Unknown transport
        # outcomes retain their reservation and never trigger an automatic new job.
        context.record_state(state)
        context.check_cancel()
        row = self.client.send("POST", "/v3/invocations", request, idempotency_key=state["idempotency_key"])
        state["submission_response"] = row
        context.record_state(state)
        ident = row.get("jobId", "")
        if not isinstance(ident, str) or not re.fullmatch(r"job_[A-Za-z0-9_-]{1,128}", ident):
            raise AgentError("V3 did not return a valid job ID")
        context.record_external_id(ident)
        state.update(state=row.get("status"), request_id=row.get("requestId"), pollable=True,
                     wait_reason="image_pending")
        context.record_state(state)
        raise NeedsInput("image_pending", "V3 image job accepted; query the same job ID")

    def recover_submission(self,operation,*,context):
        state=dict(operation.get('external_state',{}))
        request=state.get('request');key=state.get('idempotency_key')
        if state.get('adapter')==ADAPTER and state.get('state')=='uploading' and not request and not operation.get('external_id'):
            # No inference can have been sent: generate persists its request/key
            # before POST. Resume only the already-granted operation's upload.
            return self.generate(operation['payload'],Path(operation['directory']),context=context)
        if state.get('adapter')!=ADAPTER or operation.get('external_id') or not isinstance(request,dict):
            raise AgentError('Only an unidentified V3 submission can be recovered')
        binding=self.client.credential_binding() if hasattr(self.client,'credential_binding') else None
        if state.get('credential_binding')!=binding:
            raise AgentError('V3 credentials changed; reconcile the original Client before replaying a submission')
        expected='vsa-'+hashlib.sha256(operation['operation_id'].encode()).hexdigest()
        if key!=expected or state.get('request_sha256')!=digest(request):
            raise AgentError('Frozen V3 request or idempotency key changed; do not resubmit')
        if request.get('metadata',{}).get('client_request_id')!=operation['operation_id'] or request.get('tenantId')!=self.tenant or request.get('model')!=self.model:
            raise AgentError('V3 recovery routing differs from the original operation')
        # The original reservation authorizes the same request/key, never a new key.
        context.check_cancel()
        row=state.get('submission_response') or {}
        if not re.fullmatch(r'job_[A-Za-z0-9_-]{1,128}',str(row.get('jobId',''))):
            state['recovery_attempts']=state.get('recovery_attempts',0)+1
            context.record_state(state)
            try:row=self.client.send('POST','/v3/invocations',request,idempotency_key=key)
            except (AgentError,OSError):
                state.update(pollable=False,wait_reason='uncertain_external',last_error='submission_recovery_transport_uncertain')
                context.record_state(state)
                return operation
            state['submission_response']=row
            context.record_state(state)
        ident=row.get('jobId','')
        if not isinstance(ident,str) or not re.fullmatch(r'job_[A-Za-z0-9_-]{1,128}',ident):
            state.update(pollable=False,wait_reason='uncertain_external',last_error='submission_recovery_receipt_has_no_job_id')
            context.record_state(state)
            return operation
        context.record_external_id(ident)
        state.update(state=row.get('status'),request_id=row.get('requestId'),pollable=True,wait_reason='image_pending')
        context.record_state(state)
        return operation

    def query(self, operation, directory):
        state = dict(operation.get("external_state", {}))
        ident = operation.get("external_id", "")
        if state.get("adapter") != ADAPTER or not isinstance(ident, str) or not re.fullmatch(r"job_[A-Za-z0-9_-]{1,128}", ident):
            raise AgentError("V3 operation identity is unknown")
        now = time.time()
        if now - state.get("last_polled_at", 0) < self.interval:
            return {"status": "running", "external_state": state}
        if state.get("pollable") and now - state["started_at"] >= self.timeout:
            state.update(pollable=False, wait_reason="image_timeout")
            return {"status": "running", "external_state": state}
        state["last_polled_at"] = now
        try:
            row = self.client.send("GET", "/v3/jobs/" + ident)
            state["query_response"] = row
            if row.get("jobId") != ident or row.get("status") not in {"queued", "running", "succeeded", "failed"}:
                raise AgentError("V3 job identity or state mismatch")
            status = row["status"]
            state.update(state=status, last_error=None)
            billing = row.get("billing") or {}
            output=row.get('output') or {}
            if not isinstance(billing,dict) or not isinstance(output,dict):raise AgentError('Invalid V3 billing or output envelope')
            if billing.get("priced") is not False and "cost" in billing and "billing_unit" in billing:
                from .relay import validated_usage
                state["usage"] = validated_usage({k: billing[k] for k in ("cost", "billing_unit") if k in billing})
            if row.get("dryRun") is True or output.get("dry_run") is True:
                raise AgentError("V3 dry run is not a generated image")
            if status == "failed":
                state.update(pollable=False, wait_reason="image_failed")
                return {"status": "failed", "external_state": state}
            if status != "succeeded":
                return {"status": "running", "external_state": state}
            if row.get("upstreamSubmitted") is not True:
                raise AgentError("V3 success has no confirmed upstream submission")
            output = row.get("output") or {}
            if output.get("model", self.model) != self.model:
                raise AgentError("V3 output model differs from requested model")
            urls = []
            for key in ("images", "data"):
                if key in output:
                    entries = output[key]
                    if not isinstance(entries, list) or len(entries) != 1:
                        raise AgentError("V3 successful job has no exact single image output")
                    item = entries[0]
                    urls.append(item.get("url") if isinstance(item, dict) else item)
            for key in ("output_url", "image_url", "url"):
                if key in output:
                    urls.append(output[key])
            if not urls or any(not isinstance(url, str) or url != urls[0] for url in urls):
                raise AgentError("V3 successful job has no exact single image output")
            data = self.client.download(http_assets.https_url(urls[0]))
            with Image.open(BytesIO(data)) as image:
                image.verify()
                if image.format != "PNG" or image.size != (1024, 1024):
                    raise AgentError("V3 output format or dimensions differ from frozen plan")
            path = directory / "output-1.png"
            atomic_write(path, data)
            result = {"outputs": [{"path": str(path), "sha256": file_hash(path), "is_mock": False}], "is_mock": False}
            validate_images(result, operation["payload"]["plan"], directory, False)
            state.update(pollable=False, wait_reason=None, progress=100)
            return {"status": "succeeded", "result": result, "external_state": state}
        except RelayHTTPError as error:
            transient = error.status == 429 or error.status >= 500
            state.update(pollable=transient, wait_reason="image_pending" if transient else "image_auth" if error.status in {401, 403} else "uncertain_external", last_error=str(error))
        except NeedsInput as error:
            state.update(pollable=False, wait_reason=error.reason, last_error=error.reason)
        except (AgentError, OSError, ValueError, KeyError, TypeError) as error:
            state.update(pollable=False, wait_reason="uncertain_external", last_error=str(error) if isinstance(error, AgentError) else "image_query_or_result_invalid")
        return {"status": "running", "external_state": state}
