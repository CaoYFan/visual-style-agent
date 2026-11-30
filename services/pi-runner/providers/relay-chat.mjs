import { EventStream } from '@earendil-works/pi-ai/compat';

export const BASE_URL='https://relay-station.czyfwpla.cn/v1';
const MAX_BYTES=4*1024*1024;
class RelayError extends Error {}
const failure=code=>new RelayError(code);
const integer=(value,min,max)=>Number.isInteger(value)&&value>=min&&value<=max;

function content(parts) {
  if(typeof parts==='string')return parts;
  if(!Array.isArray(parts))throw failure('relay_invalid_context');
  return parts.map(part=>{
    if(part.type==='text')return {type:'text',text:part.text};
    if(part.type==='image'&&['image/png','image/jpeg','image/webp'].includes(part.mimeType)&&
       typeof part.data==='string'&&/^[A-Za-z0-9+/]+={0,2}$/.test(part.data))
      return {type:'image_url',image_url:{url:`data:${part.mimeType};base64,${part.data}`}};
    throw failure('relay_unsupported_context_content');
  });
}

export function requestBody(model,context,settings={}) {
  if(Object.keys(settings).some(k=>!['base_url','max_tokens','stream','timeout_ms','reasoning_effort','thinking','response_format','temperature'].includes(k)))throw failure('relay_unknown_options');
  const glm=model==='glm-5.3';
  if(settings.temperature!==undefined&&(!glm||!Number.isFinite(settings.temperature)||settings.temperature<0||settings.temperature>0.2))throw failure('relay_invalid_temperature');
  if(settings.reasoning_effort!==undefined) {
    if(!glm||!['low','high','max'].includes(settings.reasoning_effort))throw failure('relay_invalid_reasoning');
  }
  if(settings.thinking!==undefined&&(!glm||JSON.stringify(settings.thinking)!=='{"type":"enabled"}'))throw failure('relay_invalid_thinking');
  if(settings.response_format!==undefined) {
    const format=settings.response_format;
    const jsonSchema=format?.type==='json_schema'&&Object.keys(format).every(k=>['type','json_schema'].includes(k))&&
      typeof format.json_schema?.name==='string'&&/^[a-zA-Z0-9_-]{1,64}$/.test(format.json_schema.name)&&
      format.json_schema.schema?.type==='object'&&Object.keys(format.json_schema).every(k=>['name','schema'].includes(k));
    if(!jsonSchema&&(!glm||JSON.stringify(format)!=='{"type":"json_object"}'))throw failure('relay_invalid_response_format');
  }
  const messages=[];
  if(context.systemPrompt)messages.push({role:'system',content:context.systemPrompt});
  for(const message of context.messages) {
    if(message.role==='user')messages.push({role:'user',content:content(message.content)});
    else if(message.role==='assistant') {
      if(message.relay_continuation)messages.push(structuredClone(message.relay_continuation));
      else {
        const row={role:'assistant',content:message.content.filter(p=>p.type==='text').map(p=>p.text).join('')||null};
        const calls=message.content.filter(p=>p.type==='toolCall');
        if(calls.length)row.tool_calls=calls.map(p=>({id:p.id,type:'function',function:{name:p.name,arguments:JSON.stringify(p.arguments)}}));
        messages.push(row);
      }
    } else if(message.role==='toolResult') {
      if(message.content.some(p=>p.type!=='text'))throw failure('relay_unsupported_tool_content');
      messages.push({role:'tool',tool_call_id:message.toolCallId,content:message.content.map(p=>p.text).join('\n')});
    } else throw failure('relay_invalid_context_role');
  }
  const body={model,messages,max_tokens:settings.max_tokens??4096,stream:settings.stream??false};
  for(const key of ['reasoning_effort','thinking','response_format','temperature'])if(settings[key]!==undefined)body[key]=structuredClone(settings[key]);
  if(!integer(body.max_tokens,1,model==='qwen3.5-omni-plus'?65536:128000)||typeof body.stream!=='boolean')throw failure('relay_invalid_options');
  if(body.stream)body.stream_options={include_usage:true};
  if(context.tools?.length) {
    body.tools=context.tools.map(tool=>({type:'function',function:{name:tool.name,description:tool.description,parameters:tool.parameters}}));
    body.tool_choice='auto';
  }
  return body;
}

