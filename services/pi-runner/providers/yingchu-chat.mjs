import {EventStream} from '@earendil-works/pi-ai/compat';
import {requestBody as relayBody,readCompletion,populate} from './relay-chat.mjs';

export const ENDPOINT='https://v3.model.yingchukeji.com/v3/chat/completions';
const fail=code=>{throw new Error(code);};
export function requestBody(model,context,settings={}) {
  if(model!=='glm-5.3')fail('yingchu_unverified_model');
  if(Object.keys(settings).some(k=>!['tenant_id','project_id','user_id','max_tokens','reasoning_effort','timeout_ms','temperature','response_format'].includes(k)))fail('yingchu_unknown_option');
  if(!Number.isSafeInteger(settings.tenant_id)||settings.tenant_id<1)fail('yingchu_tenant_required');
  const body=relayBody(model,context,{max_tokens:settings.max_tokens??4096,stream:true,temperature:settings.temperature,response_format:settings.response_format});
  delete body.stream_options; // Must not inject fields absent from the published model contract.
  if(body.max_tokens>131072)fail('yingchu_token_limit');
  for(const message of body.messages) {
    if(Array.isArray(message.content)&&message.content.every(p=>p.type==='text'))message.content=message.content.map(p=>p.text).join('\n');
    if(message.content!==null&&typeof message.content!=='string')fail('yingchu_text_only');
    if(message.role==='assistant'&&message.content===null&&!message.tool_calls?.length)fail('yingchu_empty_assistant');
  }
  if(body.tools?.some(t=>t.function.name!=='inspect_context'))fail('yingchu_tool_not_allowed');
  for(const tool of body.tools||[]) {
    const p=tool.function.parameters;
    tool.function.parameters={...p,required:p.required??[],additionalProperties:p.additionalProperties??false};
  }
  body.tenantId=settings.tenant_id;
  for(const [option,field] of [['project_id','projectId'],['user_id','userId']]) {
    if(settings[option]!==undefined) {
      if(!Number.isSafeInteger(settings[option])||settings[option]<1)fail('yingchu_invalid_identity');
      body[field]=settings[option];
    }
  }
  if(settings.reasoning_effort!==undefined) {
    if(!['low','high','max'].includes(settings.reasoning_effort))fail('yingchu_unverified_reasoning');
    body.reasoning_effort=settings.reasoning_effort;
  }
  return body;
}

// Offline transport injection only. The runner never supplies a transport: no key/env can activate live calls.
// Production transport requires approval, tenant/SK and the published model's complete tool continuation contract.
export async function createStream({model_id,provider_options={}},transport) {
  if(transport!==undefined&&typeof transport!=='function')fail('yingchu_invalid_fixture_transport');
  return (_model,context,options={})=>{
    const message={role:'assistant',content:[],api:'openai-completions',provider:'yingchu-v3',model:model_id,
      usage:{input:0,output:0,cacheRead:0,cacheWrite:0,totalTokens:0,cost:{input:0,output:0,cacheRead:0,cacheWrite:0,total:0}},stopReason:'stop',timestamp:Date.now()};
    const stream=new EventStream(e=>['done','error'].includes(e.type),e=>e.type==='done'?e.message:e.error);
    queueMicrotask(async()=>{
      stream.push({type:'start',partial:message});
      try {
        if(!transport)fail('yingchu_live_not_authorized');
        const body=requestBody(model_id,context,provider_options);
        const timeout=provider_options.timeout_ms??120000;
        if(!Number.isInteger(timeout)||timeout<1||timeout>600000)fail('yingchu_invalid_timeout');
        const response=await transport(ENDPOINT,{method:'POST',redirect:'error',headers:{'Content-Type':'application/json','Accept':'text/event-stream'},
          body:JSON.stringify(body),signal:options.signal?AbortSignal.any([options.signal,AbortSignal.timeout(timeout)]):AbortSignal.timeout(timeout)});
        if(!response.ok)fail('yingchu_http_'+response.status);
        if(!(response.headers.get('content-type')||'').includes('text/event-stream'))fail('yingchu_sse_required');
        const result=await readCompletion(response);
        let marker;try{marker=JSON.parse(result.choices?.[0]?.message?.content||'null');}catch{}
        if(result.dryRun||result.dry_run||marker?.dry_run||marker?.dryRun)fail('yingchu_dry_run_not_learning');
        if(result.model&&result.model!==model_id)fail('yingchu_model_mismatch');
        populate(message,result,model_id);stream.push({type:'done',reason:message.stopReason,message});
      } catch(error) {
        message.stopReason='error';message.errorMessage=/^(yingchu_|relay_)[a-z0-9_]+$/.test(error.message)?error.message:'yingchu_transport_error';
        stream.push({type:'error',reason:'error',error:message});
      }
    });
    return stream;
  };
}
