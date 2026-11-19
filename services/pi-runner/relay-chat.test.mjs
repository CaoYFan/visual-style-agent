import test from 'node:test';
import assert from 'node:assert/strict';
import {createStream,requestBody,readCompletion,usageReceipt,BASE_URL} from './providers/relay-chat.mjs';

const fixtureKey='relay_secret_that_looks_like_an_error_code';
process.env.VSA_RELAY_API_KEY=fixtureKey;
process.env.VSA_RELAY_LIVE_ENABLED='1';
const context={systemPrompt:'Return JSON',messages:[{role:'user',content:[
  {type:'text',text:'Observe'},{type:'image',mimeType:'image/png',data:'aW1hZ2U='}]}],
  tools:[{name:'inspect_context',description:'Read inputs',parameters:{type:'object',properties:{}}}]};
const completion=(message={role:'assistant',content:'{"is_mock":false}'},finish='stop')=>({
  id:'req-fixture',choices:[{index:0,message,finish_reason:finish}],
  usage:{prompt_tokens:20,completion_tokens:5,total_tokens:25,cost:'0.001230',billing_unit:'credit',
    prompt_tokens_details:{cached_tokens:4},completion_tokens_details:{reasoning_tokens:2}}});
const json=data=>new Response(JSON.stringify(data),{headers:{'content-type':'application/json'}});
async function collect(factory,ctx=context,options={}) {
  const events=[];for await(const event of factory({},ctx,options))events.push(event);
  return events.at(-1);
}

test('documented messages, Base64 pixels, tools and omitted temperature',()=>{
  const body=requestBody('configured-model',context);
  assert.equal(body.model,'configured-model');assert.equal(body.messages[1].content[1].image_url.url,'data:image/png;base64,aW1hZ2U=');
  assert.equal(body.tools[0].function.name,'inspect_context');assert.equal(body.tool_choice,'auto');
  assert.equal(body.temperature,undefined);assert.equal(body.response_format,undefined);
  assert.equal(body.stream,false);
});

test('Qwen visual model respects its documented output limit',()=>{
  assert.equal(requestBody('qwen3.5-omni-plus',context,{max_tokens:65536}).max_tokens,65536);
  assert.throws(()=>requestBody('qwen3.5-omni-plus',context,{max_tokens:65537}),/relay_invalid_options/);
});

test('one transport call preserves continuation, usage and request settings',async()=>{
  const calls=[];
  const stream=await createStream({model_id:'configured-model',allow_remote_assets:true,
    provider_options:{base_url:BASE_URL,max_tokens:321}},async(url,options)=>{
    calls.push({url,options});return json(completion({role:'assistant',content:null,reasoning_content:'opaque reasoning',signature:'preserve-signature',
      tool_calls:[{id:'tool-fixture',type:'function',function:{name:'inspect_context',arguments:'{}'}}]},'tool_calls'));
  });
  const event=await collect(stream);
  assert.equal(event.type,'done');assert.equal(event.message.stopReason,'toolUse');assert.equal(calls.length,1);
  const body=JSON.parse(calls[0].options.body);
  assert.equal(body.max_tokens,321);assert.equal(calls[0].options.redirect,'error');
  assert.equal(calls[0].options.headers.Authorization,'Bearer '+fixtureKey);
  const next=requestBody('configured-model',{...context,messages:[...context.messages,event.message,
    {role:'toolResult',toolCallId:'tool-fixture',content:[{type:'text',text:'{}'}]}]});
  assert.equal(next.messages[2].signature,'preserve-signature');assert.equal(next.messages[2].reasoning_content,'opaque reasoning');
  assert.equal(next.messages[3].tool_call_id,'tool-fixture');assert.equal(event.message.relay_usage.cost,'0.001230');
  assert.equal(event.message.relay_usage.billing_unit,'credit');assert.equal(event.message.usage.totalTokens,25);
});

test('live gate and image permission reject before transport',async()=>{
  let called=0;const transport=async()=>{called++;return json(completion());};
  const stream=await createStream({model_id:'configured-model'},transport);
  delete process.env.VSA_RELAY_LIVE_ENABLED;
  try {assert.equal((await collect(stream)).error.errorMessage,'relay_live_disabled');}
  finally {process.env.VSA_RELAY_LIVE_ENABLED='1';}
  assert.equal((await collect(stream)).error.errorMessage,'relay_remote_assets_not_allowed');assert.equal(called,0);
});

test('missing relay tool IDs stay bound across assistant and tool continuation',async()=>{
  const stream=await createStream({model_id:'qwen3.5-omni-plus'},async()=>json(completion({role:'assistant',content:null,
    tool_calls:[{type:'function',function:{name:'inspect_context',arguments:'{}'}}]},'tool_calls')));
  const event=await collect(stream,{messages:[]});
  assert.equal(event.type,'done');
  const id=event.message.content[0].id;
  assert.equal(id,'relay-req-fixture-0');
  const next=requestBody('qwen3.5-omni-plus',{messages:[event.message,
    {role:'toolResult',toolCallId:id,content:[{type:'text',text:'{}'}]}]});
  assert.equal(next.messages[0].tool_calls[0].id,id);
  assert.equal(next.messages[1].tool_call_id,id);
});