export function usageReceipt(data,model) {
  if(!data.usage)return undefined;
  const usage=data.usage,result={model};
  if(typeof usage!=='object'||Array.isArray(usage))throw failure('relay_invalid_usage');
  if(typeof data.id==='string')result.request_id=data.id.slice(0,200);
  for(const key of ['prompt_tokens','completion_tokens','total_tokens']) {
    if(usage[key]!==undefined) {
      if(!integer(usage[key],0,1_000_000_000))throw failure('relay_invalid_usage');
      result[key]=usage[key];
    }
  }
  for(const [key,value] of [['cached_tokens',usage.prompt_tokens_details?.cached_tokens],['reasoning_tokens',usage.completion_tokens_details?.reasoning_tokens]]) {
    if(value!==undefined) {
      if(!integer(value,0,1_000_000_000))throw failure('relay_invalid_usage');
      result[key]=value;
    }
  }
  if(result.cached_tokens>result.prompt_tokens||result.reasoning_tokens>result.completion_tokens||
     (result.total_tokens!==undefined&&result.prompt_tokens!==undefined&&result.completion_tokens!==undefined&&result.total_tokens!==result.prompt_tokens+result.completion_tokens))throw failure('relay_invalid_usage');
  if(usage.cost!==undefined) {
    const cost=String(usage.cost);
    if(!/^[0-9]{1,18}(?:\.[0-9]{1,18})?$/.test(cost))throw failure('relay_invalid_usage');
    result.cost=cost;
  }
  if(usage.billing_unit!==undefined) {
    if(typeof usage.billing_unit!=='string'||usage.billing_unit.length>200)throw failure('relay_invalid_usage');
    result.billing_unit=usage.billing_unit;
  }
  return result;
}

