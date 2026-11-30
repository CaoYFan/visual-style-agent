// Real pi loop; the default StreamFn is a deterministic, explicitly MOCK provider.
import { Agent } from '@earendil-works/pi-agent-core';
import { EventStream } from '@earendil-works/pi-ai/compat';
import { Type } from 'typebox';
import { createInterface } from 'node:readline';
import { pathToFileURL } from 'node:url';
import { visualFixture, example } from './visual-fixtures.mjs';
import { stagePrompt,parseStageResult,estimateInput } from './stage-contract.mjs';
import { tokenContext } from './token-context.mjs';

const input = createInterface({ input: process.stdin });
const pending = new Map();
let nextId = 0;
let active;
const send = value => process.stdout.write(JSON.stringify(value) + '\n');
function ask(type, body) {
  const id = String(++nextId);
  return new Promise((resolve, reject) => {
    pending.set(id, {resolve, reject});
    send({type, id, ...body});
  });
}

const emptyUsage = {input:0,output:0,cacheRead:0,cacheWrite:0,totalTokens:0,
  cost:{input:0,output:0,cacheRead:0,cacheWrite:0,total:0}};
function streamMessage(message) {
  const stream = new EventStream(e => ['done','error'].includes(e.type),
    e => e.type === 'done' ? e.message : e.error);
  queueMicrotask(() => {
    stream.push({type:'start',partial:message});
    if (message.stopReason === 'error' || message.stopReason === 'aborted') {
      stream.push({type:'error',reason:message.stopReason,error:message});
    } else stream.push({type:'done',reason:message.stopReason,message});
    stream.end();
  });
  return stream;
}
function message(content, stopReason='stop') {
  return {role:'assistant',content,api:'openai-responses',provider:'mock',model:'mock-style-v1',
    usage:structuredClone(emptyUsage),stopReason,timestamp:Date.now()};
}

