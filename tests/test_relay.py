import json
import subprocess
from pathlib import Path

import pytest

from visual_style_agent.adapters import MockPlatform, Tools
from visual_style_agent.domain import AgentConfig, AgentError
from visual_style_agent.engine import Agent
from visual_style_agent.pi_runtime import PiRuntime
from visual_style_agent.relay import validated_usage
from visual_style_agent.service import Service


PROJECT=Path(__file__).resolve().parents[1]
PROVIDER=PROJECT/"services/pi-runner/providers/relay-chat.mjs"


def test_node_relay_protocol_suite():
    result=subprocess.run(["node","--test","services/pi-runner/relay-chat.test.mjs"],cwd=PROJECT,
                          capture_output=True,text=True,timeout=30)
    assert result.returncode==0,result.stdout+result.stderr


@pytest.mark.parametrize("value",[
    {"prompt_tokens":-1},{"total_tokens":True},{"cost":"NaN"},{"cost":"-1"},
    {"api_key":"must-not-be-stored"},{"request_id":"x"*201},[],
])
def test_invalid_or_secret_usage_receipts_are_not_stored(value):
    with pytest.raises(AgentError):validated_usage(value)


def test_usage_preserves_decimal_cost_and_unit_without_inventing_token_values():
    value={"model":"fixture","request_id":"fixture-id","cost":"0.0000123400","billing_unit":"credit"}
    assert validated_usage(value)==value
    assert "prompt_tokens" not in validated_usage(value)


def wrapper(tmp_path):
    path=tmp_path/"offline-relay.mjs"
    path.write_text("import {createStream as relay} from "+json.dumps(PROVIDER.as_uri())+";\n"+'''
export async function createStream(args) {
 let calls=0;
 return relay(args, async(url,options)=>{
  calls++;
  if(url!=='https://relay-station.czyfwpla.cn/v1/chat/completions')throw Error('wrong endpoint');
  const body=JSON.parse(options.body);
  if(body.max_tokens!==321||body.model!=='qwen3.5-omni-plus')throw Error('options not forwarded');
  const first=body.messages.find(m=>m.role==='user');
  if(!first.content.some(c=>c.type==='image_url'&&c.image_url.url.startsWith('data:image/jpeg;base64,')))throw Error('no actual pixels');
  const last=body.messages.at(-1);
  let message,finish;
  if(last.role==='tool') {
   const original=body.messages.at(-2);
   if(original.signature!=='opaque-fixture'||original.reasoning_content!=='fixture reasoning')throw Error('continuation was lost');
   if(last.tool_call_id!=='inspect-fixture')throw Error('wrong tool result');
   message={role:'assistant',content:JSON.stringify({facts:['Offline image protocol checked'],preserve:['logo'],is_mock:false})};finish='stop';
  } else {
   message={role:'assistant',content:null,signature:'opaque-fixture',reasoning_content:'fixture reasoning',
    tool_calls:[{id:'inspect-fixture',type:'function',function:{name:'inspect_context',arguments:'{}'}}]};finish='tool_calls';
  }
  return new Response(JSON.stringify({id:'offline-'+calls,model:body.model,choices:[{index:0,message,finish_reason:finish}],
   usage:{prompt_tokens:20,completion_tokens:5,total_tokens:25,cost:'0.0001200',billing_unit:'credit'}}),
   {headers:{'content-type':'application/json'}});
 });
}
''')
    return path


def test_actual_pi_authorization_pixels_continuation_receipts_and_cache(tmp_path,monkeypatch):
    monkeypatch.setenv("VSA_RELAY_LIVE_ENABLED","1")
    monkeypatch.setenv("VSA_RELAY_API_KEY","offline-dummy-never-a-real-key")
    agent=Agent(tmp_path/"data",PROJECT)
    config=AgentConfig(execution="custom",provider_module=str(wrapper(tmp_path)),image_adapter="builtins:dict",
        model_id="qwen3.5-omni-plus",model_location="remote",allow_remote_assets=True,
        provider_options={"base_url":"https://relay-station.czyfwpla.cn/v1","max_tokens":321})
    job=agent.create(config)
    target=MockPlatform(tmp_path/"fixture-assets").collect("target")
    payload={"target_asset":{"path":target["asset"],"sha256":target["sha256"]},"mode":"product_art","brief":"Fixture only"}
    runtime=PiRuntime(agent.store,job,config,PROJECT,Tools(agent.store,job,config))
    try:
        result=runtime.run("relay-observe","analyze_target",payload)
        assert result["facts"]==["Offline image protocol checked"]
        assert agent.store.counters(job)["model_requests"]==2 and agent.store.counters(job)["tool_calls"]==1
        receipts=agent.store.records(job,"provider_usage")
        assert len(receipts)==2 and {r["request_id"] for r in receipts}=={"offline-1","offline-2"}
        assert all(r["stage_run_id"]=="relay-observe" and r["cost"]=="0.0001200" and r["billing_unit"]=="credit" for r in receipts)
        assert "offline-dummy" not in json.dumps(receipts)
        assert agent.summary(job)["provider_usage"]==receipts
        service=Service(agent.root)
        try:assert service.snapshot()["standalone_jobs"][0]["provider_usage"]==receipts
        finally:service.close()
        assert runtime.run("relay-observe","analyze_target",payload)==result
        assert len(agent.store.records(job,"provider_usage"))==2 and agent.store.counters(job)["model_requests"]==2
        changed=config.model_copy(update={"provider_options":config.provider_options | {"max_tokens":322}})
        other=PiRuntime(agent.store,job,changed,PROJECT,Tools(agent.store,job,changed))
        try:
            with pytest.raises(AgentError,match="different inputs"):other.run("relay-observe","analyze_target",payload)
        finally:other.close()
    finally:runtime.close();agent.close()


@pytest.mark.parametrize("enabled,reason,code",[(False,"provider_disabled","relay_live_disabled"),
                                              (True,"authorization","relay_key_missing")])
def test_builtin_relay_stays_offline_until_live_gate_is_explicit(tmp_path,monkeypatch,enabled,reason,code):
    from test_v4_learning import policy
    from visual_style_agent.domain import NeedsInput
    monkeypatch.setenv("VSA_RELAY_LIVE_ENABLED","1" if enabled else "0")
    monkeypatch.delenv("VSA_RELAY_API_KEY",raising=False)
    agent=Agent(tmp_path/"data",PROJECT)
    config=AgentConfig(execution="custom",provider_module=str(PROVIDER),image_adapter="builtins:dict",
                       model_id="fixture-only",model_budget=policy())
    job=agent.create(config)
    runtime=PiRuntime(agent.store,job,config,PROJECT,Tools(agent.store,job,config))
    try:
        with pytest.raises(NeedsInput,match=code) as blocked:
            runtime.run("offline-gate","analyze_target",{"mode":"concept_design","brief":"No network"})
        assert blocked.value.reason==reason
        assert agent.store.records(job,"provider_usage")==[]
        assert not agent.store.db.execute("SELECT 1 FROM model_calls WHERE job=?",(job,)).fetchone()
        assert runtime.process is None
    finally:runtime.close();agent.close()