test('missing key rejects before transport',async()=>{
  let called=0;const stream=await createStream({model_id:'configured-model'},async()=>{called++;});
  delete process.env.VSA_RELAY_API_KEY;
  try {assert.equal((await collect(stream,{messages:[]})).error.errorMessage,'relay_key_missing');}
  finally {process.env.VSA_RELAY_API_KEY=fixtureKey;}
  assert.equal(called,0);
});

test('unverified endpoint and secret-bearing options are rejected',async()=>{
  await assert.rejects(createStream({model_id:'m',provider_options:{base_url:'https://elsewhere.example/v1'}}),/relay_unverified_endpoint/);
  await assert.rejects(createStream({model_id:'m',provider_options:{api_key:'do-not-store'}}),/relay_unknown_options/);
  assert.throws(()=>requestBody('m',{messages:[{role:'user',content:[{type:'image_url',image_url:{url:'https://elsewhere.example/image'}}]}]}),/relay_unsupported_context_content/);
});

for(const status of [401,403,429,500])test(`HTTP ${status} is not retried or echoed`,async()=>{
  let called=0;
  const stream=await createStream({model_id:'m',allow_remote_assets:true},async()=>{
    called++;return new Response('error '+fixtureKey,{status});
  });
  const event=await collect(stream);assert.equal(event.error.errorMessage,'relay_http_'+status);
  assert.equal(called,1);assert.ok(!JSON.stringify(event).includes(fixtureKey));
});

test('transport errors are redacted and cancellation is forwarded',async()=>{
  const controller=new AbortController();let received;
  const stream=await createStream({model_id:'m',allow_remote_assets:true},async(_url,options)=>{
    received=options.signal;throw Error(fixtureKey);
  });
  const event=await collect(stream,context,{signal:controller.signal});
  assert.equal(event.error.errorMessage,'relay_transport_error');assert.ok(!JSON.stringify(event).includes(fixtureKey));
  controller.abort();assert.equal(received.aborted,true);
});

for(const finish of ['length','content_filter',null])test(`unfinished completion ${finish} cannot succeed`,async()=>{
  const stream=await createStream({model_id:'m',allow_remote_assets:true},async()=>json(completion(undefined,finish)));
  const event=await collect(stream);assert.equal(event.type,'error');assert.equal(event.error.relay_usage.cost,'0.001230');
});

test('SSE handles split UTF-8, CRLF, role, tool arguments, trailing usage and DONE',async()=>{
  const parts=[{id:'sse-fixture',choices:[{index:0,delta:{role:'assistant',content:'中文',tool_calls:[{index:0,id:'call-1',type:'function',function:{name:'inspect_context',arguments:'{'}}]},finish_reason:null}]},
    {choices:[{index:0,delta:{tool_calls:[{index:0,function:{arguments:'}'}}]},finish_reason:'tool_calls'}]},
    {choices:[],usage:{prompt_tokens:3,completion_tokens:2,total_tokens:5,cost:'0.0001',billing_unit:'credit'}}];
  const encoded=new TextEncoder().encode(parts.map(p=>'data: '+JSON.stringify(p)+'\r\n\r\n').join('')+'data: [DONE]\r\n\r\n');
  const body=new ReadableStream({start(controller){for(let i=0;i<encoded.length;i+=7)controller.enqueue(encoded.slice(i,i+7));controller.close();}});
  const result=await readCompletion(new Response(body,{headers:{'content-type':'text/event-stream'}}));
  assert.equal(result.choices[0].message.role,'assistant');assert.equal(result.choices[0].message.content,'中文');
  assert.equal(result.choices[0].message.tool_calls[0].function.arguments,'{}');assert.equal(result.usage.cost,'0.0001');
});

test('SSE errors, missing DONE and oversized replies fail closed',async()=>{
  const sse=text=>new Response(text,{headers:{'content-type':'text/event-stream'}});
  await assert.rejects(readCompletion(sse('data: {"choices":[]}\n\n')),/relay_incomplete_stream/);
  await assert.rejects(readCompletion(sse('data: {"error":{"message":"private"}}\n\n')),/relay_stream_error/);
  await assert.rejects(readCompletion(json({padding:'x'.repeat(4*1024*1024)})),/relay_response_too_large/);
});

test('malformed tool arguments and negative usage are rejected',async()=>{
  const stream=await createStream({model_id:'m',allow_remote_assets:true},async()=>json(completion({role:'assistant',content:null,
    tool_calls:[{id:'bad',type:'function',function:{name:'inspect_context',arguments:'[]'}}]},'tool_calls')));
  assert.equal((await collect(stream)).error.errorMessage,'relay_invalid_tool_arguments');
  assert.throws(()=>usageReceipt({usage:{prompt_tokens:-1}},'m'),/relay_invalid_usage/);
});