export async function readCompletion(response) {
  const streaming=(response.headers.get('content-type')||'').includes('text/event-stream');
  if(!streaming&&!(response.headers.get('content-type')||'').includes('application/json'))throw failure('relay_invalid_content_type');
  const decoder=new TextDecoder();let size=0,text='',done=false;
  const result={choices:[{message:{role:'assistant',content:''},finish_reason:null}]};
  const diagnostics={streaming,frames:0,delta_frames:0,message_frames:0,delta_content_chars:0,snapshot_content_chars:0,reasoning_chars:0};
  const calls=new Map();let dataLines=[];
  function frame() {
    if(!dataLines.length)return;
    const raw=dataLines.join('\n');dataLines=[];
    if(raw==='[DONE]'){done=true;return;}
    if(done)throw failure('relay_data_after_done');
    let part;try{part=JSON.parse(raw);}catch{throw failure('relay_invalid_json');}
    diagnostics.frames++;
    if(part.error)throw failure('relay_stream_error');
    for(const key of ['id','model','usage'])if(part[key]!=null)result[key]=part[key];
    const choice=part.choices?.find(c=>c.index===0);
    if(!choice)return;
    const row=result.choices[0],delta=choice.delta||{};
    if(choice.delta)diagnostics.delta_frames++;
    diagnostics.delta_content_chars+=typeof delta.content==='string'?delta.content.length:0;
    diagnostics.reasoning_chars+=typeof delta.reasoning_content==='string'?delta.reasoning_content.length:0;
    if(choice.finish_reason)row.finish_reason=choice.finish_reason;
    for(const [key,value] of Object.entries(delta)) {
      if(key==='role') {
        if(value!=='assistant')throw failure('relay_invalid_context_role');
        row.message.role=value;
      } else if(key==='tool_calls') {
        for(const call of value) {
          if(!integer(call.index,0,100))throw failure('relay_invalid_tool_call');
          const old=calls.get(call.index)||{type:'function',function:{name:'',arguments:''}};
          if(call.id)old.id=call.id;
          if(call.type)old.type=call.type;
          if(call.function?.name)old.function.name+=call.function.name;
          if(call.function?.arguments)old.function.arguments+=call.function.arguments;
          calls.set(call.index,old);
        }
      } else if(typeof value==='string')row.message[key]=(row.message[key]||'')+value;
      else if(value!==null)row.message[key]=value;
    }
    // Some compatible gateways finish an SSE reply with a full message.
    // Reconcile a snapshot with its prefix; never concatenate it twice or
    // reinterpret reasoning_content as the final answer.
    if(choice.message) {
      diagnostics.message_frames++;
      const snapshot=choice.message;
      if(snapshot.role!=='assistant'||snapshot.content!=null&&typeof snapshot.content!=='string')throw failure('relay_invalid_completion');
      if(typeof snapshot.content==='string') {
        if(!snapshot.content.startsWith(row.message.content||''))throw failure('relay_conflicting_snapshot');
        diagnostics.snapshot_content_chars+=snapshot.content.length;
        row.message.content=snapshot.content;
      }
      if(snapshot.tool_calls) {
        if(!Array.isArray(snapshot.tool_calls)||calls.size>snapshot.tool_calls.length)throw failure('relay_conflicting_tool_snapshot');
        for(const [index,call] of snapshot.tool_calls.entries()) {
          const previous=calls.get(index);
          if(previous&&(previous.id&&previous.id!==call.id||previous.type!==call.type||
            !call.function?.name?.startsWith(previous.function.name)||!call.function?.arguments?.startsWith(previous.function.arguments)))throw failure('relay_conflicting_tool_snapshot');
          calls.set(index,structuredClone(call));
        }
      }
      for(const [key,value] of Object.entries(snapshot))if(!['content','tool_calls'].includes(key))row.message[key]=structuredClone(value);
    }
  }
  for await(const chunk of response.body) {
    size+=chunk.byteLength;if(size>MAX_BYTES)throw failure('relay_response_too_large');
    text+=decoder.decode(chunk,{stream:true});
    if(streaming) {
      let end;
      while((end=text.indexOf('\n'))>=0) {
        const line=text.slice(0,end).replace(/\r$/,'');text=text.slice(end+1);
        if(!line)frame();else if(line.startsWith('data:'))dataLines.push(line.slice(5).replace(/^ /,''));
      }
    }
  }
  text+=decoder.decode();
  if(!streaming) {
    try{return {...JSON.parse(text),relay_diagnostics:{streaming:false,response_bytes:size}};}catch{throw failure('relay_invalid_json');}
  }
  if(text.startsWith('data:'))dataLines.push(text.slice(5).trimStart());
  frame();
  if(!done)throw failure('relay_incomplete_stream');
  if(calls.size)result.choices[0].message.tool_calls=[...calls.entries()].sort((a,b)=>a[0]-b[0]).map(([,value])=>value);
  result.relay_diagnostics={...diagnostics,response_bytes:size,finish_reason:result.choices[0].finish_reason};
  return result;
}

