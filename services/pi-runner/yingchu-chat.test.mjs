import test from 'node:test';
import assert from 'node:assert/strict';
import {requestBody,createStream,ENDPOINT} from './providers/yingchu-chat.mjs';
const context={systemPrompt:'fixed stage',messages:[{role:'user',content:[{type:'text',text:'fixed inputs'}]}],tools:[{name:'inspect_context',description:'read context',parameters:{type:'object',properties:{}}}]};
const settings={tenant_id:42,reasoning_effort:'high',max_tokens:500};
const sse=(content,model='glm-5.3')=>new Response('data: '+JSON.stringify({model,choices:[{index:0,delta:{role:'assistant',content},finish_reason:'stop'}],usage:{prompt_tokens:2,completion_tokens:3,total_tokens:5}})+'\n\ndata: [DONE]\n\n',{headers:{'content-type':'text/event-stream'}});
async function run(options,transport,ctx=context) {const fn=await createStream({model_id:'glm-5.3',provider_options:options},transport);const result=await fn({},ctx).result();if(result.stopReason==='error')throw Error(result.errorMessage);return result;}
test('V3 tenant and mandatory streaming envelope without undocumented injected options',()=>{
 const body=requestBody('glm-5.3',context,settings);assert.equal(body.tenantId,42);assert.equal(body.stream,true);assert.equal(body.reasoning_effort,'high');assert.equal(body.tools[0].function.name,'inspect_context');assert.equal(body.stream_options,undefined);
});
for(const [name,opts] of Object.entries({missing_tenant:{},bad_tenant:{tenant_id:0},unknown_option:{...settings,api_key:'do-not-echo'},bad_reasoning:{...settings,reasoning_effort:'extreme'},bad_tokens:{...settings,max_tokens:131073}}))
 test(name,()=>assert.throws(()=>requestBody('glm-5.3',context,opts)));
test('no image and no unregistered tool can reach text provider',()=>{
 assert.throws(()=>requestBody('glm-5.3',{...context,messages:[{role:'user',content:[{type:'image',mimeType:'image/jpeg',data:'YQ=='}]}]},settings),/text_only/);
 assert.throws(()=>requestBody('glm-5.3',{...context,tools:[{name:'image_generate',parameters:{}}]},settings),/tool_not_allowed/);
});
test('tool call IDs and complete reasoning continuation are retained',()=>{
 const original={role:'assistant',content:null,reasoning_content:'opaque thinking',signature:'opaque signature',tool_calls:[{id:'one',type:'function',function:{name:'inspect_context',arguments:'{}'}}]};
 const body=requestBody('glm-5.3',{...context,messages:[...context.messages,{role:'assistant',relay_continuation:original},{role:'toolResult',toolCallId:'one',content:[{type:'text',text:'{}'}]}]},settings);
 assert.deepEqual(body.messages[2],original);assert.equal(body.messages[3].tool_call_id,'one');
});
test('no credential or environment flag can enable real transport in offline adapter',async()=>{
 const previous=globalThis.fetch;globalThis.fetch=()=>assert.fail('network forbidden');
 try{await assert.rejects(run(settings),/yingchu_live_not_authorized/);}finally{globalThis.fetch=previous;}
});
test('injected memory transport handles SSE and usage without reading a key',async()=>{
 const message=await run(settings,async(url,options)=>{assert.equal(url,ENDPOINT);assert.equal(options.redirect,'error');assert.equal(options.headers.Authorization,undefined);return sse('{"ok":true}');});
 assert.equal(message.content[0].text,'{"ok":true}');assert.equal(message.relay_usage.total_tokens,5);
});
for(const status of [401,403,429])test('HTTP '+status+' no retry',async()=>{let calls=0;await assert.rejects(run(settings,async()=>{calls++;return new Response('private provider text',{status});}),new RegExp('yingchu_http_'+status));assert.equal(calls,1);});
test('dry-run or wrong model is never real learning evidence',async()=>{
 await assert.rejects(run(settings,async()=>sse('{"dry_run":true}')),/dry_run_not_learning/);
 await assert.rejects(run(settings,async()=>sse('{}','other')),/model_mismatch/);
});