function mockResult(task, p, lastTool) {
  if(task.startsWith('visual_'))return visualFixture(task,p);
  const mock = {is_mock:true};
  switch (task) {
    case 'category_infer': return {...mock,category:'无法判断'};
    case 'platform_repair': return {...mock,explanation:'模拟模型未提供平台修复建议',files:[]};
    case 'plan_set': return {...mock,source_product_id:p.source_product_id,slots:p.sequence.map((r,i)=>({id:'mock-slot-'+i,position:i+1,title:r.title || 'MOCK image slot',
      source_occurrence_ids:[r.occurrence_id],template_asset_id:r.template_asset_id || p.recipes[0].source_asset_id,recipe_id:r.recipe_id || p.recipes[0].id,
      brief:'MOCK single-image fixture; not real visual acceptance',required_target_views:['front'],blocked_reason:'',adaptation:'MOCK fixed target color; not real product evidence'}))};
    case 'evaluate_set': return {...mock,passed:false,checks:p.rows.flatMap(r=>['coverage','order','style_consistency','product_consistency'].map(aspect=>({
      slot_id:r.slot_id,aspect,status:'uncertain',evidence_asset_ids:[r.slot_id],observation:'MOCK overview cannot establish real visual quality'})))};
    case 'observe_palette': return {...mock,frames:p.frames.map(r=>({asset_id:r.asset_id,is_color_card:false,
      belongs_to_target:'uncertain',colors:[],matched_variants:[],arrangement:'',evidence:'MOCK fixture only',uncertain:['MOCK palette unverified']})),
      variants:[],uncertain:['MOCK is not evidence of actual color options']};
    case 'organize_collection': return {...mock,sections:[{title:'MOCK full-album section',
      occurrence_ids:p.sequence.map(r=>r.occurrence_id),scope:'common',colors:[],reason:'MOCK fixture only'}],
      color_roles:p.colors.map(color=>({color,role:'unknown',evidence_asset_ids:[p.frames.find(f=>f.colors.includes(color)).asset_id],reason:'MOCK unverified'})),
      shared_modules:[],uncertain:['MOCK structure is not visual acceptance']};
    case 'observe_collection': return {...mock,frames:p.frames.map(r=>({asset_id:r.asset_id,
      role:'flatlay',scene:'MOCK plain studio',colors:[],arrangement:'MOCK fixture only',
      detail_scope:'not_applicable',shared_colors:[],evidence:'MOCK synthetic observation',
      uncertain:['MOCK does not establish real garment colors or sharing']}))};
    case 'observe': return {...mock,product_id:p.product.id,asset_ids:p.visual_inputs?p.visual_inputs.images.map(r=>r.asset_id):[p.product.id],
      facts:['MOCK fixture: product identity preserved','MOCK fixture: teal background and soft side lighting'],
      image_evidence:p.visual_inputs?[{fact_index:0,asset_ids:p.visual_inputs.images.slice(0,2).map(r=>r.asset_id)},{fact_index:1,asset_ids:p.visual_inputs.images.slice(2).map(r=>r.asset_id)}]:[],
      ...(p.presentation_contract?{presentation:p.visual_inputs.images.map(r=>({asset_id:r.asset_id,frame_type:'product',
        garments:[{x:0.2,y:0.1,width:0.6,height:0.8}],models:[],labels:[],uncertain:['MOCK synthetic geometry; not a real image measurement'],
        ...(p.presentation_contract.version===2?{classification:{image_role:'flatlay',scene:'plain_studio',palette:'neutral',rendering:'photo',
          reason:'MOCK classification fixture, not real visual analysis',core:['garment_scale','background'],exceptions:[]}}:{})}))}:{})};
    case 'initialize': return {...mock,validation_status:'mock_only',support_products:[p.observation.product_id],
      rules:['product','lighting','layout','detail','outfit'].map((dimension,i)=>({
        id:`r${i+1}`,layer:i===0?'category':i>2?'task_recipe':'brand_visual',dimension,
        instruction:`MOCK ${dimension}: preserve target identity; use synthetic studio reference ${i+1}`,
        evidence:[p.observation.product_id],exceptions:[]}))};
    case 'choose': return {...mock,product_id:p.candidates[0].id,reason:'MOCK same brand/category; ordered distinct fixture'};
    case 'compare': return {...mock,product_id:p.observation.product_id,
      supported:p.style.rules.filter(r=>!(p.observation.product_id==='ref03'&&r.dimension==='layout')).map(r=>r.id),
      conflicts:p.observation.product_id==='ref03'?['r3']:[]};
    case 'revise': {
      const s=structuredClone(p.style), id=p.comparison.product_id;
      s.support_products=[...new Set([...s.support_products,id])];
      for(const rule of s.rules) {
        if(p.comparison.supported.includes(rule.id))rule.evidence=[...new Set([...rule.evidence,id])];
        if(p.comparison.conflicts.includes(rule.id))rule.exceptions=[...new Set([...rule.exceptions,`${id}: MOCK layout exception`])];
      }
      return s;
    }
    case 'refine_style': return {...mock,upsert_rules:[],remove_rules:[],rationale:'MOCK incremental no-change fixture; no visual acceptance'};
    case 'patch_style': return {...mock,operations:p.feedback_items.map(f=>({op:'reject',feedback_id:f.feedback_id,reason:'MOCK fixture does not claim a real feedback implementation'}))};
    case 'synthesize': return p.compilation_contract?{...structuredClone(p.style),rules:p.style.rules.map(r=>({...r,
      instruction:'MOCK compiler fixture: preserve target; use selected reference relationships',evidence:p.style.support_products,exceptions:[]}))}:structuredClone(p.style);
    case 'analyze_target': return {...mock,facts:[p.target_asset?'MOCK target image inspected':'MOCK concept brief inspected'],
      preserve:p.mode==='concept_design'?[]:['structure','color','pattern','logo']};
    case 'author': return {...mock,name:'synthetic-studio-style',instructions:
      '# Synthetic Studio Style\n\nMOCK ONLY — no real brand was analyzed.\n\n'+
      p.style.rules.map(r=>`- ${r.id}: ${r.instruction}`).join('\n')+
      '\n\nLoad references/style.json and recipes.json, inspect target, select rules, call image.generate, check outputs.\n'+
      (p.feedback?`\nRevision request: ${p.feedback}\n`:''),
      recipes:p.compilation_contract?p.templates.slice(0,16).map((t,i)=>({id:'mock-recipe-'+i,name:'MOCK source-bound recipe',substyle:'MOCK',
        image_role:t.classification?.image_role||'flatlay',source_asset_id:t.asset_id,rule_ids:p.style.rules.map(r=>r.id),
        applicability:'MOCK fixture only',exclusions:['Not real visual analysis'],fixed_relationships:{source:t.asset_id},variables:{product:'Mock target'},prompt:'MOCK preserve {product}'})):
        [{id:'hero',task:'product_art',rule_ids:p.style.rules.map(r=>r.id),preserve:['structure','color','pattern','logo'],change:['background','lighting','layout']}]};
    case 'plan': return {...mock,prompt:'MOCK render using loaded skill: '+p.loaded.instructions+
      '\nTask: '+p.brief+'\nFeedback: '+(p.feedback||'')+'\nRepairs: '+JSON.stringify(p.repair_context||null),
      rule_ids:p.recipe?.rule_ids||p.loaded.style.rules.map(r=>r.id),width:p.width,height:p.height,count:p.count,
      ...(p.controlled_selection?{presentation:structuredClone(p.controlled_selection.presentation)}:p.presentation_contract?{presentation:{source_asset_id:p.loaded.presentation.templates[0].asset_id,
        garments:p.loaded.presentation.templates[0].garments,models:[],labels:[],adaptations:['MOCK product-only framing']}}:{})};
    case 'generate': return lastTool.details;
    case 'evaluate': return {...mock,passed:true,issues:['MOCK QA only; visual quality is unvalidated'],findings:[]};
    case 'evaluate_style': return {...mock,findings:Object.keys(p.style_card.weights).map(dimension=>({dimension,status:'uncertain',reference_observation:'MOCK source fixture',output_observation:'MOCK output; no real style judgment',repair:''}))};
    default: throw new Error(`Unsupported model task: ${task}`);
  }
}

