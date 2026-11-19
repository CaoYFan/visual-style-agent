import test from 'node:test';
import assert from 'node:assert/strict';
import {requestBody} from './providers/relay-chat.mjs';
import {stagePrompt} from './stage-contract.mjs';

test('one output schema reaches the prompt and optional provider schema without rewriting',()=>{
  const schema={type:'object',properties:{role:{type:'string',enum:['detail','unknown']}},required:['role'],additionalProperties:false};
  for(const model of ['glm-5.3','qwen3.5-omni-plus']) {
    const format={type:'json_schema',json_schema:{name:'observe_collection',schema}};
    const body=requestBody(model,{systemPrompt:stagePrompt('observe_collection',schema),messages:[]},{response_format:format});
    assert.deepEqual(body.response_format.json_schema.schema,schema);
    assert.ok(body.messages[0].content.includes(JSON.stringify(schema)));
    assert.throws(()=>requestBody(model,{messages:[]},{response_format:{...format,unexpected:true}}),/invalid_response_format/);
  }
});

test('field patch prompt requires every feedback ID and forbids whole-package replacement',()=>{
  const prompt=stagePrompt('patch_style',{type:'object'});
  assert.ok(prompt.includes('Every feedback_items.feedback_id'));
  assert.ok(prompt.includes('do not regenerate the style'));
});

test('token context retains actual framing and tool schemas without copying image bytes',async()=>{
  const {tokenContext}=await import('./token-context.mjs');
  const original={systemPrompt:'真实指令',messages:[{role:'user',content:[{type:'text',text:'观察'},
    {type:'image',mimeType:'image/jpeg',data:'A'.repeat(100000)}]}],tools:[{name:'tool',parameters:{type:'object'}}]};
  const before=JSON.stringify(original),saved=tokenContext(original);
  assert.equal(JSON.stringify(original),before);
  assert.equal(saved.messages[0].content[1].data,undefined);
  assert.equal(saved.messages[0].content[0].text,'观察');
  assert.deepEqual(saved.tools,original.tools);
});