export function populate(message,data,model) {
  message.relay_usage=usageReceipt(data,model);
  message.relay_diagnostics={...data.relay_diagnostics,finish_reason:data.choices?.[0]?.finish_reason,
    content_chars:typeof data.choices?.[0]?.message?.content==='string'?data.choices[0].message.content.length:0};
  const row=data.choices?.[0],raw=structuredClone(row?.message);
  if(data.error||raw?.role!=='assistant')throw failure('relay_invalid_completion');
  if(!['stop','tool_calls'].includes(row.finish_reason))throw failure('relay_unfinished_completion');
  if(raw.refusal)throw failure('relay_refusal');
  if(raw.content!=null&&typeof raw.content!=='string')throw failure('relay_invalid_completion');
  if(raw.content)message.content.push({type:'text',text:raw.content});
  const ids=new Set();
  for(const [index,call] of (raw.tool_calls||[]).entries()) {
    // This relay's Qwen backend omits tool IDs. Bind a missing ID to the
    // provider response and preserve it in the assistant continuation.
    if((call.id==null||call.id==='')&&typeof data.id==='string'&&data.id)
      call.id=`relay-${data.id.slice(0,160)}-${index}`;
    if(call.type!=='function'||typeof call.id!=='string'||!call.id||ids.has(call.id)||typeof call.function?.name!=='string')
      throw failure('relay_invalid_tool_call_'+JSON.stringify({type:call.type==='function',id:typeof call.id==='string'&&Boolean(call.id),duplicate:ids.has(call.id),name:typeof call.function?.name==='string'}));
    ids.add(call.id);
    let args;try{args=JSON.parse(call.function.arguments);}catch{throw failure('relay_invalid_tool_arguments');}
    if(!args||Array.isArray(args)||typeof args!=='object')throw failure('relay_invalid_tool_arguments');
    message.content.push({type:'toolCall',id:call.id,name:call.function.name,arguments:args});
  }
  if((row.finish_reason==='tool_calls')!==Boolean(ids.size))throw failure('relay_inconsistent_tool_completion');
  message.stopReason=ids.size?'toolUse':'stop';message.relay_continuation=raw;
  message.responseId=typeof data.id==='string'?data.id:undefined;
  const receipt=message.relay_usage||{};
  message.usage.input=Math.max(0,(receipt.prompt_tokens||0)-(receipt.cached_tokens||0));
  message.usage.output=receipt.completion_tokens||0;message.usage.cacheRead=receipt.cached_tokens||0;
  message.usage.totalTokens=receipt.total_tokens??(receipt.prompt_tokens||0)+(receipt.completion_tokens||0);
  if(receipt.reasoning_tokens!==undefined)message.usage.reasoning=receipt.reasoning_tokens;
  // Monetary receipts retain their billing unit in relay_usage; pi cost zeros are unpriced placeholders.
}

export async function createStream({model_id,provider_options={},allow_remote_assets=false},transport=globalThis.fetch) {
  requestBody(model_id,{messages:[]},provider_options);
  const base=new URL(provider_options.base_url||BASE_URL);
  if(base.href.replace(/\/$/,'')!==BASE_URL)throw failure('relay_unverified_endpoint');
  if(typeof model_id!=='string'||!model_id.trim()||model_id.length>200)throw failure('relay_invalid_model');
  const timeout=provider_options.timeout_ms??30000;
  if(!integer(timeout,1,600000))throw failure('relay_invalid_timeout');
  return (_model,context,options={})=>{
    const message={role:'assistant',content:[],api:'openai-completions',provider:'relay-station',model:model_id,
      usage:{input:0,output:0,cacheRead:0,cacheWrite:0,totalTokens:0,cost:{input:0,output:0,cacheRead:0,cacheWrite:0,total:0}},
      stopReason:'stop',timestamp:Date.now()};
    const stream=new EventStream(e=>['done','error'].includes(e.type),e=>e.type==='done'?e.message:e.error);
    queueMicrotask(async()=>{
      stream.push({type:'start',partial:message});
      try {
        if(process.env.VSA_RELAY_LIVE_ENABLED!=='1')throw failure('relay_live_disabled');
        const token=process.env.VSA_RELAY_API_KEY?.trim();
        if(!token)throw failure('relay_key_missing');
        const body=requestBody(model_id,context,provider_options);
        if(!allow_remote_assets&&body.messages.some(m=>Array.isArray(m.content)&&m.content.some(p=>p.type==='image_url')))throw failure('relay_remote_assets_not_allowed');
        const signals=[AbortSignal.timeout(timeout)];if(options.signal)signals.push(options.signal);
        const response=await transport(BASE_URL+'/chat/completions',{method:'POST',redirect:'error',
          headers:{'Content-Type':'application/json','Authorization':'Bearer '+token},body:JSON.stringify(body),signal:AbortSignal.any(signals)});
        if(!response.ok) {
          if(response.body)await response.body.cancel().catch(()=>{});
          throw failure('relay_http_'+response.status);
        }
        populate(message,await readCompletion(response),model_id);
        stream.push({type:'done',reason:message.stopReason,message});
      } catch(error) {
        message.stopReason=options.signal?.aborted?'aborted':'error';
        message.errorMessage=error instanceof RelayError?error.message:'relay_transport_error';
        stream.push({type:'error',reason:message.stopReason,error:message});
      } finally {stream.end();}
    });
    return stream;
  };
}