async function run(req) {
  if(req.protocol_version !== 1)throw new Error('protocol_version mismatch');
  if(req.learning_only&&req.task==='generate')throw new Error('learning_only_generation_disabled');
  let modelCalls=0,toolCalls=0,currentCall=null,inputEstimate=0;
  const abort = new AbortController();
  const mockOutput=last=>{
    const result=mockResult(req.task,req.payload,last);
    const storeRules=req.task==='synthesize' && req.payload.store_rule_contract?.version===2;
    if(storeRules && !req.learning_optimization)result.rules=result.rules.map(r=>example(r,0));
    if(!req.learning_optimization || req.task.startsWith('visual_'))return result;
    if(result.rules) {
      const dimension=req.payload.optimization_chunk;
      if(req.task==='synthesize'&&dimension)result.rules=[0,1].map(i=>({
        ...result.rules[0],id:`${dimension}-${i+1}`,dimension,
        instruction:`MOCK ${dimension} distinct rule ${i+1}; not real visual evidence`,
        evidence:req.payload.style.support_products}));
      if(storeRules && dimension){
        result.rules=[0,1,2].map(i=>example({...result.rules[0],id:dimension+'-'+(i+1)},i));
      }
      for(const rule of result.rules) {
        rule.type='visual_style';rule.scope=rule.evidence.length>=2?'general':'product_specific';
      }
      result.missing_dimensions=['product','lighting','layout','detail','outfit'].filter(d=>!result.rules.some(r=>r.dimension===d));
      result.missing_layers=['brand_visual','category','task_recipe'].filter(l=>!result.rules.some(r=>r.layer===l));
    }
    if(req.task==='author'&&req.payload.optimization_chunk)result.recipes=result.recipes.slice(0,3).map(r=>({...r,id:req.payload.optimization_chunk+'-'+r.id}));
    return result;
  };
  let customStream;
  if(req.provider_module) {
    const module = await import(pathToFileURL(req.provider_module).href);
    customStream = await module.createStream({task:req.task,payload:req.payload,model_id:req.model_id,
      response_schema:req.response_schema,image_resources:req.image_resources,
      provider_options:req.provider_options||{},allow_remote_assets:req.allow_remote_assets===true});
    if(typeof customStream!=='function')throw new Error('createStream must return a StreamFn');
  }
  const tools = [
    {name:'inspect_context',label:'Inspect task inputs',description:'Read the fixed stage input data',
      parameters:Type.Object({}),execute:async()=>({content:[{type:'text',text:JSON.stringify(req.payload)}],details:req.payload})},
    {name:'image_generate',label:'Generate image',description:'Call the registered image backend under Python budget control',
      parameters:Type.Object({}),execute:async()=>{
        if(req.task!=='generate')throw new Error('Image tool is not permitted for this task');
        return await ask('tool_request',{tool:'image.generate',stage_run_id:req.stage_run_id});
      }},
  ];
  const allowed = req.task==='generate' ? ['image_generate'] :
    (['platform_repair','category_infer'].includes(req.task)||req.task.startsWith('visual_')||req.learning_optimization||['observe_collection','observe_palette','organize_collection','evaluate_style'].includes(req.task)||req.payload.compilation_contract?.version===1||req.payload.controlled_selection||req.payload.controlled_selection_hash||req.task==='observe'&&req.payload.presentation_contract?.version===2||req.provider_module&&['plan','evaluate'].includes(req.task)) ? [] : ['inspect_context'];
  const agent = new Agent({
    initialState:{model:{id:req.model_id,name:req.model_id,api:'openai-responses',provider:'mock',
      baseUrl:'',input:req.model_role==='text'?['text']:['text','image'],reasoning:req.model_id==='glm-5.3',contextWindow:32768,maxTokens:4096,
      cost:{input:0,output:0,cacheRead:0,cacheWrite:0}},
      systemPrompt:stagePrompt(req.task,req.response_schema,req.payload,req.validation_feedback)+
        (req.task==='synthesize' && req.payload.store_rule_contract?.version===2 ?
          ' 店铺 Skill 专项契约优先于通用规则条数。'+req.payload.store_rule_contract.instruction : ''),
      tools:tools.filter(t=>allowed.includes(t.name))},
    toolExecution:'sequential',
    beforeToolCall:async ({toolCall})=>{
      if(!allowed.includes(toolCall.name))return {block:true,reason:'Tool is not allowed'};
      if(++toolCalls>req.max_tool_calls)throw new Error('stage_tool_budget_exceeded');
      await ask('reserve',{kind:'tool_calls',stage_run_id:req.stage_run_id});
    },
    streamFn:async (model,context,options)=>{
      try {
        if(++modelCalls>req.max_model_requests)throw new Error('stage_model_budget_exceeded');
        currentCall=null;
        inputEstimate=estimateInput(context,req.image_token_reservation);
        const call=req.budget_namespace?`${req.budget_namespace}:${modelCalls}`:null;
        await ask('reserve',{kind:'model_requests',stage_run_id:req.stage_run_id,call_id:call,input_estimate:inputEstimate,output_cap:req.max_output_tokens||4096,
          ...(req.capture_token_context?{actual_context:tokenContext(context)}:{})});
        currentCall=call;
        if(customStream)return await customStream(model,context,options);
        const last=context.messages.at(-1);
        if(!allowed.length)return streamMessage(message([{type:'text',text:JSON.stringify(mockOutput(last))}]));
        if(last?.role!=='toolResult')return streamMessage(message([
          {type:'toolCall',id:`tool-${modelCalls}`,name:allowed[0],arguments:{}}
        ],'toolUse'));
        return streamMessage(message([{type:'text',text:JSON.stringify(mockOutput(last))}]));
      } catch(error) {
        return streamMessage({...message([],'error'),errorMessage:String(error.message||error)});
      }
    },
  });
  active = {agent,abort};
  agent.subscribe(event=>{
    if(event.type==='message_end'&&event.message?.role==='assistant'&&currentCall) {
      if(!customStream)event.message.relay_usage={model:req.model_id,prompt_tokens:inputEstimate,completion_tokens:Math.min(req.max_output_tokens||4096,Math.ceil(JSON.stringify(event.message.content).length/4))};
      event={...event,model_call_id:currentCall};
    }
    send({type:'event',stage_run_id:req.stage_run_id,event});
  });
  const timer=setTimeout(()=>{
    abort.abort();agent.abort();
    for(const p of pending.values())p.reject(new Error('stage_timeout'));
    pending.clear();
  },req.timeout_seconds*1000);
  try {
    const text=req.task==='category_infer'?JSON.stringify(req.payload):JSON.stringify({payload:req.payload,image_resources:req.image_resources,
      ...(req.validation_feedback?{validation_feedback:req.validation_feedback,instruction:'Correct the rejected previous result using the actual images and the exact local validation error. Do not replace evidence with assumptions.'}:{})});
    if(['visual_measure','observe_collection','observe_palette','evaluate_style'].includes(req.task)||req.payload.quality_contract||req.payload.presentation_contract?.version===2) {
      const content=[{type:'text',text}];
      for(const [index,image] of (req.images||[]).entries())
        content.push({type:'text',text:'IMAGE EVIDENCE '+JSON.stringify(req.image_resources[index])},image);
      await agent.prompt({role:'user',content,timestamp:Date.now()});
    } else await agent.prompt(text,req.images||[]);
    const last=[...agent.state.messages].reverse().find(m=>m.role==='assistant');
    if(!last||['error','aborted'].includes(last.stopReason))throw new Error(last?.errorMessage||'No final response');
    if(last.stopReason==='length')throw new Error('stage_output_truncated');
    const resultText=last.content.filter(c=>c.type==='text').map(c=>c.text).join('');
    const result=parseStageResult(resultText);
    send({type:'result',status:'succeeded',stage_run_id:req.stage_run_id,result,
      usage:{model_requests:modelCalls,tool_calls:toolCalls},is_mock:!customStream});
  } finally {clearTimeout(timer);active=null;}
}

input.on('line',line=>{
  let req;
  try {req=JSON.parse(line);} catch {send({type:'fatal',error:'Invalid JSONL'});return;}
  if(req.type==='reply') {
    const entry=pending.get(req.id);pending.delete(req.id);
    if(entry)req.ok?entry.resolve(req.result):entry.reject(new Error(req.error));
  } else if(req.type==='cancel') {
    active?.agent.abort();
    for(const entry of pending.values())entry.reject(new Error('cancelled'));
    pending.clear();
  } else if(req.type==='start'&&!active) {
    run(req).catch(error=>send({type:'result',status:'failed',stage_run_id:req.stage_run_id,error:String(error.message||error)}));
  }
});
input.on('close',()=>{active?.agent.abort();process.exit(0);});
send({type:'ready',protocol_version:1,engine:'pi-agent-core',pinned_version:'0.80.10'});
