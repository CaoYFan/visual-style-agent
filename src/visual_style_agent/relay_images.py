from __future__ import annotations

import hashlib
import http.client
import json
import os
import re
import time
import uuid
from io import BytesIO
from pathlib import Path
from urllib.parse import urlsplit,urljoin

from PIL import Image

from . import http_assets
from .domain import AgentError, NeedsInput
from .storage import atomic_write, file_hash
from .validation import validate_images


BASE_URL="https://relay-station.czyfwpla.cn/v1"
ADAPTER="relay_seedream_v1"


class RelayHTTPError(AgentError):
    def __init__(self,status):self.status=status;super().__init__(f"relay_http_{status}")


class RelayClient:
    def ensure_live(self):
        if os.environ.get("VSA_RELAY_LIVE_ENABLED")!="1":raise NeedsInput("provider_disabled","Relay live calls are disabled")
        if not os.environ.get("VSA_RELAY_API_KEY","").strip():raise NeedsInput("image_auth","Relay API key is missing")

    def send(self,method,path,data=None,content_type="application/json"):
        self.ensure_live()
        if path not in {"/media/uploads","/images/generations"} and not re.fullmatch(r"/images/generations/img_[A-Za-z0-9_-]{1,128}",path):
            raise AgentError("Unknown relay image endpoint")
        body=json.dumps(data).encode() if data is not None and content_type=="application/json" else data
        status,headers,raw=self.request(path,method,body,
            {"Authorization":"Bearer "+os.environ["VSA_RELAY_API_KEY"].strip(),"Content-Type":content_type})
        if status not in {200,201,202}:raise RelayHTTPError(status)
        if "json" not in headers.get("content-type",""):raise AgentError("Relay returned a non-JSON response")
        try:return json.loads(raw)
        except ValueError as error:raise AgentError("Relay returned invalid JSON") from error

    def request(self,path,method,body,headers):
        # Only the fixed, TLS-verified provider origin uses native DNS. Generic
        # media URLs retain the pinned public-address policy in http_assets.
        timeout=180 if method=='POST' and path=='/images/generations' else 60
        connection=http.client.HTTPSConnection('relay-station.czyfwpla.cn',timeout=timeout)
        try:
            connection.request(method,'/v1'+path,body,headers=headers)
            response=connection.getresponse();fields={k.lower():v for k,v in response.getheaders()}
            if int(fields.get('content-length','0'))>4_000_000:raise AgentError('Relay response exceeds the size limit')
            raw=response.read(4_000_001)
            if len(raw)>4_000_000:raise AgentError('Relay response exceeds the size limit')
            return response.status,fields,raw
        except (OSError,http.client.HTTPException,ValueError) as error:
            raise AgentError('Relay HTTP transport failed ('+type(error).__name__+')') from error
        finally:connection.close()

    def download(self,url):
        self.ensure_live()
        for _ in range(4):
            parts=urlsplit(http_assets.https_url(url))
            if parts.hostname!='static.yingchukeji.com':return http_assets.download(url)
            # Fixed media origin returned by this provider. TLS remains verified;
            # no API bearer or cookies are sent, even on same-provider assets.
            connection=http.client.HTTPSConnection(parts.hostname,timeout=60)
            try:
                connection.request('GET',parts.path+('?' + parts.query if parts.query else ''),headers={'Accept-Encoding':'identity'})
                response=connection.getresponse();headers={k.lower():v for k,v in response.getheaders()}
                if int(headers.get('content-length','0'))>25_000_000:raise AgentError('Output image exceeds download limit')
                data=response.read(25_000_001)
                if len(data)>25_000_000:raise AgentError('Output image exceeds download limit')
                if response.status in {301,302,303,307,308}:
                    url=http_assets.https_url(urljoin(url,headers.get('location','')));continue
                if response.status!=200:raise AgentError('Asset download failed')
                return data
            except (OSError,http.client.HTTPException,ValueError) as error:
                raise AgentError('Media HTTP transport failed') from error
            finally:connection.close()
        raise AgentError('Too many asset redirects')


def poll_command(operation):
    state=operation.get("external_state",{})
    if operation.get("status")!="running" or state.get("adapter") not in {ADAPTER,"yingchu_seedream_v3"} or not state.get("pollable") or not operation.get("external_id"):
        return None
    return {"kind":"poll_image","payload":{"stage":operation["stage"]},"wait_reason":"image_pending"}