test('GLM thinking and JSON object options are explicit and model scoped',async()=>{
 const opts={thinking:{type:'enabled'},reasoning_effort:'high',response_format:{type:'json_object'}};
 const body=requestBody('glm-5.3',{messages:[]},opts);
 assert.deepEqual(body.thinking,opts.thinking);assert.equal(body.reasoning_effort,'high');assert.deepEqual(body.response_format,opts.response_format);
 for(const options of [{thinking:{type:'disabled'}},{reasoning_effort:'medium'},{response_format:{type:'json_schema'}}])
  await assert.rejects(createStream({model_id:'glm-5.3',provider_options:options}),/relay_invalid_/);
 assert.throws(()=>requestBody('qwen3.5-omni-plus',{messages:[]},opts),/relay_invalid_reasoning/);
});

test('GLM tool continuation survives two requests including reasoning and signature',async()=>{
 let calls=0;
 const stream=await createStream({model_id:'glm-5.3',provider_options:{reasoning_effort:'max'}},async(_url,options)=>{
  const body=JSON.parse(options.body);calls++;
  if(calls===1)return json(completion({role:'assistant',content:null,reasoning_content:'opaque',signature:'sig',tool_calls:[{id:'g1',type:'function',function:{name:'inspect_context',arguments:'{}'}}]},'tool_calls'));
  assert.equal(body.messages.at(-2).signature,'sig');assert.equal(body.messages.at(-2).reasoning_content,'opaque');assert.equal(body.messages.at(-1).tool_call_id,'g1');
  return json(completion({role:'assistant',content:'{"result":"done"}'}));
 });
 const first=await collect(stream,{messages:[]});
 const second=await collect(stream,{messages:[first.message,{role:'toolResult',toolCallId:'g1',content:[{type:'text',text:'{}'}]}]});
 assert.equal(second.type,'done');assert.equal(calls,2);assert.equal(second.message.relay_usage.reasoning_tokens,2);
});

test('usage subtotals and totals cannot claim impossible values',()=>{
 for(const usage of [{prompt_tokens:1,prompt_tokens_details:{cached_tokens:2}},{completion_tokens:1,completion_tokens_details:{reasoning_tokens:2}},{prompt_tokens:1,completion_tokens:2,total_tokens:9}])
  assert.throws(()=>usageReceipt({usage},'glm-5.3'),/relay_invalid_usage/);
});

test('SSE full-message snapshots preserve the complete answer without duplicating deltas',async()=>{
 const sse=parts=>new Response(parts.map(p=>'data: '+JSON.stringify(p)+'\n\n').join('')+'data: [DONE]\n\n',{headers:{'content-type':'text/event-stream'}});
 for(const partial of ['', '{"ok":']) {
  const parts=[{choices:[{index:0,delta:{role:'assistant',content:partial,reasoning_content:'not an answer'}}]},
   {id:'snapshot',choices:[{index:0,message:{role:'assistant',content:'{"ok":true}'},finish_reason:'stop'}]},
   {choices:[],usage:{prompt_tokens:3,completion_tokens:5,total_tokens:8}}];
  const data=await readCompletion(sse(parts));assert.equal(data.choices[0].message.content,'{"ok":true}');
  assert.equal(data.relay_diagnostics.delta_content_chars,partial.length);assert.equal(data.relay_diagnostics.snapshot_content_chars,11);
  assert.equal(data.usage.total_tokens,8);
 }
 await assert.rejects(readCompletion(sse([{choices:[{index:0,delta:{role:'assistant',content:'wrong'}}]},
  {choices:[{index:0,message:{role:'assistant',content:'{"ok":true}'},finish_reason:'stop'}]}])),/relay_conflicting_snapshot/);
 const reasoning=await readCompletion(sse([{choices:[{index:0,delta:{role:'assistant',reasoning_content:'opaque'},finish_reason:'stop'}]}]));
 assert.equal(reasoning.choices[0].message.content,'');assert.equal(reasoning.relay_diagnostics.reasoning_chars,6);
});

test('full tool snapshots finish partial arguments without duplicated calls',async()=>{
 const parts=[{choices:[{index:0,delta:{role:'assistant',tool_calls:[{index:0,id:'t1',type:'function',function:{name:'inspect_context',arguments:'{'}}]}}]},
 {choices:[{index:0,message:{role:'assistant',content:null,tool_calls:[{id:'t1',type:'function',function:{name:'inspect_context',arguments:'{}'}}]},finish_reason:'tool_calls'}]}];
 const sse=new Response(parts.map(p=>'data: '+JSON.stringify(p)+'\n\n').join('')+'data: [DONE]\n\n',{headers:{'content-type':'text/event-stream'}});
 const d=await readCompletion(sse);assert.equal(d.choices[0].message.tool_calls.length,1);assert.equal(d.choices[0].message.tool_calls[0].function.arguments,'{}');
 assert.equal(d.relay_diagnostics.message_frames,1);
});
