import test from 'node:test';
import assert from 'node:assert/strict';
import {parseStageResult,stagePrompt,estimateInput} from './stage-contract.mjs';

test('one exact JSON fence is accepted while extra commentary or objects fail',()=>{
  assert.deepEqual(parseStageResult('```json\n{"is_mock":false}\n```'),{is_mock:false});
  assert.deepEqual(parseStageResult('{"is_mock":false}'),{is_mock:false});
  for(const text of ['Result:\n```json\n{}\n```','{}\n{}','```json\n{broken}\n```'])
    assert.throws(()=>parseStageResult(text));
});

test('vision reservation counts images separately without mutating their actual pixels',()=>{
  const context={messages:[{role:'user',content:[{type:'text',text:'请观察'},
    {type:'image',mimeType:'image/jpeg',data:'A'.repeat(200000)},
    {type:'image',mimeType:'image/jpeg',data:'B'.repeat(200000)}]}]};
  const before=JSON.stringify(context),estimated=estimateInput(context,65536);
  assert.ok(estimated>131072&&estimated<140000);
  assert.equal(JSON.stringify(context),before);
  assert.equal(estimateInput(context),Buffer.byteLength(before,'utf8')+1024);
  assert.throws(()=>estimateInput(context,0));
});

test('stage contracts name the task and require full evidence without user approval',()=>{
  assert.match(stagePrompt('revise',{}),/task revise/);
  assert.match(stagePrompt('revise',{}),/observation and comparison/);
  assert.match(stagePrompt('observe',{}),/every fact_index/);
  assert.match(stagePrompt('plan',{}),/Preserve target garment/);
  assert.match(stagePrompt('observe',{}, {focus:'design_presentation'}),/逐张报告/);
  assert.match(stagePrompt('synthesize',{}),/Never merge mutually exclusive SKU lengths/);
  const prompt=stagePrompt('observe',{}, {visual_inputs:{images:[{asset_id:'p:1'},{asset_id:'p:2'}]}},
    {previous_result:{image_evidence:[{asset_ids:['p:1']},{asset_ids:['p:1']}]}});
  assert.match(prompt,/必须精确等于 \["p:1"\]/);
  for(const image_evidence of [null,'bad',{},[null,{asset_ids:42}]] )
    assert.doesNotThrow(()=>stagePrompt('observe',{}, {},{previous_result:{image_evidence}}));
  const revised=stagePrompt('revise',{}, {style:{support_products:['seed']},
    observation:{product_id:'new-product'},comparison:{product_id:'new-product'}},{previous_result:{}});
  assert.match(revised,/\["seed","new-product"\]/);
  assert.match(revised,/商品ID:图片序号/);
});

test('reviewed references remain hypotheses and full-frame count is not hardcoded',()=>{
  const prompt=stagePrompt('observe',{}, {presentation_contract:{version:2},visual_inputs:{selection_review:{images:[]}}});
  assert.match(prompt,/不照抄筛查理由/);
  assert.match(prompt,/不同子风格分别描述/);
  assert.match(prompt,/原参数、性能、价格/);
  assert.doesNotMatch(prompt,/四张图片|四个来源/);
});