def operation_view(operation):
    result={k:operation.get(k) for k in ("stage","operation_id","external_id","status","directory","cost_call_id")}
    if operation.get("external_state"):
        state=operation["external_state"]
        result["external_state"]={k:state[k] for k in ("adapter","model","state","progress","started_at","poll_after_seconds","wait_reason","usage","last_error") if k in state}
        result['can_recover_submission']=bool(operation.get('status')=='running' and not operation.get('external_id') and state.get('adapter')=='yingchu_seedream_v3' and
            (state.get('request_sha256') and state.get('idempotency_key') or state.get('state')=='uploading' and not state.get('request')))
    return result


class RelayImages:
    def __init__(self,options,client=None):
        allowed={"base_url","model_id","allow_remote_assets","poll_interval_seconds","pending_timeout_seconds"}
        if set(options)-allowed:raise AgentError("Unknown Seedream image options")
        if options.get("base_url",BASE_URL).rstrip("/")!=BASE_URL:raise AgentError("Unverified relay image endpoint")
        self.model=options.get("model_id","doubao-seedream-5-0-pro")
        if self.model!="doubao-seedream-5-0-pro":raise AgentError("This image adapter supports doubao-seedream-5-0-pro")
        self.allowed=options.get("allow_remote_assets") is True
        self.interval=float(options.get("poll_interval_seconds",2));self.timeout=float(options.get("pending_timeout_seconds",300))
        if not .05<=self.interval<=300 or not 1<=self.timeout<=86400:raise AgentError("Invalid image polling limits")
        self.client=client or RelayClient()

    def preflight(self,payload):
        self.client.ensure_live()
        if not self.allowed:raise NeedsInput("asset_policy","Remote image assets have not been authorized")
        plan=payload["plan"]
        if plan["count"]!=1:raise AgentError("Seedream Pro requires exactly one output per operation")
        if not all(type(plan[k]) is int and 128<=plan[k]<=2048 for k in ("width","height")):raise AgentError("Invalid image dimensions")
        if not str(plan["prompt"]).strip():raise AgentError("Image prompt is required")
        assets=([payload["target_asset"]] if payload.get("target_asset") else [])+list(payload["reference_images"])
        if not 1<=len(assets)<=10:raise AgentError("Seedream requires between one and ten input assets")
        return assets

    def upload_assets(self,assets,context):
        boundary="vsa-"+uuid.uuid4().hex;parts=[]
        for index,asset in enumerate(assets):
            context.check_cancel()
            data=Path(asset["path"]).read_bytes()
            if len(data)>25_000_000 or hashlib.sha256(data).hexdigest()!=asset["sha256"]:raise AgentError("Input image changed or exceeds upload limit")
            with Image.open(BytesIO(data)) as image:
                image.verify();kind=image.format
            mime={"PNG":"image/png","JPEG":"image/jpeg","WEBP":"image/webp"}.get(kind)
            if not mime:raise AgentError("Unsupported upload image format")
            parts.append((f'--{boundary}\r\nContent-Disposition: form-data; name="files"; filename="asset-{index}.png"\r\nContent-Type: {mime}\r\n\r\n').encode()+data+b"\r\n")
        context.check_cancel()
        uploaded=self.client.send("POST","/media/uploads",b"".join(parts)+f"--{boundary}--\r\n".encode(),"multipart/form-data; boundary="+boundary)
        entries=uploaded.get("data",[])
        if len(entries)!=len(assets):raise AgentError("Upload response count mismatch")
        return [http_assets.https_url(entry["url"]) for entry in entries]

    def generate(self,payload,directory,*,context):
        assets=self.preflight(payload)
        state={"adapter":ADAPTER,"model":self.model,"state":"uploading","progress":0,"started_at":time.time(),
            "pollable":False,"poll_after_seconds":self.interval,"wait_reason":"uncertain_external"}
        context.record_state(state)
        urls=self.upload_assets(assets,context)
        state.update(state="submitting",pollable=True,uploads=[{"sha256":a["sha256"],"url":u} for a,u in zip(assets,urls)])
        context.record_state(state);context.check_cancel()
        plan=payload["plan"]
        request={"model":self.model,"prompt":plan["prompt"],"image_urls":urls,
            "size":f"{plan['width']}x{plan['height']}","n":1,"response_format":"url","output_format":"png","watermark":False}
        if (plan['width'],plan['height'])==(1024,1024):request.update(resolution='1K',aspect_ratio='1:1')
        result=self.client.send("POST","/images/generations",request)
        # Persist the provider receipt before interpreting its shape. Even an
        # unexpected task ID or synchronous response must remain recoverable.
        state['submission_response']=result
        context.record_state(state)
        ident=result.get("id","")
        if not isinstance(ident,str) or not re.fullmatch(r"img_[A-Za-z0-9_-]{1,128}",ident):raise AgentError("Relay did not return a valid task ID")
        context.record_external_id(ident)
        state.update(state="queued",pollable=True,wait_reason="image_pending")
        context.record_state(state);context.check_cancel()
        # No polling here: the scheduler releases the production slot before querying.
        raise NeedsInput("image_pending","Image task accepted; waiting for a scheduled query")

    def query(self,operation,directory):
        state=dict(operation.get("external_state",{}))
        if state.get("adapter")!=ADAPTER:raise AgentError("Image operation belongs to a different backend")
        ident=operation.get("external_id","")
        if not isinstance(ident,str) or not re.fullmatch(r"img_[A-Za-z0-9_-]{1,128}",ident):raise AgentError("Task ID is unknown; manual reconciliation is required")
        if state.get("pollable") and time.time()-state["started_at"]>=self.timeout:
            state.update(pollable=False,wait_reason="image_timeout")
            return {"status":"running","external_state":state}
        try:
            row=self.client.send("GET","/images/generations/"+ident)
            if row.get("id")!=ident or row.get("model")!=self.model:raise AgentError("Relay task identity mismatch")
            status=row.get("status");progress=row.get("progress")
            if status not in {"queued","in_progress","storing","completed","failed"} or type(progress) is not int or not 0<=progress<=100:
                raise AgentError("Invalid relay task status")
            state.update(state=status,progress=progress,last_error=None,error_count=0,poll_after_seconds=self.interval)
            if row.get("usage") is not None:
                from .relay import validated_usage
                usage=row["usage"]
                state["usage"]=validated_usage({k:usage[k] for k in ("cost","billing_unit") if k in usage})
            if status=="failed":
                state.update(pollable=False,wait_reason="image_failed")
                return {"status":"failed","external_state":state}
            if status!="completed":return {"status":"running","external_state":state}
            outputs=[]
            if not isinstance(row.get("data"),list) or len(row["data"])!=1:raise AgentError("Completed image task has no exact output")
            for index,item in enumerate(row["data"]):
                data=self.client.download(http_assets.https_url(item["url"]))
                if len(data)>25_000_000:raise AgentError("Output image exceeds download limit")
                with Image.open(BytesIO(data)) as image:
                    image.verify()
                    if image.format!="PNG" or image.size!=(operation["payload"]["plan"]["width"],operation["payload"]["plan"]["height"]):raise AgentError("Output image format or size mismatch")
                path=directory/f"output-{index+1}.png";atomic_write(path,data)
                outputs.append({"path":str(path),"sha256":file_hash(path),"is_mock":False})
            result={"outputs":outputs,"is_mock":False}
            validate_images(result,operation["payload"]["plan"],directory,False)
            state.update(pollable=False,wait_reason=None)
            return {"status":"succeeded","result":result,"external_state":state}
        except NeedsInput as error:
            state.update(pollable=False,wait_reason=error.reason,last_error=error.reason)
        except RelayHTTPError as error:
            transient=error.status==429 or error.status>=500
            state.update(pollable=transient,wait_reason="image_pending" if transient else "image_auth" if error.status in {401,403} else "uncertain_external",last_error=str(error))
            if transient:
                state["error_count"]=state.get("error_count",0)+1
                state["poll_after_seconds"]=min(300,self.interval*2**min(state["error_count"],8))
        except (AgentError,OSError,ValueError,KeyError,TypeError):
            state.update(pollable=False,wait_reason="uncertain_external",last_error="image_query_or_result_invalid")
        return {"status":"running","external_state":state}
