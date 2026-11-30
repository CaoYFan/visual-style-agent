'use strict';
const $=id=>document.getElementById(id);
const escape=value=>String(value??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const labels={queued:'等待执行',running:'运行中',waiting_input:'等待处理',waiting_confirmation:'等待审核',completed:'已完成',failed:'执行失败',cancelled:'已取消',succeeded:'已完成',blocked:'已暂停',pending:'未开始',match:'相符',mismatch:'存在差异',uncertain:'无法确认',not_applicable:'不适用'};
const reasons={production_selection:'请选择主参考模板与制作方式',target_mask:'请补充商品遮罩',clean_background:'请补充干净背景',label_overflow:'标签超出版位，需要缩短文案',provider_capability:'所选能力尚未验证，请切换制作方式',label_font:'标签字体尚未配置',label_design:'标签设计参数需要核对',repair_limit:'已达局部返修上限，请检查结果',confirmation:'请核对图片后明确接受、修改或拒绝',quality_uncertain:'细节待人工核对',learning_review:'请审核学习规则包',target_input:'请补充自己的商品图',target_selection:'请确认目标商品图',needs_revision:'请检查图片并提供修改要求',quality_evidence:'质检证据待复核',model_budget_exceeded:'预算不足，执行已暂停',model_budget_unknown:'有用量待核对',image_pending:'图片任务正在执行',uncertain_external:'外部结果待核对',image_assets:'图片素材待准备',platform_restricted:'平台限制详情访问，自动采集已暂停；请等待恢复后人工核验',platform_detail_missing:'商品详情缺失，自动采集已暂停；请人工核验原商品',login:'登录状态待恢复',platform_budget:'账号正在休息',image_failed:'图片服务返回失败',provider_disabled:'真实服务尚未启用',image_auth:'服务凭据待配置'};
const taskNames={production_input:'冻结制作模板',composition:'本机图层合成',evaluate_style:'独立风格观察',seed:'初始学习',reference:'参考商品学习',package:'规则包编译',task_input:'补充目标商品',review:'制作审核',notify:'结果通知',wait:'等待确认',learning_review:'学习包审核',changes:'制作返修',learning_changes:'学习返修',observe:'商品观察',initialize:'初始规则',choose:'参考选择',compare:'证据比较',revise:'规则修订',synthesize:'规则归纳',author:'规则包编写',analyze_target:'目标商品分析',plan:'制作规划',generate:'图片制作',evaluate:'质量检查'};
let token='',snapshot=null,selected=null,current=null,filter='all',controller=null,refreshTimer=null,action=null,config=null,detailVersion=0;
const imageRoleNames={hero:'主图',worn:'上身图',flatlay:'平铺图',detail:'细节图'};
const sceneNames={plain_studio:'纯色棚拍',gradient_studio:'渐变棚拍',snow:'雪景',forest:'树林',metallic:'金属空间',indoor_lifestyle:'室内生活场景',other:'其他场景',unknown:'待确认场景'};
const styleNames={composition:'服装占比与构图',model:'模特站位与姿态',labels:'标签与排版',background:'背景与配色',lighting:'光影与后期',detail:'细节与信息组织'};
let productionData=null;
const reviewDrafts=new Map();
Object.assign(reasons,{production_start:'预检通过，等待启动确认',image_set_review:'请完成套图质检',redo_limit_reached:'已达到返修上限',unsupported_platform:'未配置该平台的采集器',page_unviewable:'看不到商品页面'});
let blobs=[];const number=n=>Number(n||0).toLocaleString('zh-CN');
function notice(message){$('notice').textContent=message;$('notice').hidden=!message;}
async function api(path,body,version){const headers={Authorization:'Bearer '+token};if(body!==undefined){headers['Content-Type']='application/json';headers['Idempotency-Key']=crypto.randomUUID();if(version!==undefined)headers['If-Match']=String(version);}
const response=await fetch(path,{method:body===undefined?'GET':'POST',headers,body:body===undefined?undefined:JSON.stringify(body)});const data=await response.json();if(!response.ok)throw Error(data.error||'请求未完成');return data;}
const badge=status=>`<span class="badge ${escape(status)}">${escape(labels[status]||status)}</span>`;
function entries(){if(!snapshot)return [];const brands=new Map(snapshot.tasks.map(t=>[t.id,t]));return [...snapshot.runs.map(r=>({...r,title:brands.get(r.task_id)?.name||brands.get(r.task_id)?.brand_id||r.id,readonly:false})),...snapshot.standalone_jobs.map(r=>({...r,title:(r.name||'独立执行')+' · '+r.id,readonly:true}))];}
function renderList(){const list=entries();const counts=[['全部任务',list.length],['正在执行',list.filter(r=>['running','queued'].includes(r.status)).length],['等待处理',list.filter(r=>['waiting_input','waiting_confirmation','failed'].includes(r.status)).length],['已完成',list.filter(r=>r.status==='completed').length]];$('metrics').innerHTML=counts.map(([label,n])=>`<div class="metric"><b>${n}</b><span>${label}</span></div>`).join('');const query=$('search').value.toLocaleLowerCase();const shown=list.filter(r=>(r.title+' '+r.id).toLocaleLowerCase().includes(query)&&(filter==='all'||filter==='pending'&&['waiting_input','waiting_confirmation','failed'].includes(r.status)||filter==='running'&&['queued','running'].includes(r.status)));
$('task-list').innerHTML=shown.length?shown.map(r=>`<button class="task-card ${selected===r.id?'selected':''}" data-run="${escape(r.id)}"><span class="row"><strong>${escape(r.title)}</strong>${badge(r.status)}</span><span class="small">${escape(reasons[r.reason]||r.reason||'按顺序推进')}</span></button>`).join(''):'<div class="empty"><p>没有符合条件的任务</p></div>';
$('pending').innerHTML=snapshot.pending.length?snapshot.pending.map(p=>`<div class="pending-row"><span><b>${escape(p.run_id||p.item_id)}</b><br>${escape(reasons[p.reason]||p.reason||p.status)}</span>${p.run_id?`<button data-run="${escape(p.run_id)}">查看任务</button>`:`<div class="actions">${(p.actions||[]).filter(a=>['identify','replace_link','retry_validation'].includes(a)).map(a=>`<button data-item="${escape(p.item_id)}" data-kind="${a}">${{identify:'补充身份',replace_link:'更换链接',retry_validation:'重新校验'}[a]}</button>`).join('')}</div>`}</div>`).join(''):'<p class="muted">当前没有需要处理的事项。</p>';}
async function load(){snapshot=await api('/v1/snapshot');if(!selected){const requested=new URLSearchParams(location.search).get('run');selected=entries().find(row=>row.id===requested)?.id||entries()[0]?.id;}renderList();if(selected)await selectRun(selected,false);const health=await api('/v1/health');if(health.production_worker!=='running')notice('当前服务未启用内置执行器；任务进度由独立 Worker 推进。');}
async function image(url,img){try{const response=await fetch(url,{headers:{Authorization:'Bearer '+token}});if(!response.ok)throw Error('图片不可用');const blob=URL.createObjectURL(await response.blob());if(img.isConnected){blobs.push(blob);img.src=blob;}else URL.revokeObjectURL(blob);}catch{img.alt='图片暂时不可用，请刷新后重试';}}
function actionButton(type,label,extra=''){return `<button data-action="${type}" ${extra}>${label}</button>`;}
const collectionActions={retry_collection:['retry','授权优先续采'],restart_collection:['restart','授权从头采集'],skip_collection:['skip','跳过并继续队列']};
async function selectRun(id,updateList=true){const row=entries().find(r=>r.id===id);if(!row)return;selected=id;const version=++detailVersion;const detail=await api(row.readonly?'/v1/standalone/'+encodeURIComponent(id):'/v1/runs/'+encodeURIComponent(id));if(version!==detailVersion)return;current=detail;current.readonly=row.readonly;current.title=row.title;if(updateList)renderList();for(const url of blobs)URL.revokeObjectURL(url);blobs=[];const budget=current.model_budget?.total_tokens,review=current.reviews?.find(r=>r.status==='pending'),learning=current.learning_reviews?.find(r=>r.status==='pending');const rootNodes=(current.nodes||[]).filter(n=>!n.parent);const images=(current.artifacts||[]).filter(a=>['target','image'].includes(a.kind)).sort((a,b)=>(a.kind==='target'?0:1)-(b.kind==='target'?0:1));let controls='';
if(!row.readonly&&!current.command_pending){if(current.status==='waiting_confirmation'&&review)controls+=actionButton('approve','接受这张图片')+actionButton('changes','要求修改')+actionButton('reject','拒绝结果');
if(current.reason==='learning_review'&&current.skill_review_url)controls+='<a href="'+escape(current.skill_review_url)+'">打开 Skill 审核页</a>';
else if(current.reason==='learning_review'&&learning)controls+=actionButton('approve-learning','接受学习包')+actionButton('changes-learning','返修学习包')+actionButton('reject-learning','拒绝学习包');
if(['production_selection','target_mask','clean_background','provider_capability','label_overflow','label_design','label_font'].includes(current.reason))controls+=actionButton('production','选择模板与制作方式');
if(['target_input','target_selection'].includes(current.reason))controls+=actionButton('target','补充我的商品图');if(current.reason==='needs_revision')controls+=actionButton('feedback','提交修改要求');if(current.reason==='quality_evidence')controls+=actionButton('resume','重新核验同一张图');
for(const op of current.external_operations||[]){if(op.status==='running'&&op.external_id)controls+=actionButton('query','查询原图片任务',`data-stage="${escape(op.stage)}"`);else if(op.status==='running'&&op.can_recover_submission)controls+=actionButton('recover','恢复原提交',`data-stage="${escape(op.stage)}" data-operation="${escape(op.operation_id)}"`);}
if(current.collection_recovery_actions){
for(const type of current.collection_recovery_actions){if(collectionActions[type])controls+=actionButton(type,collectionActions[type][1]);}
controls+=actionButton('cancel','仅取消任务（不解锁账号）');
if(current.collection_recovery_actions.includes('inspect_platform_restriction'))controls+='<p class="small">请在专用浏览器核验原商品，并用本机核验入口确认后刷新。</p>';
}else if(!['completed','cancelled'].includes(current.status))controls+=actionButton('cancel','取消任务');}
const displayedReview=review||current.reviews?.at(-1);const evaluation=displayedReview?.bundle?.run?.evaluation;const requirements=displayedReview?.bundle?.run?.quality_contract?.requirements||[];const names={identity:'商品身份',color:'颜色',structure:'结构',markings:'已有标识',presentation:'背景与构图',text:'新增文字',...Object.fromEntries(requirements.map(r=>[r.id,r.instruction]))};
$('detail').innerHTML=`<div class="detail-head"><div><h2>${escape(current.title)}</h2><div class="small">${escape(id)}</div></div>${badge(current.status)}</div><div class="budget"><div class="budget-label"><strong>Token 用量</strong><span>${number(budget?.used)} / ${budget?.ceiling==null?'历史策略':number(budget.ceiling)}</span></div><progress max="${budget?.ceiling||1000000}" value="${Math.min(budget?.used||0,budget?.ceiling||1000000)}" aria-label="Token 使用进度"></progress><span class="small">已预留 ${number(budget?.reserved)} · ${budget?.remaining==null?'历史额度未追溯更改':'剩余 '+number(budget.remaining)}${current.is_mock||current.config?.execution==='mock'?' · MOCK 演示':''}</span></div><p>${escape(reasons[current.reason]||current.reason||'当前流程正在按顺序推进。')}</p>${current.command_pending?'<p class="small">操作已保存，等待执行器处理。</p>':''}${row.readonly?'<p class="small">历史独立执行记录在此只读展示。</p>':''}<div class="actions">${controls}</div>${learning&&!current.production_start?`<section class="section-block"><h3>待审核学习包</h3><p class="small">${learning.snapshot?.style?.rules?.length||0} 条规则 · 版本 ${learning.snapshot?.artifact?.revision||''}</p><ul>${(learning.snapshot?.style?.rules||[]).map(r=>`<li>${escape(r.id)} · ${escape(r.instruction)}</li>`).join('')}</ul></section>`:''}${images.length&&!current.image_set_review&&!displayedReview?.bundle?.run?.controlled_selection?`<section class="section-block"><h3>目标与制作结果</h3><div class="result-grid">${images.map(a=>`<figure><img data-image="${escape(a.url)}" alt="${a.kind==='target'?'目标商品原图':'模型实际生成的商品图片'}"><figcaption>${a.kind==='target'?'目标商品原图':'生成结果 · 尚需核对商品细节'}</figcaption></figure>`).join('')}</div></section>`:''}${evaluation?`<section class="section-block"><h3>质量核验</h3><p class="small">自动检查${evaluation.passed?'通过；仅作辅助，纽扣、开合与标识仍需人工对照确认':'有差异或无法确认的细节，请对照图片核验'}。</p>${evaluation.checks?.length?`<div class="table-wrap"><table class="checks"><thead><tr><th>检查项</th><th>目标观察</th><th>输出观察</th><th>结果</th></tr></thead><tbody>${evaluation.checks.map(c=>`<tr><td>${escape(names[c.aspect]||c.aspect)}</td><td>${escape(c.target_observation)}</td><td>${escape(c.output_observation)}</td><td>${escape(labels[c.status])}</td></tr>`).join('')}</tbody></table></div>`:`<ul>${(evaluation.issues||[]).map(t=>`<li>${escape(t)}</li>`).join('')}</ul>`}</section>`:''}<section class="section-block"><div class="section-title"><h3>节点进度</h3><span class="small">${rootNodes.filter(n=>n.status==='succeeded').length} / ${rootNodes.length} 已完成</span></div><ol class="node-list">${rootNodes.map(n=>`<li class="node"><span class="dot ${escape(n.status)}"></span><div><strong>${escape(taskNames[n.metadata?.task||n.metadata?.node||n.node_key.split('/').pop()]||'流程节点')}</strong><div class="small">${n.elapsed_ms==null?'':(n.elapsed_ms/1000).toFixed(1)+' 秒 · '}${escape(reasons[n.reason]||n.reason||'')}</div><details><summary>查看尝试与用量</summary><pre>${escape(JSON.stringify({node:n.node_key,attempt:n.attempt,model:n.metadata?.model_id,usage:n.usage,error:n.error},null,2))}</pre>${childNodes(n.node_key)}</details></div>${badge(n.status)}</li>`).join('')||'<li class="small">尚未开始执行</li>'}</ol></section><section class="section-block"><button id="show-evidence">查看已学习的图片与顺序</button><div id="evidence"></div></section>`;
renderV2Review(learning);renderControlled(displayedReview);const comparison=$('style-comparison'),firstSection=$('detail').querySelector('.section-block');if(comparison&&firstSection!==comparison)firstSection.before(comparison);for(const img of $('detail').querySelectorAll('[data-image]'))image(img.dataset.image,img);}

// 启动前展示只读预估；超出上限时明确提示，不会自动放宽。
function estimateText(estimate){
  if(!estimate)return '<p class="small">暂无用量预估（未配置预测或模型价格）。</p>';
  if(estimate.error)return `<p class="small">用量预估不可用：${escape(estimate.error)}</p>`;
  const total=estimate.total,limits=estimate.limits;
  return `<p data-estimate>预计 ${number(total.tokens)} Token · ${number(total.requests)} 次请求 · ${escape(total.amount)} ${escape(estimate.currency)}（上限 ${number(limits.tokens)} Token / ${escape(limits.amount)} ${escape(estimate.currency)}）</p>
    ${estimate.within_limits?'':'<p class="small"><b>预估超出本次上限，请调整配置后再启动。</b></p>'}<p class="small">${escape(estimate.note)}</p>`;
}
function renderV2Review(learning){
  if(!current.production_start)return;
  const run=current,base='/v1/runs/'+encodeURIComponent(run.id);
  const artifact=sha=>base+'/artifacts/'+encodeURIComponent(sha);
  const params=run.production_start;
  const review=run.image_set_review;
  const original=run.artifacts.find(asset=>asset.kind==='target');
  const delivery=run.image_set_deliveries?.find(row=>row.human_accepted);
  const approved=run.accepted_learning?.at(-1);
  const skill=approved&&run.store_skill_exports?.find(row=>row.source_artifact_sha256===approved.sha256);
  const summary=value=>value?`<p>${escape(value.naming)}</p><ul>${value.rules.map(rule=>`<li>${escape(rule.certainty)} · ${escape(rule.instruction)}（商品 ${rule.evidence.map(escape).join('、')}）</li>`).join('')}</ul>
    ${value.albums.length?`<details><summary>样本图序</summary>${value.albums.map(album=>`<p>商品 ${escape(album.product)} · ${album.roles.map(escape).join(' → ')}</p>`).join('')}</details>`:''}`:'';
  const section=document.createElement('section');section.className='section-block';
  if(run.reason==='production_start'){
    section.innerHTML=`<h3>确认启动</h3><p>${params.mode==='A'?'只出 Skill':'Skill 与商品套图'} · ${params.products} 个商品 · 合计 ${number(params.total_tokens)} Token · 最多返修 ${params.max_redo_rounds} 轮</p>${estimateText(params.estimate)}<p>Skill 名称 ${escape(run.store_skill_name_preview||'待采集确认')}</p><button type="button" data-start>确认启动</button>`;
  }else if(review){
    section.innerHTML=`<h3>第 ${review.revision} 轮套图质检</h3><p>P7 ${review.passed?'通过':'有待核对项'}。请根据实际结果提交人工结论。</p>
      ${original?`<div class="result-grid"><figure><img data-image="${artifact(original.sha256)}" alt="用户商品原图"><figcaption>用户商品原图</figcaption></figure></div>`:''}
      <details><summary>查看 Skill 规则与命名</summary>${summary(review.skill)}</details>
      <form data-set-review><div class="result-grid">${review.slots.map(slot=>`<figure>
        ${slot.image_sha256?`<img data-image="${artifact(slot.image_sha256)}" alt="${escape(slot.title)}">`:''}
        <figcaption><b>${slot.position} · ${escape(slot.title)}</b><p>${escape(slot.blocked_reason||slot.rule)}</p>
        ${slot.issues.map(issue=>`<p>${escape(issue)}</p>`).join('')}
        ${slot.checks.length?`<details><summary>P7 检查</summary><ul>${slot.checks.map(check=>`<li>${escape({coverage:'图位覆盖',order:'图序',style_consistency:'风格',product_consistency:'商品保真'}[check.aspect])} · ${escape(labels[check.status]||check.status)} · ${escape(check.observation)}</li>`).join('')}</ul></details>`:''}
        ${slot.image_sha256?`<label>返修原因 <select name="${escape(slot.id)}"><option value="">不返修</option>${['保真','美工排版','模特站位'].map(reason=>`<option>${reason}</option>`).join('')}</select></label>`:''}</figcaption></figure>`).join('')}</div>
        <label>补充意见 <textarea name="feedback" maxlength="10000"></textarea></label>
        <div class="actions"><button value="approve" ${review.slots.some(slot=>slot.image_sha256)?'':'disabled'}>整体通过</button><button value="changes">返修选中图位</button><button value="reject">不通过，结束任务</button></div>
      </form>`;
  }else if(delivery||skill){
    section.innerHTML=`<h3>已验收</h3><button type="button" data-download>下载${delivery?'套图与 Skill':' Skill'}</button>`;
  }else if(learning){
    const lint=learning.snapshot.store_skill_lint;
    const issues=lint?.issues||[];
    const groups=(learning.snapshot.consolidation_receipt||[]).flatMap(r=>r.groups||[]);
    const merged=groups.length?`<details><summary>合并记录（${number(groups.length)} 组）</summary><ul>${groups.map(group=>`<li>${group.rule_ids.map(escape).join('、')} · ${escape(Object.entries(group.params).map(([k,v])=>k+' '+v.join('–')).join('，')||'未涉及数值参数')}</li>`).join('')}</ul></details>`:'';
    section.innerHTML=`<h3>Skill 质检摘要</h3>${lint?`<p>内容检查 · ${number(lint.errors)} 项错误 · ${number(issues.filter(i=>i.level==='warning').length)} 项提醒 · 自动修复 ${number(learning.snapshot.auto_revisions?.length||0)} 轮</p><ul>${issues.map(i=>`<li>${escape(i.message)}</li>`).join('')}</ul>`:''}${merged}${summary(learning.snapshot.store_skill?.summary)}`;
  }else return;
  const readable=skill || learning?.snapshot?.store_skill || learning?.snapshot?.artifact;
  if(readable){
    const details=document.createElement('details'),heading=document.createElement('summary'),host=document.createElement('div');
    heading.textContent='查看 Skill 目录';
    details.append(heading,host);section.append(details);
    details.addEventListener('toggle',()=>{if(details.open && !host.childElementCount){
      mountSkillDirectory(host,file=>api(artifact(readable.sha256)+'?file='+encodeURIComponent(file)));
    }});
  }
  $('detail').querySelector('.detail-head').after(section);
  async function submit(path,payload){
    if(run.command_pending)return;
    const controls=[...section.querySelectorAll('button:not(:disabled)')];for(const control of controls)control.disabled=true;
    try{await api(base+path,payload,run.version);if(review)reviewDrafts.delete(review.hash);await load();}
    catch(error){notice(error.message);for(const control of controls)control.disabled=false;}
  }
  section.querySelector('[data-start]')?.addEventListener('click',()=>submit('/production-start',{}));
  const form=section.querySelector('[data-set-review]');
  if(form){
    for(const control of form.querySelectorAll('select,textarea'))control.value=reviewDrafts.get(review.hash)?.[control.name]||'';
    form.addEventListener('input',()=>reviewDrafts.set(review.hash,Object.fromEntries(new FormData(form))));
  }
  form?.addEventListener('submit',event=>{
    event.preventDefault();const button=event.submitter,decision={action:button.value,hash:review.hash,feedback:event.currentTarget.elements.feedback.value};
    if(decision.action==='changes'){
      decision.slots=Object.fromEntries([...event.currentTarget.querySelectorAll('select')].filter(input=>input.value).map(input=>[input.name,input.value]));
      if(!Object.keys(decision.slots).length){notice('请为要返修的图位选择原因');return;}
    }else if(decision.action==='approve'&&[...event.currentTarget.querySelectorAll('select')].some(input=>input.value)){
      notice('还有已标记返修的图位，请先提交返修或清空原因');return;
    }
    submit('/image-set-reviews/'+encodeURIComponent(review.id)+'/decision',decision);
  });
  section.querySelector('[data-download]')?.addEventListener('click',async()=>{
    try{
      const asset=delivery||skill,response=await fetch(artifact(asset.sha256),{headers:{Authorization:'Bearer '+token}});
      if(!response.ok)throw Error('下载文件不可用');
      const download=document.createElement('a');download.href=URL.createObjectURL(await response.blob());blobs.push(download.href);
      download.download=delivery?'image-set.zip':skill.name+'.zip';download.click();
    }catch(error){notice(error.message);}
  });
}
async function showEvidence(){const data=await api('/v1/runs/'+encodeURIComponent(selected)+'/learning-inputs');$('evidence').innerHTML=`<p class="small">共 ${data.selected_images} 张入模选图；这不代表完整相册均已分析。</p>`+data.items.map(p=>`<div class="evidence-product"><h3>${escape(p.product_id)}</h3><p class="small">${p.coverage?`采集 ${p.coverage.collected_images} 张 · 学习 ${p.coverage.selected_images} 张 · 未选 ${p.coverage.unselected_images} 张`:'历史选样，未记录全册统计'}</p><div class="evidence-grid">${p.images.map(i=>`<figure><img data-image="${escape(i.preview_url)}" alt="${escape(p.product_id)} 的 ${escape(i.role)} 学习选图"><figcaption>${escape(i.role)} · 原顺序 ${i.source_order}</figcaption></figure>`).join('')}</div></div>`).join('');for(const img of $('evidence').querySelectorAll('[data-image]'))image(img.dataset.image,img);}
function openAction(type,button){if(type==='production'){openProduction().catch(e=>notice(e.message));return;}action={type,run:current,stage:button?.dataset.stage,operation:button?.dataset.operation};const titles={approve:'接受这张图片',changes:'要求修改图片',reject:'拒绝制作结果','approve-learning':'接受学习包','changes-learning':'返修学习包','reject-learning':'拒绝学习包',target:'补充自己的商品图',feedback:'提交修改要求',cancel:'取消当前任务',query:'查询原图片任务',recover:'恢复原提交',resume:'重新核验同一图片'};$('action-title').textContent=titles[type]||'处理任务';$('action-description').textContent=type==='recover'?'使用已冻结的原请求和同一幂等键恢复，不创建新的请求身份。':type==='approve'?'请先核对商品外观与已有标识。接受图片与接受学习包相互独立。':type==='cancel'?'停止本地后续执行；已提交到外部的请求可能仍继续，后续需按原任务核对。':'决定将绑定当前任务版本与审核快照。';renderAssessment(type==='approve'?current.reviews?.find(r=>r.status==='pending')?.bundle?.run?.style_card:null);$('feedback').value='';$('target-file').value='';$('file-row').hidden=type!=='target';$('item-fields').hidden=type!=='identify';$('action-error').textContent='';$('action-dialog').showModal();}
async function upload(file){if(!file)throw Error('请选择商品图片');if(file.size>5_000_000)throw Error('图片请控制在 5MB 内');const data=await new Promise((resolve,reject)=>{const reader=new FileReader();reader.onload=()=>resolve(String(reader.result).split(',')[1]);reader.onerror=reject;reader.readAsDataURL(file);});return api('/v1/assets',{data:data});}
$('action-form').addEventListener('submit',async event=>{event.preventDefault();const button=event.submitter;button.disabled=true;try{const {type,run}=action;if(action.item){const note=$('feedback').value.trim();let body={};if(type==='identify'){if(!$('item-brand').value.trim()||!$('item-category').value.trim())throw Error('请填写品牌和品类');body={brand:{namespace:'user',name:$('item-brand').value.trim()},category:$('item-category').value.trim()};if($('item-product').value.trim())body.product_id=$('item-product').value.trim();}if(type==='replace_link'){if(!note)throw Error('请在说明中填写新链接');body={value:note};}const verb={identify:'identify',replace_link:'replace-link',retry_validation:'retry-validation'}[type];await api('/v1/items/'+encodeURIComponent(action.item.item_id)+'/'+verb,body,action.item.version);$('action-dialog').close();await load();return;}const base='/v1/runs/'+encodeURIComponent(run.id);const note=$('feedback').value.trim();let path,body={};if(['approve','changes','reject'].includes(type)){const review=run.reviews.find(r=>r.status==='pending');path=base+'/reviews/'+encodeURIComponent(review.id)+'/decision';body={action:type,hash:review.hash,feedback:note};if(type==='approve'&&review.bundle.run.style_card)body.assessment=readAssessment(review.bundle.run.style_card,note);if(type==='changes'&&!note)throw Error('请填写具体修改要求');}
else if(type.endsWith('-learning')){const review=run.learning_reviews.find(r=>r.status==='pending');const verb=type.split('-')[0];if(verb==='changes'&&!note)throw Error('请填写需要返修的学习规则');path=base+'/learning-reviews/'+encodeURIComponent(review.id)+'/decision';body={action:verb,hash:review.hash,feedback:note};}
else if(collectionActions[type]){path=base+'/collection-recovery';body={action:collectionActions[type][0]};}
else if(type==='target'){const asset=await upload($('target-file').files[0]);path=base+'/inputs';body={target_asset:asset.id};}
else if(type==='feedback'){if(!note)throw Error('请填写修改要求');path=base+'/inputs';body={feedback:note};}
else if(type==='query'||type==='recover'){path=base+'/reconcile';body={stage:action.stage,note:note||'用户在工作台请求核对原图片任务'};if(type==='recover')body.recover_submission=action.operation;}
else path=base+'/'+(type==='cancel'?'cancel':'resume');await api(path,body,run.version);$('action-dialog').close();notice('操作已保存，等待执行。');await load();}catch(error){$('action-error').textContent=error.message;}finally{button.disabled=false;}});
function productionV2(){return $('workflow-v2').checked||config?.production_workflow_version===2;}
function syncCreateMode(){
  $('v2-fields').hidden=!productionV2();
  $('own-product-info').hidden=!productionV2()||!$('own-product').files.length;
}
$('workflow-v2').addEventListener('change',syncCreateMode);
$('own-product').addEventListener('change',syncCreateMode);
$('create-form').addEventListener('submit',async event=>{
  event.preventDefault();event.submitter.disabled=true;$('create-error').textContent='';
  try{
    const urls=$('links').value.split(/\n/).map(value=>value.trim()).filter(Boolean);
    if(!urls.length)throw Error('请输入链接');
    const v2=productionV2();
    const requestConfig={...(config||(v2?{execution:'mock',learning_images:true,max_auto_repairs:0}:{execution:'mock',require_learning_review:true,total_token_limit:1000000,max_auto_repairs:0,limits:{image_calls:1}}))};
    if(v2)requestConfig.production_workflow_version=2;
    const request={url:urls,config:requestConfig,brief:$('brief').value.trim()};
    if(v2&&$('own-product').files.length){
      const values=id=>$(id).value.split(/[,，]/).map(value=>value.trim()).filter(Boolean);
      const product={category:$('own-category').value.trim(),colors:values('own-colors'),sizes:values('own-sizes')};
      if(urls.length!==1||!product.category||!product.colors.length||!product.sizes.length)throw Error('套图需要一个链接、品类、颜色和尺码');
      request.product_info=product;request.target_asset=(await upload($('own-product').files[0])).id;
    }
    await api('/v1/productions',request);$('create-dialog').close();notice(v2?'链接已提交校验，校验通过后可确认启动。':'链接已提交校验，校验通过后按品牌归组。');await load();
  }catch(error){$('create-error').textContent=error.message;}finally{event.submitter.disabled=false;}
});
$('run-config').addEventListener('change',async()=>{try{config=JSON.parse(await $('run-config').files[0].text());$('config-label').textContent='已载入 '+$('run-config').files[0].name+'。不会从页面读取服务密钥。';}catch{config=null;$('config-label').textContent='配置读取失败，请选择有效 JSON 文件。';}syncCreateMode();});
async function stream(){controller=new AbortController();try{const response=await fetch('/v1/events?after='+snapshot.cursor+'&stream=1',{headers:{Authorization:'Bearer '+token,Accept:'text/event-stream'},signal:controller.signal});if(!response.ok)throw Error('订阅失败');$('connection').textContent='实时连接';const reader=response.body.getReader(),decoder=new TextDecoder();let buffer='';while(true){const {done,value}=await reader.read();if(done)break;buffer+=decoder.decode(value,{stream:true});let end;while((end=buffer.indexOf('\n\n'))>=0){const frame=buffer.slice(0,end);buffer=buffer.slice(end+2);if(frame.includes('data:')){if(!refreshTimer)refreshTimer=setTimeout(()=>{refreshTimer=null;load().catch(e=>notice(e.message));},800);}}}throw Error('事件流已断开');}catch(error){if(error.name!=='AbortError'&&token){$('connection').textContent='连接中断，正在重连';setTimeout(async()=>{if(token)try{await load();stream();}catch(e){notice(e.message);}},2000);}}}
$('connect-form').addEventListener('submit',async event=>{event.preventDefault();token=$('token').value.trim();$('login-error').textContent='';try{await load();$('login').hidden=true;$('app').hidden=false;$('disconnect').hidden=false;$('token').value='';stream();}catch(error){token='';$('login-error').textContent=error.message;}});
$('disconnect').addEventListener('click',()=>{token='';controller?.abort();clearTimeout(refreshTimer);for(const blob of blobs)URL.revokeObjectURL(blob);blobs=[];snapshot=null;current=null;selected=null;$('app').hidden=true;$('login').hidden=false;$('disconnect').hidden=true;$('connection').textContent='未连接';});
$('refresh').addEventListener('click',()=>load().catch(e=>notice(e.message)));$('new-task').addEventListener('click',()=>{$('create-error').textContent='';$('create-dialog').showModal();});$('search').addEventListener('input',renderList);
document.addEventListener('click',event=>{const close=event.target.closest('[data-close]');if(close){$(close.dataset.close).close();return;}const itemButton=event.target.closest('[data-item]');if(itemButton){const item=snapshot.pending.find(p=>p.item_id===itemButton.dataset.item);openAction(itemButton.dataset.kind,itemButton);action.item=item;$('action-title').textContent={identify:'补充品牌与品类',replace_link:'更换输入链接',retry_validation:'重新校验链接'}[itemButton.dataset.kind];$('action-description').textContent='身份信息会与真实页面证据交叉核验，不会绕过链接校验。';return;}const run=event.target.closest('[data-run]');if(run){selectRun(run.dataset.run).catch(e=>notice(e.message));return;}const choice=event.target.closest('[data-filter]');if(choice){filter=choice.dataset.filter;document.querySelectorAll('[data-filter]').forEach(b=>b.classList.toggle('active',b===choice));renderList();return;}const button=event.target.closest('[data-action]');if(button){openAction(button.dataset.action,button);return;}if(event.target.id==='show-evidence')showEvidence().catch(e=>notice(e.message));});

function renderControlled(review){
  const run=review?.bundle?.run,selection=run?.controlled_selection;if(!selection)return;
  const url=hash=>'/v1/runs/'+encodeURIComponent(current.id)+'/artifacts/'+hash;
  const target=current.artifacts.find(a=>a.kind==='target');
  const pictures=[['选定风格参考',url(selection.reference.sha256)],['我的商品原图',target?.url],['最终制作结果',url(run.outputs[0].sha256)]];
  const findings=run.style_evaluation?.findings||[];
  $('detail').insertAdjacentHTML('beforeend',`<section class="section-block" id="style-comparison"><h3>风格参考 · 商品原图 · 制作结果</h3><p class="small">${selection.limited_adaptation?'受限适配：省略了来源人物或标签，不能视为完整模板达标。':'单一模板已冻结。'} ${run.is_mock?'MOCK 图片及观察，不能证明真实效果。':'风格观察与商品检查独立，最终需人工校准。'}</p><div class="result-grid comparison-grid">${pictures.filter(p=>p[1]).map(([name,src])=>`<figure><img data-image="${escape(src)}" alt="${escape(name)}"><figcaption>${escape(name)}</figcaption></figure>`).join('')}</div><details class="section-block"><summary>查看布局叠框与合成记录</summary><p class="hint">计划叠框表示冻结要求；输出估计来自独立像素观察，均不等于真实分割。字体使用本机配置，尚不代表原字体精确匹配。</p><div class="result-grid">${(run.production_previews||[]).map(p=>`<figure><img data-image="${escape(url(p.sha256))}" alt="${p.kind==='plan'?'冻结计划叠框':'输出像素观察叠框'}"><figcaption>${p.kind==='plan'?'冻结计划（非测量）':'输出估计（需复核）'}</figcaption></figure>`).join('')}</div><pre class="composition-report">${escape(JSON.stringify(run.composition_report||{},null,2))}</pre></details><h3 class="section-block">独立风格观察</h3><div class="table-wrap"><table class="checks"><thead><tr><th>维度</th><th>参考观察</th><th>结果观察</th><th>结论与返修</th></tr></thead><tbody>${findings.map(f=>`<tr><td>${escape(styleNames[f.dimension])} · ${run.style_card.weights[f.dimension]}</td><td>${escape(f.reference_observation)}</td><td>${escape(f.output_observation)}</td><td>${escape(labels[f.status])}<br>${escape(f.repair)}</td></tr>`).join('')}</tbody></table></div><p class="hint">人工等级 0～4，按冻结权重归一到 100 分；目标 ≥80 且每项 ≥3，70 分起可明确选择有条件接受。商品外观必须单独通过。分数是验收口径，不是模型测得的相似率。</p>${(current.style_acceptance||[]).map(a=>`<p>人工验收 ${number(a.score)} 分 · ${a.status==='passed'?'通过':a.status==='conditional'?'有条件接受':'未通过'} · ${escape(a.note)}</p>`).join('')}</section>`);
}
function renderAssessment(card){
  $('style-assessment').hidden=!card;$('product-verdict').value='';$('conditional-acceptance').checked=false;
  $('style-ratings').innerHTML=card?Object.entries(card.weights).map(([key,weight])=>`<label for="rating-${key}">${escape(styleNames[key])} · 权重 ${weight}</label><select id="rating-${key}" data-rating="${key}"><option value="">请选择等级</option>${[0,1,2,3,4].map(i=>`<option value="${i}">${i}</option>`).join('')}</select>`).join(''):'';
}
function readAssessment(card,note){
  if(!note)throw Error('请填写人工验收说明，记录商品细节及风格判断依据');
  const verdict=$('product-verdict').value;if(!verdict)throw Error('请单独核对商品外观');
  const ratings={};for(const key of Object.keys(card.weights)){const value=$('rating-'+key).value;if(value==='')throw Error('请完成每一项风格等级');ratings[key]=Number(value);}
  return {ratings,product_verdict:verdict,note,conditional_acceptance:$('conditional-acceptance').checked};
}
async function openProduction(){
  const run=current;const data=await api('/v1/runs/'+encodeURIComponent(run.id)+'/presentation');if(current.id!==run.id)return;
  productionData={run,data};const frozen=run.production_selection;
  const templates=data.templates.filter(t=>t.coordinate_space==='source_normalized'&&t.garments.length===1&&['hero','worn','flatlay','detail'].includes(t.classification?.image_role));
  if(!templates.length)throw Error('这个学习包没有可用于制作的完整图模板，请补齐整图学习。');
  $('template-choice').innerHTML=templates.map(t=>`<option value="${escape(t.asset_id)}">${escape(t.product_id)} · ${escape(imageRoleNames[t.classification.image_role]||t.classification.image_role)} · ${escape(sceneNames[t.classification.scene]||t.classification.scene)}</option>`).join('');
  $('template-choice').value=frozen?.reference.id||templates[0].asset_id;$('template-choice').disabled=!!frozen;
  const repairStrategy=run.external_operations?.some(o=>o.status==='succeeded')?'label_repair':frozen?.strategy;
  for(const option of $('production-strategy').options)option.disabled=!!frozen&&option.value!==repairStrategy;
  $('production-strategy').value=frozen?repairStrategy:'reference_image';
  $('production-error').textContent='';$('mask-file').value='';$('background-file').value='';$('limited-adaptation').checked=false;
  renderTemplateChoice();$('production-dialog').showModal();
}
function renderTemplateChoice(){
  const t=productionData.data.templates.find(t=>t.asset_id===$('template-choice').value);if(!t)return;
  $('template-preview').innerHTML=[['完整参考',t.full_preview_url],['布局叠框',t.overlay_url]].filter(p=>p[1]).map(([name,url])=>`<figure><img data-image="${escape(url)}" alt="${escape(name)}"><figcaption>${escape(name)}</figcaption></figure>`).join('');
  for(const img of $('template-preview').querySelectorAll('[data-image]'))image(img.dataset.image,img);
  $('include-model').checked=productionData.run.production_selection?!!productionData.run.production_selection.presentation.models.length:!!t.models.length;$('include-model').disabled=!t.models.length||!!productionData.run.production_selection;
  const frozen=productionData.run.production_selection;const previous=frozen?.presentation.labels||[];
  $('production-labels').innerHTML=t.labels.length?'<p class="hint">保留标签格式，填写自己的真实文案；不自动复制来源品牌或卖点。空白表示省略，需要明确选择受限适配。</p>'+t.labels.map((label,index)=>`<label for="label-${index}">标签 ${index+1} · ${escape(label.kind)}</label><input id="label-${index}" data-label-index="${index}" maxlength="300" value="${escape(previous[frozen?.label_indices?.indexOf(index)??index]?.text||'')}" placeholder="填写已核实的自有文案">`).join(''):'<p class="hint">此模板没有标签，制作时不添加标签。</p>';
  $('composite-assets').hidden=$('production-strategy').value!=='composite';
}
$('template-choice').addEventListener('change',renderTemplateChoice);
$('production-strategy').addEventListener('change',()=>{$('composite-assets').hidden=$('production-strategy').value!=='composite';});
$('production-form').addEventListener('submit',async event=>{
  event.preventDefault();event.submitter.disabled=true;
  try{
    const {run,data}=productionData;const strategy=$('production-strategy').value;
    const production={skill_hash:data.skill_hash,source_asset_id:$('template-choice').value,strategy,include_model:$('include-model').checked,conditional_adaptation:$('limited-adaptation').checked,labels:[...$('production-labels').querySelectorAll('[data-label-index]')].filter(e=>e.value.trim()).map(e=>({index:Number(e.dataset.labelIndex),text:e.value.trim()}))};
    if(strategy==='composite'){
      if(!$('mask-file').files.length&&!run.production_selection?.mask)throw Error('本机合成需要与商品原图同尺寸的遮罩');
      if($('mask-file').files.length)production.mask_asset=(await upload($('mask-file').files[0])).id;production.background_color=run.production_selection?.background_color||$('background-color').value;
      if($('background-file').files.length)production.background_asset=(await upload($('background-file').files[0])).id;
    }
    if(strategy==='label_repair'){
      const op=run.external_operations.filter(o=>o.status==='succeeded').at(-1);if(!op)throw Error('没有可复用的生图底图；本机合成请使用相同轮次的新制作任务。');production.base_stage=op.stage;
    }
    await api('/v1/runs/'+encodeURIComponent(run.id)+'/inputs',{production},run.version);$('production-dialog').close();notice('制作模板已提交，等待执行器校验并冻结。');await load();
  }catch(e){$('production-error').textContent=e.message;}finally{event.submitter.disabled=false;}
});

function childNodes(parent,depth=0){if(depth>3)return '';const rows=(current.nodes||[]).filter(n=>n.parent===parent);return rows.length?'<ul class="child-nodes">'+rows.map(n=>`<li><span>${escape(taskNames[n.metadata?.task||n.node_key.split('/').pop()]||n.node_key)} ${badge(n.status)}</span><p class="small">${escape(reasons[n.reason]||n.reason||'')}${n.error?' · '+escape(n.error):''}</p>${childNodes(n.node_key,depth+1)}</li>`).join('')+'</ul>':'';}
