'use strict';

const $ = id => document.getElementById(id);
const collectionActions = new Set();
const escape = value => String(value ?? '').replace(/[&<>"']/g, char => ({'&':'&amp;', '<':'&lt;', '>':'&gt;', '"':'&quot;', "'":'&#39;'}[char]));
const labels = {
  prepare:'任务准备', validate:'链接校验', capture:'素材采集', learn:'风格蒸馏', generate:'参考效果图', review:'Skill 产出与人工确认',
  running:'执行中', queued:'排队中', waiting_input:'待处理', waiting_confirmation:'待审核',
  completed:'已完成', failed:'失败', cancelled:'已取消', cancelling:'取消中', created:'已创建',
  validating:'校验中', received:'已接收', needs_identity:'待确认商品身份', invalid:'校验失败',
  pending:'待审核', approved:'已审核', rejected:'已拒绝', changes_requested:'待返修', generated:'已产出', reused:'沿用已有 Skill',
  succeeded:'已完成', retrying:'重试中', partial:'已部分采集', skipped:'已跳过', generated:'候选已产出',
};
const reasons = {
  confirmation:'等待人工审核图片', learning_review:'等待审核 Skill', image_set_review:'等待套图质检',
  image_pending:'图像服务正在处理', login:'天猫要求登录', captcha:'天猫要求人工验证', platform_budget:'等待采集冷却',
  platform_restricted:'平台访问受限', platform_detail_missing:'商品详情缺失，采集已暂停', platform_timeout:'采集超时', platform_connection:'平台连接失败',
  resource_busy:'采集资源占用中', account_lease:'等待采集资源', needs_evidence:'采集证据不足', needs_identity:'等待确认商品身份',
  collection_failed:'素材采集失败，等待恢复', collection_checkpoint:'采集记录需重新建立',
  target_input:'等待补充目标商品图', target_selection:'等待选择目标商品图', production_selection:'等待选择制作模板',
  production_start:'预检通过，等待启动确认', design_brief:'等待补充制作要求', needs_revision:'等待返修说明',
  model_budget_unknown:'等待核对模型用量', budget_exceeded:'已达到本地预算上限', model_budget_exceeded:'已达到模型预算上限',
  stage_retry_rate:'阶段重试率触发暂停', distill_pending:'采集已完成，图册可用于蒸馏',
  stage_cost_deviation:'实际用量超出冻结预测，已暂停',
  provider_disabled:'当前图片服务未启用', image_auth:'图片服务授权异常', image_failed:'图片服务返回失败',
  image_timeout:'等待核对超时的出图任务', uncertain_external:'外部结果待核对', page_not_found:'商品页未找到',
  product_unavailable:'商品页不可用', link_invalid:'商品链接无法使用', unsupported_platform:'未配置该平台的采集器',
  page_unviewable:'无法读取商品详情',
};
const verificationMessages = {
  platform_verification_evidence:'商品页证据不足。请确认商品详情、参数和图片可见后再试。',
  platform_restricted:'天猫限制了专用浏览器的访问，可以手动保存商品页补齐。',
  platform_detail_missing:'商品详情暂时不可见，采集已暂停。',
  login:'登录未在时限内完成，可重新打开专用浏览器。',
  verification_timeout:'验证超时，可重新打开专用浏览器。',
  retry_manually:'验证已通过，请手动继续这条任务。',
};
const verificationMessage = attempt => attempt?.reason ? verificationMessages[attempt.reason] ?? '验证窗口未能完成，可以重新打开。' : '';
const phaseNames = {
  collect:'采集商品素材', collect_set:'采集参考商品全册', prepare:'准备任务', seed:'学习种子商品',
  reference:'参考商品迭代学习', synthesize:'汇总风格规则', package:'打包 Skill', reuse:'载入已有 Skill',
  learning_review:'审核 Skill', learning_changes:'修订风格规则', task_input:'读取制作输入', production_input:'确认制作方案',
  analyze_target:'分析目标商品', set_plan:'规划套图', set_select:'选择图位参考', generate:'生成图片',
  retry_input:'等待修改说明', set_advance:'推进套图图位', set_finish:'核对套图完整性',
  set_review:'审核套图', review:'整理审核材料', notify:'发送审核通知', wait:'等待审核', changes:'处理返修',
};
const ui = {session:null, jobs:[], pending:[], skills:null, skillRuns:null, skillDetail:null, skillCursor:null, albums:null, detail:null, chosen:null, version:0, timer:null, toast:null, phase:null};
const timeFormat = new Intl.DateTimeFormat('zh-CN', {month:'2-digit', day:'2-digit', hour:'2-digit', minute:'2-digit'});
const countFormat = new Intl.NumberFormat('zh-CN');
const count = value => countFormat.format(value);
const time = value => value ? timeFormat.format(new Date(value * 1000)) : '—';
const restrictionMessage = until => {
  if (!Number.isFinite(until)) return '';
  const date = new Date(until * 1000);
  if (Number.isNaN(date.getTime())) return '';
  const expected = new Intl.DateTimeFormat('zh-CN', {timeZone:'Asia/Shanghai', year:'numeric',month:'2-digit',
    day:'2-digit',hour:'2-digit',minute:'2-digit'}).format(date);
  return '平台预计于北京时间 ' + expected + ' 后解除限制，仍需人工核验。';
};
const nameOf = job => [job.brand, job.category].filter(Boolean).map(part => ({footwear:'鞋履', apparel:'服饰', unspecified:'', unclassified:''}[part] ?? part)).filter(Boolean).join(' ') || job.id;
const runURL = id => '/?run=' + encodeURIComponent(id);
const detailURL = id => '/v1/workbench/runs/' + encodeURIComponent(id);
function skillRunURL({run, skill}={}) {
  const params = new URLSearchParams({tab:'skills'});
  if (skill) params.set('skill',skill);
  if (run) params.set('run',run);
  return '/?' + params + '#skill-queue';
}
const sourceLink = url => /^https?:\/\//.test(url || '') ?
  `<a class="source-link" href="${escape(url)}" target="_blank" rel="noopener noreferrer" title="${escape(url)}">商品原链接</a>` : '';
const skillKey = skill => skill.source_id + '/' + skill.id;
const query = () => new URLSearchParams(location.search);
const currentTab = () => ['skills','images','accounts'].includes(query().get('tab')) ? query().get('tab') : 'overview';

async function response(path, session=ui.session, {showError=false,...options}={}) {
  if (!session || !path.startsWith('/v1/') || new URL(path, location.origin).origin !== location.origin) {
    throw new Error('本机工作台连接中断。');
  }
  const result = await fetch(path, {...options, mode:'same-origin', signal:session.controller.signal});
  if (!result.ok) {
    let message = result.status === 401 ? '本机工作台正在重新连接。' : '读取失败，请稍后重试。';
    if ((showError || options.method === 'POST') && result.status !== 401) {
      const detail = await result.json().catch(() => null);
      message = detail?.error || (options.method === 'POST' ? '提交失败，请稍后重试。' : message);
    }
    const error = new Error(message);
    error.status = result.status;
    throw error;
  }
  return result;
}
async function data(path, session) {
  return (await response(path, session)).json();
}

function notice(text='') {
  $('notice').textContent = text;
  $('notice').hidden = !text;
}
function toast(text) {
  clearTimeout(ui.toast);
  $('toast').textContent = text;
  $('toast').hidden = false;
  ui.toast = setTimeout(() => { $('toast').hidden = true; }, 3400);
}
function disconnect(message) {
  ui.session?.controller.abort();
  clearTimeout(ui.timer);
  ui.version += 1;
  ui.session = null;
  $('local').hidden = true;
  notice(message);
  ui.timer = setTimeout(connect, 2000);
}

async function connect() {
  try {
    const session = await fetch('/v1/workbench/session', {method:'POST',mode:'same-origin'});
    if (!session.ok) throw new Error('本机工作台暂时无法连接，正在重试。');
    ui.session = {controller:new AbortController()};
    await refresh(true);
  } catch {
    disconnect('本机工作台暂时无法连接，正在重试。');
  }
}

const observer = new IntersectionObserver(entries => {
  for (const entry of entries) {
    if (!entry.isIntersecting) continue;
    observer.unobserve(entry.target);
    loadImage(entry.target);
  }
}, {rootMargin:'160px'});
async function loadImage(img) {
  const session = ui.session;
  if (!session || !img.isConnected) return;
  try {
    const file = await (await response(img.dataset.image, session)).blob();
    if (!img.isConnected || ui.session !== session) return;
    const url = URL.createObjectURL(file);
    img.dataset.blob = url;
    img.addEventListener('error', () => unavailableImage(img), {once:true});
    img.src = url;
  } catch {
    if (img.isConnected && ui.session === session) unavailableImage(img);
  }
}
function unavailableImage(img) {
  if (img.dataset.blob) URL.revokeObjectURL(img.dataset.blob);
  delete img.dataset.blob;
  const fallback = document.createElement('span');
  fallback.className = img.closest('.cover-card') ? 'cover-empty' : img.closest('.product-cell') ? 'product-blank' : 'empty';
  fallback.textContent = '图片暂不可用';
  const button=img.closest('button[aria-label]');
  if (button && !button.getAttribute('aria-label').includes(fallback.textContent))
    button.setAttribute('aria-label',button.getAttribute('aria-label')+'，'+fallback.textContent);
  img.replaceWith(fallback);
}
function replace(element, html) {
  if (element.rendered === html) return;
  const focus = document.activeElement;
  const restoreFocus = element.contains(focus) && focus instanceof HTMLElement
    ? [focus.tagName, focus.getAttribute('href'), focus.getAttribute('data-action'), focus.dataset.key] : null;
  for (const img of element.querySelectorAll('[data-image]')) {
    observer.unobserve(img);
    if (img.dataset.blob) URL.revokeObjectURL(img.dataset.blob);
  }
  const expanded = [...element.querySelectorAll('details[open][id]')].map(node => node.id);
  element.innerHTML = html;
  element.rendered = html;
  for (const id of expanded) {
    const node = element.querySelector('#' + CSS.escape(id));
    if (node) node.open = true;
  }
  for (const node of element.querySelectorAll('[data-ratio]')) {
    const [width,height]=node.dataset.ratio.split(' ').map(Number);
    if (width>0 && height>0)node.style.aspectRatio=`${width} / ${height}`;
  }
  for (const node of element.querySelectorAll('[data-box]')) {
    node.dataset.box.split(' ').map(Number).forEach((value,index) => {
      if (Number.isFinite(value))node.style[['left','top','width','height'][index]]=`${value*100}%`;
    });
  }
  for (const img of element.querySelectorAll('[data-image]')) {
    if (img.classList.contains('large')) loadImage(img);
    else observer.observe(img);
  }
  if (restoreFocus && focus.id && element.querySelector('#' + CSS.escape(focus.id))) {
    // 刷新时保留正在填写的输入框焦点与光标位置。
    const target = element.querySelector('#' + CSS.escape(focus.id));
    target.focus({preventScroll:true});
    try { target.setSelectionRange?.(focus.selectionStart, focus.selectionEnd); } catch {}
  } else if (restoreFocus) {
    const target = [...element.querySelectorAll(restoreFocus[0])].find(item =>
      item.getAttribute('href') === restoreFocus[1] && item.getAttribute('data-action') === restoreFocus[2] && item.dataset.key === restoreFocus[3]);
    target?.focus({preventScroll:true});
  }
}

const chainStates = {
  collecting:['running','采集中'], collect_failed:['failed','采集未完成'],
  waiting_distill:['queued','待蒸馏'], distilling:['running','蒸馏中'], distill_paused:['review','蒸馏已暂停'],
  skill_review:['review','Skill 待审核'], skill_revising:['running','Skill 返修中'],
  distill_ended:['quiet','蒸馏未完成，可重新蒸馏'], ready_to_generate:['review','待生成效果图'],
  generating:['external','效果图生成中'], effect_review:['review','效果图待审核'], effect_batch_review:['review','主图待确认'],
  completed:['done','已完成'], effect_rejected:['quiet','效果图被拒绝'],
  effect_failed:['failed','出图失败'], effect_cancelled:['quiet','出图已取消'],
  effect_changes:['running','效果图返修中'], effect_paused:['review','出图已暂停'],
};
const chainPending = new Set(['skill_review','distill_paused','effect_review','effect_batch_review','distill_ended','collect_failed','effect_paused','effect_failed']);

function queueState(job) {
  if (job.manual_import) return ['review','待补齐商品（还差 '+job.manual_import.missing+' 个）'];
  if (job.skill_run && job.status === 'queued') return ['queued','排队出图'];
  if (job.chain_state) {
    if (job.main_only && job.chain_state === 'effect_review') return ['review','主图待审核'];
    const state=chainStates[job.chain_state];
    const p=job.effect?.progress;
    return ['generating','effect_changes'].includes(job.chain_state) && p?.total ? [state[0],`${state[1]} ${p.label ? p.label+' ' : ''}${p.done}/${p.total}`] : state;
  }
  if (job.learning_only && job.status === 'completed') return ['review','Skill 已确认，待补商品图'];
  if (job.reason === 'production_start' && job.status === 'waiting_input') return ['review','待确认启动'];
  if (job.reason === 'image_pending' && ['queued','running','waiting_input'].includes(job.status)) return ['external','等待出图'];
  if (job.status === 'queued' && job.reason === 'platform_budget') return ['review','等待采集'];
  if (job.status === 'running') return ['running', job.active_phase === 'capture' ? '采集中' : '执行中'];
  if (job.status === 'queued') return ['queued',labels.queued];
  if (job.status === 'completed') return ['done',labels.completed];
  if (job.status === 'failed') return ['failed',labels.failed];
  if (['learning_review','confirmation','image_set_review'].includes(job.reason) &&
      ['waiting_input','waiting_confirmation'].includes(job.status)) return ['review','待审核'];
  if (job.status === 'waiting_input' || job.status === 'waiting_confirmation') return ['review',labels[job.status]];
  return ['queued', labels[job.status] ?? job.status];
}
function taskSort(job) {
  const [state] = queueState(job);
  if (job.chain_state === 'skill_review') return -1;
  if (state === 'running') return 0;
  if (job.status === 'queued' && state === 'queued') return 1;
  if (state === 'external') return 2;
  if (state === 'review' || state === 'failed') return 3;
  return 4;
}
function collectionStage(item) {
  const platform = item.platform_label || '天猫';
  const seconds = Math.max(0, Math.ceil((item.deadline || 0) - Date.now()/1000));
  const clock = [Math.floor(seconds/60),seconds%60].map(value => String(value).padStart(2,'0')).join(':');
  if (item.pause_reason==='page_obstructed')return '页面被弹窗遮挡，请在专用浏览器里关闭弹窗后点【继续】';
  if (item.pause_reason==='page_abnormal')return '页面显示异常，请查看截图后继续或取消任务';
  if (item.stage==='needs_login' && item.pause_reason==='captcha')return '天猫弹出验证，请在专用浏览器里完成后点【继续】';
  return {
    queued:item.queue_position ? `排队中（第 ${item.queue_position} 位）` : '等待检测',
    checking:'正在检测登录状态和访问权限',
    awaiting_login:`请在弹出的${platform}窗口中${item.challenge ? '完成验证' : '登录'}（剩余 ${clock}）`,
    rechecking:'检测到风控，正在复查',
    collecting:'正在采集',
    restricted:item.manual_import ? '待补齐商品（还差 '+item.manual_import.missing+' 个）' : '平台访问受限',
    needs_platform_update:'页面结构已变化，等待更新平台包',
    needs_login:`请打开专用窗口完成${platform}登录或验证`,
    stopping:item.stop_timeout ? '停止超时，请稍后重试' : '正在停止…',
    cancelled:'已取消',
    completed:item.shortfall ? `仅采到 ${item.shortfall.collected}/${item.shortfall.target} 个商品` : undefined,
  }[item.stage];
}

const evidenceFields = {brand:'品牌',category:'品类',title:'标题',images:'图片',shop:'店铺',shop_url:'店铺链接',article_number:'货号'};
function shortfallReason(shortfall) {
  if (!shortfall) return '';
  const parts = shortfall.rejections.map(row => `${row.count} 个${{
    missing:row.missing.length ? '缺少' + row.missing.map(field => evidenceFields[field] ?? '品类证据').join('、') : '商品信息不完整',
    duplicate:'与已采商品重复',
    out_of_scope:'不属于同店同品牌',
  }[row.kind] ?? '页面不可用'}`);
  const scope = shortfall.checked ? `已检查店铺候选 ${shortfall.checked} 个` : `店铺候选 ${shortfall.candidates} 个`;
  return parts.length ? `${scope}：${parts.join('，')}` : `${scope}，店铺中可用候选不足`;
}

function collectionControls(item) {
  if (!item.item_id || !item.stage) return '';
  const platform = item.platform_label || '天猫';
  const controls = [];
  if (item.can_login) controls.push(['verify',`打开${platform}登录`]);
  if (item.kind==='item' && item.stage==='failed' && item.can_delete) controls.push(['retry','重新检测']);
  if (item.can_recheck && !item.manual_import) controls.push(['recheck','重新检测']);
  if (item.can_delete || item.stop_timeout) controls.push(['delete',item.stop_timeout ? '重试停止' : '删除']);
  if (!controls.length) return '';
  const disabled = collectionActions.has(item.item_id) ? 'disabled' : '';
  return `<div class="collection-controls">${controls.map(([action,label]) =>
    `<button type="button" data-action="collection-${action}" data-key="${escape(item.item_id)}"
      data-running="${['checking','awaiting_login','rechecking','collecting','stopping'].includes(item.stage)}" ${disabled}>${escape(label)}</button>`).join('')}</div>`;
}

function collectionNote(item) {
  return [item.platform_issue, item.platform_package_version && `${item.platform_label} · 平台包 v${item.platform_package_version}`, item.stage==='restricted' && item.account_display ? '账号 '+item.account_display : '',
    item.manual_import ? '' : restrictionMessage(item.restricted_until), shortfallReason(item.shortfall),
    ...(item.supplements || []).map(r => `补充商品 ${r.position} · ${r.reason || '已加入'}`)].filter(Boolean).join('，');
}

document.addEventListener('change', event => {
  if (event.target.id==='queue-waiting-only') renderQueue();
});

function pendingContent(item) {
  if (item.stage) {
    const title = collectionStage(item) ?? reasons[item.reason] ?? '采集失败';
    const summary = [item.platform_label, item.product_id, item.platform_package_version && `平台包 v${item.platform_package_version}`].filter(Boolean).join(' · ');
    const note = collectionNote(item);
    return `<div><strong class="${item.stage==='restricted' ? 'collection-restricted' : ''}">${escape(title)}</strong>
      <span>${escape(summary)}</span>${note ? `<p class="verification-note">${escape(note)}</p>` : ''}</div>
      ${collectionControls(item)}${manualPanel(item)}`;
  }
  const verifying = item.verification?.status === 'running';
  const verify = item.manual_verification && !verifying;
  const key = escape(item.item_id);
  const label = item.kind === 'notification' ? '通知待处理' : labels[item.status] ?? '待处理';
  const status = verifying ? '人工验证进行中' : item.checking ? '正在检查登录态和访问权限' :
    item.collection_only && ['login','captcha'].includes(item.reason) && !verify ? '等待同账号恢复' :
    reasons[item.reason] ?? (item.collection_only && item.status==='validating' ? '等待后台检查' : label);
  const summary = item.product_id ? (item.platform_label || '天猫') + '商品 ' + item.product_id : item.item_id ?? item.run_id ?? '';
  const explanation = verifying ? '请在专用浏览器完成本次操作，原任务会自动继续。' : verify ?
    verificationMessage(item.verification) || '请在专用浏览器完成一次操作，恢复后原任务会自动继续。' :
    restrictionMessage(item.restricted_until);
  return `<div><strong>${escape(status)}</strong><span>${escape(summary)}</span>
    ${explanation ? `<p class="verification-note">${escape(explanation)}</p>` : ''}</div>
    ${verify ? `<button type="button" data-action="collection-verify" data-key="${key}" ${collectionActions.has(item.item_id) ? 'disabled' : ''}>打开天猫验证</button>` : ''}`;
}

function renderQueue() {
  const waitingOnly=$('queue-waiting-only').checked;
  const allSubmissions=ui.pending.filter(item => item.collection_only);
  const needsAction=item=>Boolean(item.manual_import) || chainPending.has(item.chain_state);
  const submissions=waitingOnly ? allSubmissions.filter(needsAction) : allSubmissions;
  const visibleJobs=waitingOnly ? ui.jobs.filter(needsAction) : ui.jobs;
  const otherPending = ui.pending.filter(item => !item.collection_only);
  const submitted = collectionFeedbackItem && [...submissions,...ui.jobs].find(item => item.item_id===collectionFeedbackItem);
  if (submitted && !['queued','checking'].includes(submitted.stage)) {
    collectionFeedbackItem = null;
    collectionFeedback();
  }
  const queueJobs = ui.jobs.filter(job => job.collection_only);
  $('queue-count').textContent = count(visibleJobs.filter(job=>job.collection_only).length + submissions.length) + ' 条';
  const groups = [
    ['执行中', job => queueState(job)[0] === 'running'],
    ['排队中', job => queueState(job)[0] === 'queued' && ['queued','completed'].includes(job.status)],
    ['待处理',needsAction],
    ['已完成', job => queueState(job)[0] === 'done'],
  ];
  replace($('queue-summary'), groups.map(([label,test]) => `<span>${label}<b>${count(queueJobs.filter(test).length + (label === '待处理' ? allSubmissions.filter(needsAction).length : 0))}</b></span>`).join(''));
  if (!visibleJobs.length) {
    replace($('queue'), submissions.length ? '' : (waitingOnly ? '<p class="empty">当前没有待处理的采集任务。</p>' : '<p class="empty">当前还没有采集任务。</p>'));
  } else {
    const rows = visibleJobs.map(job => {
      const [state, label] = queueState(job);
      const selected = job.id === ui.chosen;
      const status = (job.collection_only && job.status === 'completed' && !job.shortfall ? linkedBrief(job) : collectionStage(job))
        ?? job.reason_text ?? reasons[job.reason] ?? (job.active_phase ? labels[job.active_phase] : '—');
      return `<tr class="${selected ? 'current' : ''}"><th scope="row">
        <a href="${runURL(job.id)}" data-route ${selected ? 'aria-current="true"' : ''}>${escape(nameOf(job))}</a>
        ${selected ? '<span class="selected-task">正在查看</span>' : ''}</th>
        <td><span class="state ${state}">${escape(label)}</span></td><td class="queue-brief">${escape(status)}${job.unknown_call_count ? `<small class="queue-debt">待对账 ${count(job.unknown_call_count)} 笔</small>` : ''}
          ${(job.effect || job.distill || job).reason_detail ? `<small class="reason-original">${escape((job.effect || job.distill || job).reason_detail)}</small>` : ''}${collectionNote(job) ? `<p class="verification-note">${escape(collectionNote(job))}</p>` : ''}</td><td>${time(job.updated_at)}${collectionControls(job)}</td></tr>`;
    });
    replace($('queue'), `<table class="queue"><colgroup><col><col><col><col></colgroup>
      <thead><tr><th scope="col">任务</th><th scope="col">运行状态</th><th scope="col">当前进展</th><th scope="col">更新</th></tr></thead>
      <tbody>${rows.join('')}</tbody></table>`);
  }
  $('pending-section').hidden = !otherPending.length;
  $('collection-pending').hidden = !submissions.length;
  const list=$('collection-pending');
  const rows=new Map([...list.children].map(node=>[node.dataset.item,node]));
  for (const [index,item] of submissions.entries()) {
    const id=item.item_id || item.run_id;
    const node=rows.get(id) || document.createElement('li');
    rows.delete(id);
    node.dataset.item=id;
    if (list.children[index]!==node) list.insertBefore(node,list.children[index] || null);
    replace(node,pendingContent(item));
  }
  for (const node of rows.values()) {replace(node,'');node.remove();}
  replace($('pending'), otherPending.map(item=>'<li>'+pendingContent(item)+'</li>').join(''));
}

function linkedBrief(job) {
  if (!job.distill) return reasons.distill_pending;
  if (job.skill_review?.status==='approved') return 'Skill 已通过审核';
  return job.distill.reason_text || (job.distill.status ? labels[job.distill.status] : '正在校验蒸馏链接');
}
function currentStep(detail) {
  if (detail.active_phase) return detail.active_phase;
  const running = Object.entries(detail.phases).find(([,phase]) => ['running','retrying','queued'].includes(phase.state));
  if (running && detail.status === 'completed') return running[0];
  if (!['waiting_input','waiting_confirmation','failed','queued','completed'].includes(detail.status)) return null;
  const blocked = Object.entries(detail.phases).filter(([,phase]) => ['failed','waiting_input','waiting_confirmation'].includes(phase.state));
  const exact = detail.reason && blocked.find(([,phase]) => phase.reason === detail.reason);
  return (exact || blocked.sort((a,b) => (b[1].started_at ?? 0) - (a[1].started_at ?? 0))[0])?.[0] ?? null;
}
function taskRoute(detail, current) {
  return ['prepare','validate','capture','learn','review'].map((key, index) => {
    const phase = detail.phases[key] ?? {};
    const state = phase.state ?? (detail.reused && ['capture','learn'].includes(key) ? 'skipped' : 'pending');
    const isAwaiting = state === 'waiting_input' || state === 'waiting_confirmation';
    const isActive = key === current;
    const css = (state === 'succeeded' ? 'done' : state === 'failed' ? 'error' : isActive ? 'active' : 'future') + (isAwaiting ? ' waiting' : '');
    const stateLabel = phase.label ?? (state === 'pending'
      ? (['failed','cancelled'].includes(detail.status) ? '无节点记录' : '未开始')
      : labels[state] ?? '无节点记录');
    const symbol = state === 'succeeded' ? '✓' : String(index + 1).padStart(2,'0');
    return `<li class="${css}" data-phase="${key}" ${isActive ? 'aria-current="step"' : ''}><span class="route-symbol" aria-hidden="true">${symbol}</span><strong>${key==='review' ? 'Skill 审核' : labels[key]}</strong><small>${stateLabel}</small></li>`;
  }).join('');
}

function capturePanel(detail) {
  const capture = detail.collection;
  const products = capture.products;
  const measure = capture.target && products.length <= capture.target ? `<span>/ ${count(capture.target)} 款</span>` : '<small> 款</small>';
  const progress = capture.target && products.length <= capture.target
    ? `<div class="progress" role="img" aria-label="${capture.target} 款目标中已登记 ${products.length} 款">
      ${Array.from({length:capture.target},(_, index) => `<span class="${index < products.length ? 'filled' : ''}"></span>`).join('')}</div>`
    : '';
  const cards = products.map(product => {
    const title = product.title || (product.id === 'seed' ? '种子商品' : product.id);
    const imageCount=product.image_count==null ? (product.cover ? '有参考图' : '图片未登记') : count(product.image_count)+' 张';
    const visual=product.cover ? `<img data-image="${escape(product.cover)}" alt="">`
      : '<span class="product-blank">暂无主图</span>';
    const figure=`<figure>${visual}<figcaption><strong title="${escape(title)}">${escape(title)}</strong>
      <span>${imageCount}${product.source_kind ? ' · '+(product.source_kind==='manual_saved_page'?(product.order_basis==='saved_dom_generic'?'手动保存 · 由页面结构推断':'手动保存'):'自动采集') : ''}</span></figcaption></figure>`;
    const name=[!product.cover ? '暂无主图' : '',title,imageCount,'采集图'].filter(Boolean).join(' ');
    return `<li class="product-cell"><button type="button" data-action="gallery" data-key="${escape(product.id)}" aria-label="${escape(name)}">${figure}</button>${sourceLink(product.source_url)}</li>`;
  });
  const recent = capture.current;
  const capturePhase = detail.phases.capture;
  const detailLine = recent ?
    `<p class="capture-detail"><strong>最近更新的商品</strong><span class="capture-step current">${escape(recent.title || '采集中的商品')}</span>
      <span class="pending-count">本款已保存 ${count(recent.image_count)} 张</span></p>`
    : capturePhase?.state === 'running' ? '<p class="capture-detail">正在采集素材，商品明细会在采集记录写入后更新。</p>' : '';
  const totalLabel = capture.image_count != null
    ? `已记录 <strong>${count(capture.image_count)} 张参考图</strong>`
    : products.length ? '部分商品未记录完整图片数量' : '暂无采集记录';
  return `<section class="collection-zone" aria-label="素材采集明细">
    <div class="collection-overview">
      <div class="collection-metrics"><h3>商品采集进度</h3>
      <strong class="capture-number">${count(products.length)} ${measure}</strong>${progress}
      <p class="collection-meta"><span>${totalLabel}</span>${detail.shortfall ? `<span>仅采到 ${count(detail.shortfall.collected)}/${count(detail.shortfall.target)} 个商品。${escape(shortfallReason(detail.shortfall))}</span>` : capture.insufficient ? '<span>已采集全部合格商品，数量少于目标。</span>' : ''}</p></div>
      <div class="capture-goods"><h3>已登记商品</h3>${cards.length ? `<ul class="product-grid">${cards.join('')}</ul>` : '<p class="collection-caption">商品登记后会在这里展示主图和采集记录。</p>'}</div>
    </div>${detailLine}</section>`;
}

// 测试样本：生成图中的灰色长袖 Polo；字段均可在页面上修改。
const chainDrafts = new Map();
function chainField(name, value) {
  return escape(chainDrafts.get(name) ?? value);
}
const skillRisks = {mixed_model:'混用模型', unknown_call:'用量待对账', scope_narrowed:'规则适用范围收窄'};
const skillDecisions = {pending:'待审核', approved:'已通过', changes_requested:'已要求返修', rejected:'已拒绝'};
const visualNames = {
  layout:'版式', lighting:'光线', outfit:'穿搭', product:'商品', detail:'细节',
  brand_visual:'品牌视觉', category:'品类', task_recipe:'任务配方',
  hero:'主图', worn:'模特图', model:'模特图', flatlay:'平铺图', infographic:'信息图',
  care:'洗护图', navigation:'导购图', other:'其他', unknown:'未分类',
  plain_studio:'纯色棚拍', gradient_studio:'渐变棚拍', snow:'雪地', forest:'森林', metallic:'金属场景',
  indoor_lifestyle:'室内生活场景', cool:'冷色', warm:'暖色', neutral:'中性色', mixed:'混合色',
  photo:'摄影', composite:'合成', diagram:'图解', general:'通用', product_specific:'单品专用',
  product_art:'商品主图', detail_page:'商品详情图', concept_design:'概念效果图',
  name:'名称', use_case:'使用场景', task:'适用图片类型', instruction:'说明', steps:'执行步骤', prompt:'提示词',
  negative_prompt:'避免项', dimensions:'适用维度', ratio:'画幅', notes:'注意事项', constraints:'限制条件',
  applicability:'适用条件', exclusions:'排除条件', fixed_relationships:'固定关系', variables:'可调整参数', substyle:'子风格',
  background_type:'背景类型', garment_position:'服装位置', label_hierarchy:'标签层级', background_blur:'背景虚化',
  garment_fit:'服装松紧', model_pose:'模特姿势', icon_grouping:'图标分组', table_structure:'表格结构', text_alignment:'文字对齐',
  label_layout:'标签排列', background:'背景', product_position:'商品位置', garment_coverage:'服装占比', orientation:'画面方向',
  label_alignment:'标签对齐', annotation_style:'标注形式', data_chart_type:'图表类型', texture_focus:'材质重点',
  camera_focus:'镜头焦点', model_action:'模特动作', motion_effect:'动效', brand_name:'品牌名称', headline:'标题',
  target_product:'目标商品', model_identity:'模特特征', scene_context:'使用场景', selling_points:'卖点', spec_data:'规格数据',
  title_text:'标题文字', brand_logo:'品牌标志', selling_point_text:'卖点文本', annotation_text:'标注文案',
  detail_crops:'细节裁切', color_labels:'颜色标签', header_title:'页眉标题', sku_images:'规格图片', approved_copy:'确认文案',
  color_names:'颜色名称', sku_list:'规格清单', brand_identity:'品牌识别', key_feature_text:'主要特性',
  target_product_id:'目标商品编号', material_ratio:'材料比例', tech_principle:'功能原理', result_caption:'结果说明', test_action:'演示动作',
};
const dimensionsOrder = ['layout','lighting','outfit','product','detail'];
const labelOf = key => visualNames[key] || '未分类';
const prettyData = value => escape(JSON.stringify(value, null, 2));
const techDetails = value => `<details class="technical"><summary>技术详情</summary><pre>${prettyData(value)}</pre></details>`;
const money = value => Number(value || 0).toLocaleString('zh-CN',{maximumFractionDigits:8});
const reasonLine = row => row?.reason_text ? `<span>${escape(row.reason_text)}</span>${row.reason_detail ?
  `<small class="reason-original">${escape(row.reason_detail)}</small>` : ''}` : '';
const modelName = model => model?.startsWith('glm') ? 'GLM' : model?.startsWith('qwen') ? 'Qwen' : model;

function usageList(usage) {
  return (usage || []).map(row => `<li><span>${escape(modelName(row.model))} · ${count(row.calls)} 次${row.estimated_cost ?
    ` · 估算 ${money(row.estimated_cost)} credit` : ''}</span>
    <span>${count(row.tokens)} tokens · ${money(row.credit)} credit</span></li>`).join('');
}
function attemptsPanel(attempts) {
  if (!attempts?.length) return '';
  return `<details id="distill-attempts" class="chain-panel"><summary>蒸馏尝试记录（${count(attempts.length)}）</summary>
    <ol>${attempts.map(row => `<li><strong>${escape(row.run_id || '等待运行编号')}</strong>
      <p>${escape(labels[row.status] || '校验中')} ${reasonLine(row)}</p>
      <p>${row.started_at ? time(row.started_at) : '未开始'} 至 ${row.finished_at ? time(row.finished_at) : '尚未结束'}</p>
      <ul>${usageList(row.usage)}</ul></li>`).join('')}</ol></details>`;
}
function readableTable(headers, rows) {
  if (!rows.length) return '';
  return `<div class="skill-table-scroll" tabindex="0" role="region" aria-label="风险详情表"><table class="skill-matrix"><thead><tr>${headers.map(name =>
    `<th scope="col">${escape(name)}</th>`).join('')}</tr></thead><tbody>${rows.map(row =>
      `<tr>${row.map(value => `<td>${escape(value ?? '—')}</td>`).join('')}</tr>`).join('')}</tbody></table></div>`;
}
function skillRisk(risk, skill) {
  const details = risk.details;
  let summary, table;
  if (risk.code === 'mixed_model') {
    const models = skill.usage.filter(model => details.includes(model.model));
    summary = models.map(model => `${modelName(model.model)}（${count(model.calls)} 次）`).join('、') + ' 参与了这次蒸馏。';
    table = readableTable(['模型','调用次数','已用 tokens','费用'],models.map(row => [row.model,row.calls,count(row.tokens),money(row.credit)+' credit']));
  } else if (risk.code === 'unknown_call') {
    const currency = details[0]?.currency || 'credit';
    const reserved = details.reduce((sum,row) => sum+Number(row.reserved_cost || 0),0);
    summary = `${count(details.length)} 笔调用待对账，共预留 ${money(reserved)} ${currency}。`;
    table = readableTable(['发起时间','模型','预留金额','所属尝试','调用编号'],
      details.map(row => [time(row.created_at),row.model,money(row.reserved_cost)+' '+(row.currency || currency),row.run_id,row.id]));
  } else {
    const changes = details.flat();
    summary = `${count(changes.length)} 条规则只有 1 个证据商品，已改为单品专用。`;
    table = readableTable(['规则','证据商品'],changes.map(row =>
      [row.rule_id,(row.evidence || []).map(id => skill.product_names?.[id] || id).join('、')]));
  }
  return `<details class="audit-risk" id="risk-${escape(risk.code)}"><summary>
    <span class="audit-risk-mark" aria-hidden="true">!</span><span><strong>${escape(skillRisks[risk.code])}</strong>
    <span>${escape(summary)}</span></span><small>查看详情</small></summary>${table}</details>`;
}
function scopeBadge(scope) {
  return `<span class="audit-chip">${escape(labelOf(scope || 'general'))}</span>`;
}
function ruleCards(skill, dim, scope, query) {
  const keyword=query.trim().toLocaleLowerCase();
  const rows=skill.rules.filter(rule => (!dim || rule.dimension===dim) && (scope==='all' || (rule.scope || 'general')===scope)
    && (!keyword || [rule.id,rule.instruction,...(rule.exceptions || [])].some(value => value.toLocaleLowerCase().includes(keyword))));
  return rows.length ? rows.map(rule => `<article class="audit-rule"><header>
     <strong>${escape(rule.id)}</strong><span>${escape(labelOf(rule.dimension))} · ${escape(labelOf(rule.layer))}</span>${scopeBadge(rule.scope)}</header>
    <p>${escape(rule.instruction)}</p>${rule.exceptions?.length ?
      `<p class="audit-subtle">例外 · ${escape(rule.exceptions.join('；'))}</p>` : ''}
    <div class="audit-evidence">${rule.evidence.map(id => {
      const name=skill.product_names?.[id] || id;
      return skill.evidence_products?.[id] ? `<button type="button" data-action="image" data-key="${escape(skill.evidence_products[id])}"
        data-caption="${escape(name)}" title="${escape(name)}" aria-label="查看证据商品 ${escape(name)}"><img alt="" data-image="${escape(skill.evidence_products[id])}"></button>`
        : `<small>${escape(name)}</small>`;
    }).join('')}</div></article>`).join('') : '<p class="empty">没有匹配的规则。</p>';
}
function auditDimensions(skill, active) {
  const allProducts=new Set(skill.rules.flatMap(rule => rule.evidence));
  return `<div class="audit-dimensions">${dimensionsOrder.map(dim => {
    const rules=skill.rules.filter(rule => rule.dimension===dim);
    const general=rules.filter(rule => rule.scope!=='product_specific').length;
    const covered=new Set(rules.flatMap(rule => rule.evidence)).size;
    return `<button type="button" data-action="audit-dimension" data-key="${dim}" aria-pressed="${active===dim}">
      <strong>${labelOf(dim)}</strong><span>${count(rules.length)} 条 · 覆盖 ${covered}/${allProducts.size} 个商品</span>
      <progress value="${general}" max="${rules.length || 1}" aria-label="${labelOf(dim)}通用规则比例"></progress>
      <small>通用 ${general} · 单品 ${rules.length-general}</small></button>`;
  }).join('')}</div>`;
}
function templateName(template) {
  const c=template.classification || {};
  return [c.image_role || template.frame_type,c.scene,c.palette,c.rendering].filter(Boolean).map(labelOf).join(' · ');
}
function templateVisual(template, large=false) {
  const crop=template.crop || [0,0,1,1];
  const [width,height]=(template.coordinate_space==='source_normalized' && template.source_size) || [crop[2]-crop[0],crop[3]-crop[1]];
  const boxes=[...(template.garments || []).map(box => ['product',box]),
    ...(template.models || []).map(row => ['model',row.box]),...(template.labels || []).map(row => ['label',row.box])];
  return `<div class="template-image" data-ratio="${Number(width)} ${Number(height)}">
    <img ${large ? 'class="large"' : ''} data-image="${escape(template.image_url || template.preview_url)}" alt="${escape(templateName(template))}">
    <span aria-hidden="true" class="template-overlay">${boxes.map(([kind,box]) => box ? `<i class="frame-${kind}"
      data-box="${[box.x,box.y,box.width,box.height].map(Number).join(' ')}"></i>` : '').join('')}</span></div>`;
}
function templateLegend() {
  return '<ul class="template-legend" aria-label="框位图例"><li class="frame-product">商品</li><li class="frame-model">模特</li><li class="frame-label">标签</li></ul>';
}
function recipeCard(recipe) {
  const groups=[
    [null,Object.fromEntries(Object.entries(recipe).filter(([key]) => !['id','name','task','image_role','rule_ids','prompt','fixed_relationships','variables'].includes(key)))],
    ['固定关系',recipe.fixed_relationships],['可调整参数',recipe.variables],
  ];
  return `<article class="audit-rule"><h4>${escape(recipe.name || recipe.id || '制作配方')}</h4><small>${escape(labelOf(recipe.image_role || recipe.task))}</small>
    ${groups.map(([title,values]) => {
      const parameters=typeof values==='string' && title ? [[title,values]] : Object.entries(values || {}).filter(([key,value]) =>
        visualNames[key] && (typeof value==='string' || Array.isArray(value) && value.every(part => typeof part==='string')))
        .map(([key,value]) => [labelOf(key),value]);
      return parameters.length ? `${title && typeof values!=='string' ? `<h5 class="recipe-group">${escape(title)}</h5>` : ''}<dl>
        ${parameters.map(([key,value]) => `<div><dt>${escape(key)}</dt><dd>${escape([value].flat().join('、'))}</dd></div>`).join('')}</dl>` : '';
    }).join('')}${techDetails(recipe)}</article>`;
}
function processingEntry(entry) {
  const raw=entry.data || {};
  const historical=entry.title.startsWith('历史处理');
  const summaries={
    compilation_scope_normalizations:() => `${raw.changes?.length || 0} 条规则改为单品专用。`,
    learning_evidence_aliases:() => `${Object.keys(raw.aliases || {}).length} 个图位编号已归并为商品 ID。`,
    model_overrun_reviews:() => '已保留用量回执，采用人工复核后的结果。',
    historical_font_weight:() => `图位 ${raw.asset_id} 的字重曾标为未知。`,
    compiled_style_normalizations:() => '该次编译曾由程序补算覆盖维度和层级。',
    model_manual_reconciliations:() => raw.estimated ? '已按预留计入估算成本。' : '已根据人工核对的回执结清。',
    model_output_headroom:() => '记录了该次调用的输出预留调整。',
  };
  const affected=(raw.changes || []).map(r => r.rule_id).filter(Boolean);
  if (raw.asset_id) affected.push(raw.asset_id);
  if (raw.aliases) affected.push(...new Set(Object.values(raw.aliases)));
  return `<li><strong>${escape(entry.title.replace(/^历史处理 · /,''))}</strong>
    ${historical ? '<span class="audit-chip muted">历史处理</span>' : ''}
    <p>${escape(summaries[entry.kind]?.() || '该操作及其影响范围已归档。')}${historical ? ' 新版程序已停止此处理。' : ''}</p>
    ${affected.length ? `<small>影响范围 · ${escape(affected.join('、'))}</small>` : ''}${techDetails(entry.data)}</li>`;
}
function skillPanel(detail, key, busy) {
  if (!detail.skill_review) return '';
  const skill=detail.reviewedSkill;
  const approved=detail.skill_review.status==='approved';
  const sha=skill?.artifact.sha256 || detail.skill_review.sha256 || '';
  const approvedHeader=approved ? `<div class="audit-collapsed"><strong>Skill 已通过</strong><span>${time(detail.skill_review.decided_at || skill?.review.decided_at)} · <code>${escape(sha.slice(0,12))}</code></span>
    <button type="button" data-action="audit-toggle">${chainDrafts.get('show_skill') ? '收起 Skill' : '查看 Skill'}</button></div>` : '';
  if (approved && !chainDrafts.get('show_skill'))return `<section class="audit-panel" aria-label="Skill 审核">${approvedHeader}</section>`;
  if (!skill)return `<section class="audit-panel" aria-label="Skill 审核">${approvedHeader}
    <h3>Skill 审核</h3><p>${escape(detail.skillError || '正在读取审核资料…')}</p></section>`;
  const general=skill.rules.filter(rule => rule.scope!=='product_specific').length;
  const credits=skill.usage.reduce((sum,row) => sum+Number(row.credit || 0),0);
  const tokens=skill.usage.reduce((sum,row) => sum+row.tokens,0);
  const active=chainDrafts.get('skill_dimension') || 'all';
  const scope=chainDrafts.get('skill_scope') || 'all';
  const q=chainDrafts.get('skill_query') || '';
  const pending=detail.chain_state==='skill_review' && detail.skill_review.status==='pending' && detail.skill_review.hash===skill.review.hash;
  const editing=chainDrafts.get('skill_changes');
  return `<section class="audit-panel" aria-label="Skill 审核">${approvedHeader}
    <header class="audit-heading"><h3>Skill 审核</h3>
      <div class="audit-identity"><span class="audit-chip ${approved ? 'positive' : ''}">${escape(skillDecisions[skill.review.status])}</span>
        <span>v${escape(skill.artifact.revision || detail.skill_review.revision || 1)}</span>
        <button type="button" data-action="audit-copy" data-key="${escape(sha)}" aria-label="${escape(sha.slice(0,12))} · 复制完整 Skill SHA-256"><code>${escape(sha.slice(0,12))}</code> · 复制</button></div></header>
    ${skill.directory_url ? `<button type="button" data-action="review-directory" data-key="${escape(skill.directory_url)}">查看 Skill 目录</button>` : ''}
    <div class="audit-summary"><div class="audit-stat-grid">
      <div><span>规则</span><strong>${count(skill.rules.length)}</strong><small>通用 ${general} · 单品专用 ${skill.rules.length-general}</small></div>
      <div><span>配方</span><strong>${count(skill.recipes.length)}</strong></div>
      <div><span>模板</span><strong>${count(skill.templates.length)}</strong></div>
    </div><div class="audit-cost"><strong>${money(credits)} credit</strong><span>${count(tokens)} tokens</span>
      <ul>${usageList(skill.usage)}</ul></div></div>
    <div class="audit-risks">${skill.risks.map(risk => skillRisk(risk,skill)).join('')}</div>
    <section class="audit-section"><h4>维度概览</h4>${auditDimensions(skill,active)}</section>
    <section class="audit-section"><h4>规则</h4><div class="audit-filters">
      <label>维度 <select id="audit-dimension">${['all',...dimensionsOrder].map(key =>
        `<option value="${key}" ${key===active?'selected':''}>${key==='all'?'全部维度':labelOf(key)}</option>`).join('')}</select></label>
      <label>适用范围 <select id="skill-scope">${['all','general','product_specific'].map(key =>
        `<option value="${key}" ${key===scope?'selected':''}>${key==='all'?'全部范围':labelOf(key)}</option>`).join('')}</select></label>
      <label>搜索规则 <input type="search" id="audit-search" value="${escape(q)}" placeholder="编号、规则或例外"></label></div>
      <div class="audit-rule-list" id="audit-rules" tabindex="0" role="region" aria-label="规则列表">${ruleCards(skill,active==='all' ? null : active,scope,q)}</div></section>
    <details id="skill-templates" class="audit-section"><summary>模板图库（${count(skill.templates.length)}）</summary>
      ${templateLegend()}<div class="skill-templates">${skill.templates.map(template => `<figure><button type="button"
        data-action="audit-template" data-key="${escape(template.id)}" aria-label="放大模板 ${escape(templateName(template))}">
        ${templateVisual(template)}</button><figcaption><strong>${escape(templateName(template))}</strong>
        <small>${escape(skill.product_names?.[template.product_id] || template.product_id)}</small></figcaption></figure>`).join('')}</div></details>
    <details id="skill-recipes" class="audit-section"><summary>配方（${count(skill.recipes.length)}）</summary>
      <div class="audit-recipes">${skill.recipes.map(recipeCard).join('')}</div></details>
    <details id="skill-processing" class="audit-section"><summary>处理记录（${count(skill.processing_log.length)}）</summary>
      <ol class="audit-timeline">${skill.processing_log.map(processingEntry).join('')}</ol></details>
    ${pending ? `<a href="${escape(skill.review_url)}">打开 Skill 审核页</a>` : ''}
  </section>`;
}

const effectStates = new Set(['generating','effect_changes','effect_paused']);
function effectOutputGrid(outputs) {
  return outputs.length ? `<div class="effect-output-grid">${outputs.map((out,i) => {
    const title=out.title || `效果图 ${out.position ?? i+1}`;
    const dimensions=out.width && out.height ? ' · '+out.width+' × '+out.height : '';
    const media=renderMedia(out,title+dimensions);
    return out.title ? `<div><strong>${escape(out.title)}</strong>${media}</div>` : media;
  }).join('')}</div>`
    : '<p class="audit-subtle">暂无效果图。</p>';
}
function effectAccounting(effect) {
  if (effect.cost_pending) return `已记费用 ${money(effect.cost)} ${effect.currency} · ${effect.cost_pending} 笔用量待核对`;
  return Number(effect.cost)===0 ? '未产生费用' : `${money(effect.cost)} ${effect.currency}`;
}
function effectPreview(effect) {
  const slots=effect.album_slots;
  const results=slots ? `<ol class="batch-slots">${slots.map(slot => `<li class="batch-slot">
    <strong>${slot.position}. ${escape(slot.title)}</strong><div class="batch-pair">
      <div><small>参考图</small>${slot.reference_url ? renderMedia({url:slot.reference_url},`参考图 ${slot.position}`) : ''}</div>
      <div><small>生成图</small>${slot.output ? renderMedia(slot.output,slot.title) : `<p>${escape(slot.blocked_reason || '待生成')}</p>`}</div></div>
    ${slot.overlays.map(layer => layer.content?.text ? `<small>${escape(layer.content.text)}${layer.content.source==='recognized' ? ' · 识别' : ''}</small>` : '').join(' ')}
  </li>`).join('')}</ol>` : effectOutputGrid(effect.outputs || []);
  return `<div class="effect-comparison"><div><h4>商品原图</h4>
    ${effect.target ? renderMedia(effect.target,'商品原图') : '<p class="audit-subtle">暂无商品图。</p>'}</div>
    <div><h4>${slots ? '相册图位对照' : '生成效果图'}</h4>${results}</div></div>`;
}
function effectPanel(detail,key,busy) {
  const effect=detail.effect;
  if (!effect) return '';
  const progress=effect?.progress;
  const info=effect?.product_info;
  const active=effectStates.has(detail.chain_state);
  const hasOutputs=Boolean(effect?.outputs?.length);
  const cancellable=!detail.read_only && active && ['queued','running','waiting_input'].includes(effect.status);
  const state=queueState(detail)[1];
  return `<section class="effect-panel" aria-label="效果图">
    <header class="effect-heading"><h3>效果图</h3>${effect ? `<span class="audit-chip">${escape(state)}</span>` : ''}</header>
    ${effect ? `<section class="effect-status ${detail.chain_state==='effect_failed' ? 'effect-error' : ''}">
      <strong>${escape(active ? effect.stage || state : state)}</strong>
      ${effect.reason_text ? `<p>${reasonLine(effect)}</p>` : ''}
      <p>已用 ${count(effect.used_tokens || 0)} tokens · ${count(effect.image_calls || 0)} 次图片调用 · ${escape(effectAccounting(effect))}</p>
      <small>${escape(effect.run_id || '')} · 开始 ${time(effect.started_at || effect.created_at)}
      ${effect.finished_at ? ' · 结束 '+time(effect.finished_at) : ''}</small>
      ${active ? `<div class="effect-progress"><span>${progress?.label ? escape(progress.label)+' ' : ''}已出 ${count(progress?.done || 0)}${progress?.total ? '/'+count(progress.total) : ''} 张</span>
        ${progress?.total ? `<progress aria-label="出图进度" value="${progress.done}" max="${progress.total}"></progress>` : ''}</div>` : ''}
      ${cancellable ? `<button type="button" data-action="chain-effect-cancel" data-key="${key}" ${busy}>取消生成</button>` : ''}
    </section>` : ''}
    ${info || effect?.skill_sha256 ? `<p class="effect-meta">${info ? `${escape(info.category)} · ${escape(info.colors.join('、'))} · 尺码 ${escape(info.sizes.join('、'))}` : ''}
      ${effect?.skill_sha256 ? `<span>Skill <code title="${escape(effect.skill_sha256)}">${escape(effect.skill_sha256.slice(0,12))}</code></span>` : ''}</p>` : ''}
    ${hasOutputs || effect.album_slots || (effect?.target && active) ? effectPreview(effect) : ''}
    ${effect?.revisions?.length ? `<details id="effect-revisions" class="effect-records"><summary>图片版本（${effect.revisions.length}）</summary>
      ${effect.revisions.map(revision => `<div class="effect-revision"><strong>第 ${revision.revision} 版</strong>
        ${effectOutputGrid(revision.outputs)}</div>`).join('')}</details>` : ''}
  </section>`;
}
function readEffectImage(file) {
  return new Promise((resolve,reject) => {
    const reader = new FileReader();
    reader.addEventListener('load', () => resolve(reader.result.split(',')[1]));
    reader.addEventListener('error', () => reject(new Error('无法读取商品图。')));
    reader.readAsDataURL(file);
  });
}
async function readSkillLogo(file) {
  if (file.type!=='image/svg+xml' && !file.name.toLowerCase().endsWith('.svg')) return readEffectImage(file);
  if (file.size>5_000_000) throw new Error('品牌标志不能超过 5 MB。');
  const url=URL.createObjectURL(new Blob([file],{type:'image/svg+xml'}));
  try {
    const image=new Image();
    image.src=url;
    await image.decode();
    const scale=Math.min(1,1024/Math.max(image.naturalWidth,image.naturalHeight));
    const canvas=document.createElement('canvas');
    canvas.width=Math.max(1,Math.round(image.naturalWidth*scale));
    canvas.height=Math.max(1,Math.round(image.naturalHeight*scale));
    canvas.getContext('2d').drawImage(image,0,0,canvas.width,canvas.height);
    return canvas.toDataURL('image/png').split(',')[1];
  } catch {
    throw new Error('无法读取 SVG 品牌标志，请检查文件。');
  } finally {
    URL.revokeObjectURL(url);
  }
}
function batchReviewPanel(review,key,busy,libraryGeneration=false) {
  const batch=review.batch, next=review.next_batch;
  const chosen=new Set(chainDrafts.get('slots') || []);
  const rows=review.comparison.map(row => `<li class="batch-slot${row.blocked_reason ? ' blocked' : ''}">
    <strong>${row.position}. ${escape(row.title)}</strong>
    <div class="batch-pair"><div><small>原图</small>${row.source_url ? renderMedia({url:row.source_url},`原图 ${row.position}`) : '<p class="audit-subtle">无原图</p>'}</div>
      <div><small>效果图</small>${row.output_url ? renderMedia({url:row.output_url},`效果图 ${row.position}`) :
        `<p class="audit-subtle">${row.blocked_reason ? '已拦截：'+escape(row.blocked_reason) : '未生成'}</p>`}</div></div>
    ${row.output_url ? `<label class="batch-pick"><input type="checkbox" data-slot="${escape(row.slot)}" ${chosen.has(row.slot) ? 'checked' : ''}> 返修这张</label>` : ''}</li>`).join('');
  return `<section class="chain-panel batch-review" aria-label="${escape(batch.label)}确认"><h3>${escape(batch.label)}已生成，是否继续生成${escape(batch.next_label)}？</h3>
    <p class="flow-reason">计划 ${count(review.planned)} / 可出 ${count(review.planned-review.blocked)} / 拦截 ${count(review.blocked)} · 已生成 ${count(review.generated)} 张</p>
    <ol class="batch-slots">${rows}</ol>
    ${next ? `<p class="flow-reason">继续将生成${escape(next.label)} ${count(next.occurrences)} 个图位，预计 ${count(next.tokens)} tokens、${count(next.image_calls)} 次图片调用；
      剩余 ${next.remaining.tokens==null ? '不限' : count(next.remaining.tokens)} tokens、${count(next.remaining.image_calls)} 次图片调用。${next.sufficient ? '' : '剩余额度不足，不能继续。'}</p>` : ''}
    <label>返修原因 <select id="chain-reason">${['保真','美工排版','模特站位'].map(reason =>
      `<option ${chainDrafts.get('reason')===reason ? 'selected' : ''}>${reason}</option>`).join('')}</select></label>
    <label>意见 <textarea id="chain-feedback" maxlength="10000">${chainField('feedback','')}</textarea></label>
    <div class="capture-actions">
      <button type="button" class="primary" data-action="chain-review" data-key="${key}" data-review="continue" ${busy || (next && !next.sufficient ? 'disabled' : '')}>${libraryGeneration ? '通过并生成' : '继续生成'}${escape(batch.next_label)}</button>
      <button type="button" data-action="chain-review" data-key="${key}" data-review="approve" ${busy}>到此结束</button>
      <button type="button" data-action="chain-review" data-key="${key}" data-review="changes" ${busy}>返修${chosen.size ? '所选 '+chosen.size+' 张' : '全部'}</button>
      <button type="button" data-action="chain-review" data-key="${key}" data-review="reject" ${busy}>拒绝</button></div></section>`;
}
async function confirmContinue(review) {
  const dialog=$('effect-confirm-dialog'), next=review.next_batch;
  $('effect-confirm-title').textContent=`确认继续生成${review.batch.next_label}`;
  dialog.querySelector('button[value=generate]').textContent='确认继续';
  replace($('effect-confirm-content'), `<dl class="effect-confirm-facts">
    <div><dt>本批</dt><dd>${escape(next.label)} · ${count(next.occurrences)} 个图位 · ${count(next.plan_calls)} 次规划调用</dd></div>
    <div><dt>预计用量</dt><dd>${count(next.tokens)} tokens · ${count(next.image_calls)} 次图片调用</dd></div>
    <div><dt>已用</dt><dd>${count(next.used.tokens)} tokens · ${count(next.used.image_calls)} 次图片调用</dd></div>
    <div><dt>剩余</dt><dd>${next.remaining.tokens==null ? '不限' : count(next.remaining.tokens)} tokens · ${count(next.remaining.image_calls)} 次图片调用</dd></div></dl>
    <p class="audit-subtle">预计值按本次主图的实际平均用量估算；额度不足时不会自动追加。</p>`);
  dialog.returnValue='cancel';
  const done=new Promise(resolve => dialog.addEventListener('close',() => {
    replace($('effect-confirm-content'),'');
    $('effect-confirm-title').textContent='确认生成效果图';
    dialog.querySelector('button[value=generate]').textContent='确认生成';
    resolve(dialog.returnValue==='generate');
  },{once:true}));
  dialog.showModal();
  return done;
}

function chainPanels(detail) {
  const owner = detail.skill_run ? detail.effect_owner || detail.id : detail.collection_only && detail.item_id;
  if (!owner) return '';
  const key = escape(owner);
  const busy = collectionActions.has(owner) ? 'disabled' : '';
  const panels = detail.skill_run ? [] : [skillPanel(detail, key, busy)];
  if (detail.chain_state === 'distill_paused' && detail.distill) {
    const pause = detail.distill;
    panels.push(`<p class="flow-reason">${reasonLine(pause) || '蒸馏已暂停'} · 已使用 ${count(pause.used || 0)} tokens</p>`);
  }
  const change = detail.model_switch;
  if (change) {
    panels.push(`<section class="chain-panel" aria-label="确认模型变更"><h3>确认模型变更</h3>
      <p>${escape(change.note)}</p><p>按单次输入 ${count(change.input_tokens)}、输出 ${count(change.output_tokens)} tokens 估算。</p>
      <ul>${change.models.map(model => `<li>${escape(model.model)} · 每百万 tokens 输入 ${escape(model.input_per_million)}、
        输出 ${escape(model.output_per_million)} ${escape(change.currency)} · 单次预计 ${escape(model.estimated_cost)} ${escape(change.currency)}</li>`).join('')}</ul>
      <button type="button" data-action="chain-model-switch" data-key="${key}" data-hash="${escape(change.hash)}" ${busy}>确认换模型并继续</button></section>`);
  }
  const gate = detail.token_gate;
  if (gate) {
    const used = count(gate.used), ceiling = count(gate.ceiling);
    panels.push(`<section class="chain-panel" aria-label="token 授权"><h3>已达 token 上限</h3>
      <p class="flow-reason">本轮已使用 ${used} / 上限 ${ceiling} tokens，已暂停。填写追加额度后点击【允许继续】，从暂停处继续执行，不会重置已用量。</p>
      ${gate.max_add > 0 ? `<label>追加 tokens <input type="number" id="chain-add-tokens" min="1" max="${gate.max_add}" step="1" value="${chainField('add_tokens', Math.min(1000000, gate.max_add))}"></label>
      <span class="flow-reason">最多还可追加 ${count(gate.max_add)}（总上限 ${count(gate.max_total)}）</span>
      <button type="button" data-action="chain-tokens" data-key="${key}" ${busy}>允许继续</button>` :
      '<p class="flow-reason">已到系统允许的最高总额度，无法继续追加。</p>'}</section>`);
  }
  const overrun = detail.call_overrun;
  if (overrun) {
    panels.push(`<section class="chain-panel" aria-label="单次调用超出预留"><h3>单次调用输出超出预留</h3>
      <p class="flow-reason">${escape(overrun.model)} 在 ${escape(overrun.stage)} 这一步实际输出 ${count(overrun.actual_output)} tokens，超过本次预留的 ${count(overrun.reserved_output)}，已暂停。该任务使用创建时的配置（单次输出 ${count(overrun.configured_output)} tokens），已使用 ${count(overrun.used)} tokens。</p></section>`);
  }
  if (detail.skill_run) panels.push(effectPanel(detail,key,busy));
  if (detail.album_copy && !detail.read_only) {
    panels.push(`<form id="album-copy-form" class="chain-panel" data-run="${key}" data-hash="${escape(detail.album_copy.hash)}">
      <h3>核对识别文案</h3><p>文案来自本次商品原图。可以修改文字，或清空以移除整张卖点卡。</p>
      ${detail.album_copy.points.map((point,index) => `<label>识别 ${index+1}<input name="point" maxlength="160" value="${escape(point.text)}"></label>`).join('')}
      <button type="submit" ${busy}>确认文案并生成</button></form>`);
  }
  if (detail.can_start_distill) {
    panels.push(`<button type="button" data-action="chain-start-distill" data-key="${key}" ${busy}>开始蒸馏</button>`);
  }
  if(detail.skill_review_url) panels.push(`<a href="${escape(detail.skill_review_url)}">打开 Skill 审核页</a>`);
  if (detail.can_redistill) {
    panels.push(`<section class="chain-panel" aria-label="重新蒸馏"><h3>蒸馏未完成</h3>
      <p class="flow-reason">沿用同一份已采集的商品集合重新蒸馏。</p>
      <button type="button" data-action="chain-redistill" data-key="${key}" ${busy}>重新蒸馏</button></section>`);
  }
  const review = detail.skill_run && !detail.read_only && detail.final_review;
  if (review?.batch) panels.push(batchReviewPanel(review,key,busy,true));
  else if (review) {
    const slotRows=detail.effect?.album_slots;
    const missing=slotRows?.some(slot => !slot.output);
    const chosen=new Set(chainDrafts.get('slots') || []);
    panels.push(`<section class="chain-panel" aria-label="最终人工确认"><h3>${detail.main_only ? '主图待审核' : '效果图待最终确认'}</h3>
      <p class="flow-reason">共 ${count(review.slots.length)} 张，通过后可下载交付包。</p>
      ${detail.main_only && review.quality_flagged ? `<p class="flow-reason">自动质检标记了 ${count(review.quality_flagged)} 张，请对照原图复核。</p>` : ''}
      ${slotRows?.filter(slot => slot.output).map(slot => `<label><input type="checkbox" data-slot="${escape(slot.id)}" ${chosen.has(slot.id) ? 'checked' : ''}> 返修第 ${slot.position} 位 · ${escape(slot.title)}</label>`).join('') || ''}
      <label>返修原因 <select id="chain-reason">${['保真','美工排版','模特站位'].map(reason =>
        `<option ${chainDrafts.get('reason')===reason ? 'selected' : ''}>${reason}</option>`).join('')}</select></label>
      <label>意见 <textarea id="chain-feedback" maxlength="10000">${chainField('feedback','')}</textarea></label>
      <div class="capture-actions">
        <button type="button" data-action="chain-review" data-key="${key}" data-review="approve" ${missing ? 'data-partial="true"' : ''} ${busy || (!review.slots.length ? 'disabled' : '')}>${missing ? '接受部分交付' : '通过'}</button>
        <button type="button" data-action="chain-review" data-key="${key}" data-review="changes" ${busy}>返修</button>
        <button type="button" data-action="chain-review" data-key="${key}" data-review="reject" ${busy}>拒绝</button></div></section>`);
  }
  panels.push(attemptsPanel(detail.attempts));
  return panels.join('');
}
document.addEventListener('submit',async event => {
  const form=event.target;
  if (!(form instanceof HTMLFormElement) || form.id!=='album-copy-form') return;
  event.preventDefault();
  const key=form.dataset.run;
  if (collectionActions.has(key)) return;
  collectionActions.add(key);
  const button=form.querySelector('button');
  button.disabled=true;
  try {
    const points=new FormData(form).getAll('point').map(value => value.trim() || null);
    await collectionWrite(`/v1/workbench/runs/${encodeURIComponent(key)}/album-copy`,JSON.stringify({hash:form.dataset.hash,points}));
    toast('文案已确认，任务继续生成。');
    refresh();
  } catch (error) {
    toast(error.message);
  } finally {
    collectionActions.delete(key);
    button.disabled=false;
  }
});
document.addEventListener('input', event => {
  const names = {'chain-add-tokens':'add_tokens','chain-reason':'reason','chain-feedback':'feedback','chain-skill-feedback':'skill_feedback'};
  if (names[event.target.id]) chainDrafts.set(names[event.target.id], event.target.value);
  if (event.target.id==='audit-search') {
    chainDrafts.set('skill_query',event.target.value);
    replace($('audit-rules'),ruleCards(ui.detail.reviewedSkill,
      chainDrafts.get('skill_dimension')==='all' ? null : chainDrafts.get('skill_dimension'),
      chainDrafts.get('skill_scope') || 'all',event.target.value));
  }
  if (event.target.id === 'chain-skill-feedback') {
    const button = document.querySelector('[data-action="chain-skill-review"][data-review="changes"]');
    if (button) button.disabled = !event.target.value.trim() || collectionActions.has(button.dataset.key);
  }
});
document.addEventListener('change', event => {
  if (event.target.id==='audit-dimension') {
    chainDrafts.set('skill_dimension',event.target.value);
    renderWorkflow();
  }
  if (event.target.id === 'chain-skill-refresh') chainDrafts.set('skill_refresh', event.target.checked);
  if (event.target.id === 'skill-scope') {
    chainDrafts.set('skill_scope', event.target.value);
    renderWorkflow();
    $('skill-scope')?.focus();
  }
  if (event.target.id === 'chain-reason') chainDrafts.set('reason', event.target.value);
  if (event.target.dataset?.slot) {
    const slots = new Set(chainDrafts.get('slots') || []);
    event.target.checked ? slots.add(event.target.dataset.slot) : slots.delete(event.target.dataset.slot);
    chainDrafts.set('slots', [...slots]);
    const button = document.querySelector('[data-action="chain-review"][data-review="changes"]');
    if (button) button.textContent = slots.size ? `返修所选 ${slots.size} 张` : '返修全部';
  }
});
const splitList = value => value.split(/[,，、\s]+/).map(part => part.trim()).filter(Boolean);
async function chainAction(button, action, key) {
  if (collectionActions.has(key)) return;
  const detail = currentTab()==='skills' ? ui.skillDetail : ui.detail;
  const value = id => $(id)?.value ?? '';
  let path, body, done;
  if (action === 'tokens') {
    const add = Number(value('chain-add-tokens'));
    if (!Number.isInteger(add) || add <= 0) return toast('请输入要追加的 token 数量。');
    path = 'tokens'; body = {add_tokens:add}; done = '已授权，任务继续执行。';
  } else if (action === 'model-switch') {
    path = 'model-switch'; body = {hash:button.dataset.hash}; done = '已确认模型变更。';
  } else if (action === 'skill-review') {
    const review = button.dataset.review;
    if (review === 'reject' && !window.confirm('确定拒绝这个 Skill 吗？')) return;
    path = 'skill-review';
    body = {action:review, hash:button.dataset.hash};
    if (review === 'changes') {
      body.feedback = value('chain-skill-feedback').trim();
      if (!body.feedback) return toast('请填写返修意见。');
      body.refresh_observations = $('chain-skill-refresh').checked;
    }
    done = '已提交 Skill 审核决定。';
  } else if (action === 'start-distill') {
    path = action; body = {}; done = '已提交蒸馏。';
  } else if (action === 'redistill') {
    path = 'redistill'; body = {}; done = '已重新开始蒸馏。';
  } else if (action === 'effect-cancel') {
    const effect=detail.effect;
    if (!effect || !window.confirm('取消本次生成？已产生的费用和图片会保留。')) return;
    path='effect-cancel'; body={run_id:effect.run_id,run_version:effect.version};
    done='已提交取消。';
  } else {
    const review = button.dataset.review;
    const pending = detail.final_review;
    if (review === 'reject' && !window.confirm('确定拒绝这组效果图吗？')) return;
    if (review === 'continue' && !await confirmContinue(pending)) return;
    if (review === 'approve' && pending?.batch && !window.confirm(`只保留${pending.batch.label}，不再生成${pending.batch.next_label}？`)) return;
    if (button.dataset.partial && !window.confirm('相册仍有待补图位。确定接受部分主图交付？')) return;
    path = 'final-review';
    body = {action:review, feedback:value('chain-feedback')};
    if (button.dataset.partial) body.partial=true;
    if (pending?.hash)body.review_hash=pending.hash;
    if (review === 'changes') {
      body.reason = value('chain-reason');
      const slots = chainDrafts.get('slots');
      if ((pending?.batch || detail.effect?.album_slots) && slots?.length) body.slots = slots;
    }
    done = {approve:pending?.batch ? `已结束，只保留${pending.batch.label}。` : '已通过，任务完成。', changes:'已提交返修。',
      reject:'已拒绝，可重新生成。', continue:`已确认，开始生成${pending?.batch?.next_label || ''}。`}[review];
  }
  collectionActions.add(key);
  button.disabled = true;
  try {
    const resource = detail.skill_run && !detail.effect_owner ? 'runs' : 'items';
    await collectionWrite('/v1/workbench/' + resource + '/' + encodeURIComponent(key) + '/' + path, JSON.stringify(body));
    chainDrafts.clear();
    toast(done);
    await refresh();
  } catch (error) {
    if (error.status === 401) disconnect(error.message);
    else toast(error.message);
  } finally {
    collectionActions.delete(key);
    button.disabled = false;
  }
}

function renderWorkflow() {
  const detail = ui.detail;
  if (!ui.chosen) {
    replace($('workflow'), '<section class="flow empty-flow"><div class="diagram"><h2>执行流程</h2><p>队列有任务后，这里会显示当前执行阶段和采集明细。</p></div></section>');
    return;
  }
  if (!detail || detail.id !== ui.chosen) {
    replace($('workflow'), '<section class="flow empty-flow"><div class="diagram"><h2>执行流程</h2><p>正在读取任务…</p></div></section>');
    return;
  }
  const view = $('workflow');
  const [state, status] = queueState(detail);
  const statusClass = ['review','external','failed'].includes(state) ? 'waiting' : state === 'running' ? '' : 'quiet';
  const currentPhase = currentStep(detail);
  const explanation = detail.reason_text || reasons[detail.reason] || reasons[detail.phases[currentPhase]?.reason] || phaseNames[detail.phases[currentPhase]?.name];
  const recovery = detail.collection_recovery;
  const recoveryButton = recovery && (!detail.stage || detail.stage==='failed') ? `<div class="capture-actions">${recovery.verification?.status === 'running' ?
    '<span class="flow-reason">人工验证进行中，通过后将继续采集。</span>' : recovery.manual_verification ?
    `<button type="button" data-action="collection-verify" data-key="${escape(recovery.item)}" ${collectionActions.has(recovery.item) ? 'disabled' : ''}>打开天猫验证</button>` :
    recovery.actions.includes('inspect_platform_restriction') ? '<span class="flow-reason">账号已暂停，等待平台访问恢复。</span>' :
    `<button type="button" data-action="collection-retry" data-key="${escape(recovery.item)}">${recovery.actions.includes('restart_collection') ? '从头采集' : '继续采集'}</button>`}
    ${[verificationMessage(recovery.verification),restrictionMessage(recovery.restricted_until)].filter(Boolean)
      .map(message => `<p class="flow-reason">${escape(message)}</p>`).join('')}</div>` : '';
  const hasReferences = detail.collection.products.some(product => product.cover);
  const flow = `<section class="flow" aria-labelledby="run-title"><div class="diagram">
    <header class="diagram-head"><div><div class="diagram-context"><p>执行流程</p><span class="flow-status ${statusClass}"><span class="dot" aria-hidden="true"></span>${escape(status)}</span></div>
    <h2 id="run-title">${escape(nameOf(detail))}</h2></div>
    <div class="diagram-time">${detail.updated_at ? `<time>${time(detail.updated_at)} 更新</time>` : ''}${detail.is_mock ? '<span class="mock-label">MOCK 演示</span>' : ''}</div></header>
      <ol class="route route-five" aria-label="执行阶段">${taskRoute(detail,currentPhase)}</ol>
    ${explanation ? `<p class="flow-reason">${escape(collectionStage(detail) || explanation)}</p>` : ''}
    ${detail.stage && detail.stage!=='failed' ? collectionControls(detail) : ''}${recoveryButton}
    ${manualPanel(detail)}${!detail.manual_import && detail.screenshot_url ? pauseEvidence(detail) : ''}${operationPanel(detail.operations)}
    ${chainPanels(detail)}
    ${capturePanel(detail)}</div>
    <div class="task-outputs" aria-label="当前任务产物"><h3>任务产物</h3>
      <div class="output-unit"><strong>参考图</strong>
        ${hasReferences ? `<button type="button" data-action="gallery" data-key="">查看图片</button>` : '<span>暂无</span>'}</div>
      <div class="output-unit"><strong>Skill</strong>
        ${detail.skills.length ? `<button type="button" data-action="task-skills" data-key="">查看 ${detail.skills.length} 个</button>` : '<span>暂无产物</span>'}</div>
    </div></section>`;
  const before = view.rendered;
  replace(view,flow);
  drawTransfers();
  if (before !== flow && currentPhase && ui.phase !== detail.id + currentPhase) {
    view.querySelector('[aria-current=step]')?.classList.add('new-phase');
  }
  ui.phase = detail.id + (currentPhase ?? '');
}

function skillTitle(skill) {
  return [skill.brand, skill.category].filter(Boolean).length
    ? nameOf({...skill,id:skill.name}) + ' Skill'
    : skill.name;
}
function skillState(skill) {
  return skill.status === 'approved' ? 'done' : ['pending','changes_requested'].includes(skill.status) ? 'review' : 'queued';
}
function downloadButton(path, filename, label='下载 Skill') {
  return `<button class="download" type="button" data-action="download" data-key="${escape(path)}" data-filename="${escape(filename)}"><span class="download-mark" aria-hidden="true">↓</span> ${escape(label)}</button>`;
}
function skillButton(skill) {
  return `<button type="button" data-action="skill" data-key="${escape(skillKey(skill))}">查看 Skill</button>`;
}

const matchesSkill = (run, skill) => run.source_id === skill.source_id && run.skill_sha256 === (skill.runtime_id || skill.id);
const skillRunAction = run => chainPending.has(run.chain_state);
const skillRunName = run => (run.brand ? run.brand + ' · ' : '') + (run.category || '商品出图');
const skillVersion = skill => skill.version != null ? ' · v' + escape(skill.version) : '';

function renderLibrary() {
  if (ui.skills === null) {
    replace($('library'), '<p class="empty">正在读取 Skill…</p>');
    return;
  }
  const params = query();
  const pipeline = ui.pipeline || [];
  const brands = [...new Set([...ui.skills,...pipeline.filter(row=>row.fidelity)].map(skill => skill.brand).filter(Boolean))].sort((a,b) => a.localeCompare(b,'zh-CN'));
  replace($('skill-brand'), '<option value="">全部品牌</option>' + brands.map(brand => `<option value="${escape(brand)}">${escape(brand)}</option>`).join(''));
  $('skill-brand').value = brands.includes(params.get('brand')) ? params.get('brand') : '';
  const search = params.get('q') ?? '';
  if ($('skill-search').value !== search) $('skill-search').value = search;
  const needle = search.trim().toLocaleLowerCase();
  const brand = $('skill-brand').value;
  const filtered = ui.skills.filter(skill => (!brand || brand === skill.brand) &&
    [skillTitle(skill), skill.name, skill.source_id, skill.brand, skill.category].some(field => String(field ?? '').toLocaleLowerCase().includes(needle)));
  const visible = pipeline.filter(row=>(!brand || row.brand===brand) &&
    [row.brand,row.version,row.id].some(s=>String(s??'').toLocaleLowerCase().includes(needle)));
  renderPipeline(pipeline,visible);
  const published = visible.filter(row=>row.fidelity).length;
  $('library-count').textContent = count(filtered.length+published) + ' 个';
  if (!filtered.length) {
    if(published){replace($('library'),'');return;}
    const message = ui.skills.length || pipeline.some(row=>row.fidelity) ? '没有符合条件的 Skill。可以清除搜索或切换品牌。' : '当前数据目录还没有已生成的 Skill。';
    replace($('library'), `<div class="section"><p class="empty">${message}</p></div>`);
    return;
  }
  replace($('library'),`<ul class="cover-grid" aria-label="已生成的 Skill">${filtered.map(skill => {
    const caption = skill.brand || '来源品牌未记录';
    const cover = skill.cover ? `<img data-image="${escape(skill.cover)}" alt="${escape(caption)}采集封面">` : '<span class="cover-empty">暂无品牌采集图</span>';
    const runs = ui.skillRuns?.filter(run => matchesSkill(run,skill)) || [];
    return `<li class="cover-card"><figure>${cover}</figure><div class="cover-copy">
      <div class="cover-meta"><span class="brand-name">${escape(caption)}</span><span class="state ${skillState(skill)}">${escape(labels[skill.status] ?? '已产出')}</span></div>
      <h2>${escape(skillTitle(skill))}</h2><p>${escape(skill.filename)}${skill.is_mock ? ' · MOCK 演示' : ''}</p>
      <div class="cover-meta cover-source"><span>来源任务 ${skill.archived ? escape(skill.source_id) : `<a href="${runURL(skill.source_id)}" data-route>${escape(skill.source_id)}</a>`}</span>
        <span class="file-spec">${skill.version != null ? 'v' + escape(skill.version) : '版本未记录'}</span></div>
      </div><div class="cover-actions">
        ${skill.status === 'approved' ? `<button type="button" class="primary skill-generate" data-action="skill-generate" data-key="${escape(skillKey(skill))}">用此 Skill 生成</button>` : ''}
        ${runs.length ? `<a class="skill-card-runs" href="${escape(skillRunURL({skill:skillKey(skill)}))}" data-route>查看出图 ${count(runs.length)} 轮${runs.some(skillRunAction) ? ` · ${count(runs.filter(skillRunAction).length)} 待处理` : ''}</a>` : ''}
        ${skillButton(skill)}${downloadButton(skill.download,skill.filename)}</div></li>`;
  }).join('')}</ul>`);
}

function selectedSkillRun() {
  const scope = query().get('skill');
  const scoped = ui.skills?.find(skill => skillKey(skill) === scope);
  const runs = (ui.skillRuns || []).filter(run => !scoped || matchesSkill(run,scoped));
  const requested = query().get('run');
  return {scoped,runs,selected:runs.find(run => run.id===requested) ||
    runs.find(run => ['effect_batch_review','effect_review'].includes(run.chain_state)) || runs[0]};
}

function renderSkillWorkspace() {
  if (ui.skillRuns === null) {
    replace($('skill-run-list'),'<p class="empty">正在读取出图任务…</p>');
    return;
  }
  const {scoped,runs,selected} = selectedSkillRun();
  const pending = ui.skillRuns.filter(skillRunAction).length;
  $('skill-action-count').textContent = `${count(pending)} 待处理`;
  $('skill-action-count').hidden = !pending;
  const active = run => ['queued','running','cancelling'].includes(run.status) || run.chain_state==='generating';
  const hasImages = run => Boolean(run.effect.output_count);
  const filters = {action:skillRunAction,active,results:hasImages};
  const filter = filters[$('skill-run-filter').value];
  const rows = filter ? runs.filter(filter) : runs;
  $('skill-queue-summary').textContent = `${count(runs.length)} 轮 · ${count(runs.filter(skillRunAction).length)} 待处理 · ${count(runs.filter(hasImages).length)} 有结果`;
  replace($('skill-run-scope'), scoped ? `<p class="skill-run-scope">${escape(skillTitle(scoped))}${skillVersion(scoped)}
    <a href="${escape(skillRunURL())}" data-route>查看所有 Skill 的出图任务</a></p>` : '');
  replace($('skill-run-list'), rows.length ? `<ul class="skill-run-list" aria-label="出图任务列表">${rows.map(run => {
    const [tone,label] = queueState(run);
    const skill = ui.skills?.find(card => matchesSkill(run,card));
    return `<li><a href="${escape(skillRunURL({run:run.id,skill:scoped && skillKey(scoped)}))}" data-route ${run.id===selected?.id ? 'aria-current="true"' : ''}>
      ${run.cover ? `<img data-image="${escape(run.cover)}" alt="生成效果图预览">` : ''}
      <span class="skill-run-copy"><strong>${escape(skillRunName(run))}</strong>
      <span>${skill ? escape(skillTitle(skill)) + skillVersion(skill) : 'Skill ' + escape(run.skill_sha256?.slice(0,8) || '')}</span>
      <span><time>${time(run.effect.created_at)}</time> · ${count(run.effect.output_count)} 张</span></span>
      <span class="state ${tone}">${escape(label)}</span></a></li>`;
  }).join('')}</ul>` : '<p class="empty">' + (runs.length ? '没有符合筛选条件的任务。' : '暂无出图任务。') + '</p>');
  const detail = ui.skillDetail;
  if (!selected || detail?.id!==selected.id) {
    replace($('skill-workflow'), selected ? '<p class="empty">正在读取出图进度…</p>' : '');
    return;
  }
  const source = ui.skills?.find(card => matchesSkill(detail,card));
  const [tone,label] = queueState(detail);
  replace($('skill-workflow'), `<section class="flow skill-flow" aria-labelledby="skill-flow-title"><div class="diagram">
    <header class="diagram-head"><div><div class="diagram-context"><p>出图执行流程</p>
      <span class="flow-status ${tone==='review' || tone==='failed' ? 'waiting' : ''}">${escape(label)}</span></div>
      <h2 id="skill-flow-title">${escape(skillRunName(detail))}</h2></div></header>
    <p class="skill-flow-source">${source ? `${escape(skillTitle(source))}${skillVersion(source)}` : 'Skill ' + escape(detail.skill_sha256?.slice(0,12) || '')}</p>
    <ol class="route ${detail.steps.length===5 ? 'route-five' : 'route-three'}" aria-label="出图执行阶段">${detail.steps.map(step => {
      const css = {done:'done',pending:'future',active:'active',waiting:'active waiting',failed:'error'}[step.state];
      return `<li class="${css}" data-phase="${escape(step.key)}" ${['active','waiting','failed'].includes(step.state) ? 'aria-current="step"' : ''}>
        <span class="route-symbol" aria-hidden="true">${step.state==='done' ? '✓' : '·'}</span><strong>${escape(step.label)}</strong></li>`;
    }).join('')}</ol>
    ${chainPanels(detail)}
    ${detail.delivery ? `<div class="skill-delivery">${downloadButton(detail.delivery.url,'套图交付.zip','下载交付包')}</div>` : ''}
  </div></section>`);
}

function renderAlbums() {
  if (ui.albums === null) {
    replace($('albums'), '<p class="empty">正在读取图库…</p>');
    return;
  }
  replace($('albums'), [['generated','生成效果图'],['capture','采集原图']].map(([kind,label]) => {
    const cards = ui.albums.filter(album => album.kind === kind).map(album => {
      const images = album.groups.flatMap(group => group.images);
      return `<li class="cover-card album-card"><button type="button" data-action="album" data-key="${escape(album.id)}"
        aria-label="查看${escape(album.title)}${label}"><figure><img data-image="${escape(images[0].url)}" alt="${escape(images[0].caption)}"></figure>
        <div class="cover-copy"><h2>${escape(album.title)}</h2><p>${count(images.length)} 张 · ${escape(album.source)}</p></div></button></li>`;
    });
    return `<section class="album-section" aria-label="${label}"><h2>${label}</h2>
      ${cards.length ? `<ul class="cover-grid">${cards.join('')}</ul>` : '<p class="empty">暂无图片。</p>'}</section>`;
  }).join(''));
}

function openAlbum(key) {
  const album = ui.albums?.find(item => item.id === key);
  if (!album) return;
  dialogVersion++;
  openDetail(album.title + (album.kind === 'generated' ? ' · 生成效果图' : ' · 采集原图'));
  replace($('detail-content'), album.groups.map(group => `<section class="gallery-group">
    <h3>${escape(group.title)} <span class="album-total">${count(group.images.length)} 张</span>${sourceLink(group.source_url)}</h3>
    <div class="gallery">${group.images.map(image => renderMedia(image,image.caption)).join('')}</div></section>`).join(''));
}

function renderView() {
  const tab = currentTab();
  $('overview').hidden = tab !== 'overview';
  $('skills').hidden = tab !== 'skills';
  $('images').hidden = tab !== 'images';
  $('accounts').hidden = tab !== 'accounts';
  for (const item of ['overview','skills','images','accounts']) {
    if (item === tab) $(item + '-link').setAttribute('aria-current','page');
    else $(item + '-link').removeAttribute('aria-current');
  }
  if (ui.skills !== null) {
    $('skill-count').textContent = count(ui.skills.length);
    $('skill-count').hidden = false;
  } else {
    $('skill-count').hidden = true;
  }
  if (tab === 'overview') {
    renderQueue();
    renderWorkflow();
  } else if (tab === 'accounts') {
    renderAccounts(ui.platforms || []);
    renderRepairs(ui.repairs || []);
  } else if (tab === 'images') {
    renderAlbums();
  } else {
    renderLibrary();
    renderSkillWorkspace();
  }
}

async function refresh(initial=false) {
  const session = ui.session;
  const version = ++ui.version;
  clearTimeout(ui.timer);
  try {
    const overview = await data('/v1/workbench?view=collection',session);
    if (version !== ui.version) return;
    ui.pipeline = overview.pipeline || [];
    if (currentTab()!=='skills') renderPipeline(ui.pipeline);
    ui.jobs = overview.jobs.sort((a,b) => taskSort(a) - taskSort(b));
    ui.pending = overview.pending;
    const requested = query().get('run');
    const migratedLink = currentTab()==='overview' && overview.skill_run_ids?.includes(requested);
    if (migratedLink) history.replaceState(null,'',skillRunURL({run:requested}));
    const selected = ui.jobs.find(job => job.id === requested) ?? ui.jobs[0];
    ui.chosen = selected?.id ?? null;
    if (!selected) ui.detail = null;
    const tab = currentTab();
    if (initial) {
      $('nav').hidden = false;
      $('local').hidden = false;
    }
    const outcomes = await Promise.allSettled([
      tab === 'overview' && selected ? data(detailURL(selected.id) + '?view=collection',session) : null,
      ui.skillCursor !== overview.cursor || ui.skills === null ? data('/v1/workbench/skills',session) : null,
      tab === 'images' ? data('/v1/workbench/images',session) : null,
      tab === 'skills' ? data('/v1/workbench/skill-runs',session) : null,
      tab === 'accounts' || (tab === 'overview' && !ui.platforms) ? data('/v1/workbench/platform-accounts',session) : null,
    ]);
    if (version !== ui.version) return;
    let failure = outcomes.find(result => result.status === 'rejected');
    if (outcomes[0].value) {
      const detail = outcomes[0].value;
      if (ui.detail?.id!==detail.id)chainDrafts.clear();
      if (detail.item_id && detail.skill_review && (detail.skill_review.status!=='approved' || chainDrafts.get('show_skill'))) {
        const previous = ui.detail?.id === detail.id ? ui.detail : null;
        if (previous?.reviewedSkill && previous.skill_review.hash === detail.skill_review.hash &&
            previous.skill_review.status === detail.skill_review.status && previous.skillDataCursor === overview.cursor) {
          detail.reviewedSkill = previous.reviewedSkill;
        } else {
          try { detail.reviewedSkill = await data('/v1/workbench/items/' + encodeURIComponent(detail.item_id) + '/skill',session); }
          catch (error) { detail.skillError = error.message; }
        }
        detail.skillDataCursor = overview.cursor;
      }
      if (version !== ui.version) return;
      ui.detail = detail;
    }
    if (outcomes[1].value) {
      ui.skills = outcomes[1].value.skills;
      ui.skillCursor = overview.cursor;
    }
    if (outcomes[2].value) ui.albums = outcomes[2].value.albums;
    if (outcomes[4].value) {ui.platforms = outcomes[4].value.platforms; ui.repairs = outcomes[4].value.repairs; renderCollectionProfiles();}
    if (outcomes[3].value) {
      ui.skillRuns = outcomes[3].value.runs;
      const {selected:skillRun} = selectedSkillRun();
      try {
        const detail = skillRun ? await data('/v1/workbench/skill-runs/' + encodeURIComponent(skillRun.id),session) : null;
        if (version !== ui.version) return;
        if (ui.skillDetail?.id!==detail?.id) chainDrafts.clear();
        ui.skillDetail = detail;
      } catch (reason) {
        if (version !== ui.version) return;
        failure ||= {reason};
      }
    }
    if (failure?.reason.status === 401) throw failure.reason;
    $('connection').textContent = failure ? '数据读取异常' : '本机服务在线';
    notice(failure ? '部分数据暂时无法读取，页面会自动重试。' : '');
    renderView();
    if (tab==='skills' && (initial || migratedLink) && location.hash==='#skill-queue') $('skill-queue').scrollIntoView({block:'start'});
    if (failure && tab === 'overview' && selected && ui.detail?.id !== selected.id) {
      replace($('workflow'), '<section class="flow empty-flow"><div class="diagram"><h2>执行流程</h2><p>任务详情暂时无法读取，正在自动重试。</p></div></section>');
    }
    if (failure && tab === 'images' && ui.albums === null) replace($('albums'), '<p class="empty">图库暂时无法读取，正在重试。</p>');
    if (failure && tab === 'skills' && ui.skills === null) replace($('library'), '<p class="empty">Skill 暂时无法读取，正在自动重试。</p>');
    if (failure && tab === 'skills' && ui.skillRuns === null) replace($('skill-run-list'), '<p class="empty">出图任务暂时无法读取，正在自动重试。</p>');
  } catch (error) {
    if (version !== ui.version) return;
    if (initial || error.status === 401) disconnect(error.status === 401 ? error.message : '暂时无法连接本机服务，请检查服务后重试。');
    else {
      $('connection').textContent = '连接中断';
      notice('本机服务暂时无法访问，正在自动重试。');
    }
  } finally {
    if (version === ui.version && session === ui.session) ui.timer = setTimeout(refresh, 5000);
  }
}

function navigate(url, {replaceState=false}={}) {
  const idBefore = ui.chosen;
  if (replaceState) history.replaceState(null,'',url);
  else history.pushState(null,'',url);
  if (!ui.session) return;
  if (currentTab() === 'overview' && query().get('run')) {
    ui.chosen = ui.jobs.find(job => job.id === query().get('run'))?.id ?? idBefore;
  }
  renderView();
  if (currentTab()==='skills' && location.hash==='#skill-queue') $('skill-queue').scrollIntoView({block:'start'});
  refresh();
}

function setFilters() {
  const url = new URL(location.href);
  url.searchParams.set('tab','skills');
  for (const [key,value] of [['brand',$('skill-brand').value],['q',$('skill-search').value]]) {
    if (value) url.searchParams.set(key,value);
    else url.searchParams.delete(key);
  }
  history.replaceState(null,'',url);
  renderLibrary();
}

function openDetail(title) {
  $('detail-title').textContent = title;
  replace($('detail-content'), '<p class="empty">正在读取…</p>');
  if (!$('detail-dialog').open) $('detail-dialog').showModal();
}
let dialogVersion = 0;
let generationPreview = '';
let startingGeneration = false;
function skillMarkdown(markdown) {
  const text = markdown.replace(/^---\r?\n[\s\S]*?\r?\n---\r?\n/, '');
  const clean = value => escape(value.replace(/\[([^\]\n]+)\]\([^\n)]+\)/g,'$1'));
  return text.split(/\r?\n/).filter(Boolean).map(line => {
    const heading = line.match(/^(#{1,6})\s+(.+)$/);
    if (heading) {
      const tag = 'h' + Math.min(5,heading[1].length + 2);
      return `<${tag}>${clean(heading[2])}</${tag}>`;
    }
    return `<p>${clean(line)}</p>`;
  }).join('');
}
function openSkillDirectory(title, endpoint, downloadPath, filename) {
  ++dialogVersion;
  openDetail(title);
  replace($('detail-content'), '<div class="dialog-actions">' + downloadButton(downloadPath,filename) + '</div><div data-directory></div>');
  mountSkillDirectory($('detail-content').querySelector('[data-directory]'),
    file => data(endpoint + '?file=' + encodeURIComponent(file)), skillMarkdown);
}
function openSkill(key) {
  const skill = [...(ui.skills ?? []),...(ui.detail?.skills ?? [])].find(item => skillKey(item) === key);
  if (skill) openSkillDirectory(skillTitle(skill), '/v1/workbench/skills/' + encodeURIComponent(skill.source_id)
    + '/' + encodeURIComponent(skill.id), skill.download, skill.filename);
}
async function openSkillGeneration(key) {
  const skill = ui.skills?.find(card => skillKey(card) === key);
  if (skill?.status !== 'approved') return;
  const dialog = $('detail-dialog');
  const content = $('detail-content');
  const close = dialog.querySelector('[data-close]');
  const path = '/v1/workbench/skills/' + encodeURIComponent(skill.source_id) + '/' + encodeURIComponent(skill.id) + '/generation';
  const version = ++dialogVersion;
  openDetail('用此 Skill 生成');
  replace(content, '<p role="status">正在检查此版本的出图条件…</p>');
  try {
    const limits = await (await response(path, ui.session, {showError:true})).json();
    if (version !== dialogVersion || !dialog.open) return;
    const samples = limits.samples || [];
    const albums = limits.albums || [];
    replace(content, `<form id="skill-generation-form" class="skill-generation">
      <p><strong>${escape(skillTitle(skill))}</strong>${skill.version != null ? ' · v' + escape(skill.version) : ''}</p>
      <p>按所选参考相册的主图顺序生成。</p>
      <fieldset>
        ${samples.length ? `<div class="skill-samples" role="group" aria-label="测试样图">
          <h3>选择测试样图</h3>
          ${samples.map(sample => `<button type="button" data-sample="${escape(sample.id)}" aria-pressed="false">
            <img alt="" data-image="${escape(sample.url)}"><span>${escape(sample.title)}</span></button>`).join('')}
        </div>` : ''}
        <div class="skill-generation-image">
          <label>上传商品原图 <input name="image" type="file" accept="image/png,image/jpeg,image/webp" aria-describedby="skill-image-hint" required>
            <small id="skill-image-hint">PNG、JPEG 或 WebP，最多 5 MB</small></label>
          <img alt="所选商品原图预览" hidden>
        </div>
        <div class="effect-fields">
          <label>品类<input name="category" required></label>
          <label>颜色<input name="colors" placeholder="例如 黑色、灰色" required></label>
          <label>尺码（选填）<input name="sizes" placeholder="例如 S、M、L"></label>
        </div>
        ${albums.length ? `<label>参考相册<select name="album"><option value="">按品类与可执行图位选择</option>${albums.map(album =>
          `<option value="${escape(album.id)}">${escape(album.category==='unclassified' ? '参考商品' : album.category)} · ${escape(album.id)} · ${count(album.slots.length)} 个图位</option>`).join('')}</select></label>
          <div data-album-preview></div>
          <label data-partial hidden><input type="checkbox" name="allow_partial"> 先生成可执行图位，保留待补位置</label>` : ''}
        <details><summary>文案与叠加素材</summary>
          <label>卖点，每行一条<textarea name="selling_points" rows="3"></textarea></label>
          <label><input name="use_detected" type="checkbox" checked> 加入从目标商品图识别到的卖点</label>
          <label><input name="review_detected" type="checkbox"> 先逐条核对识别文案再生成</label>
          <label>品牌 Logo <input name="logo" type="file" accept="image/png,image/jpeg,image/webp,image/svg+xml,.svg"></label>
          <label>卖点示意图 <input name="illustration" type="file" accept="image/png,image/jpeg,image/webp"></label>
          <label>色款素材，按颜色栏顺序选择 <input name="swatches" type="file" multiple accept="image/png,image/jpeg,image/webp"></label>
        </details>
      </fieldset>
      <p class="audit-subtle">执行上限 ${count(limits.image_calls)} 次图片调用${limits.amount ? ' · ' + escape(limits.amount) + ' ' + escape(limits.currency) : ''}</p>
      ${limits.blocked_reason ? `<p class="skill-generation-error" role="status">${escape(limits.blocked_reason)}</p>` : ''}
      <p class="skill-generation-error" role="alert" hidden></p>
      <div class="dialog-actions"><button type="submit" class="primary skill-generate" ${limits.blocked_reason ? 'disabled' : ''}>生成主图</button></div>
    </form>`);
    const form = $('skill-generation-form');
    const fileInput = form.elements.image;
    const errorLine = form.querySelector('[role=alert]');
    const preview = form.querySelector('.skill-generation-image img');
    const sampleButtons = [...form.querySelectorAll('button[data-sample]')];
    let selectedSample = null;
    const available=album => album.slots.filter(slot => !slot.blocked_reason).length;
    const chosenAlbum=() => albums.find(album => album.id===form.elements.album?.value) || [...albums].sort((left,right) => {
      const category=form.elements.category.value.trim().toLowerCase();
      return Number(!!available(right))-Number(!!available(left)) ||
        Number(right.category.toLowerCase()===category)-Number(left.category.toLowerCase()===category) || available(right)-available(left);
    })[0];
    const renderAlbum=() => {
      const album=chosenAlbum();
      if (!album) return;
      const partial=form.querySelector('[data-partial]');
      partial.hidden=available(album)===album.slots.length;
      form.elements.allow_partial.checked=false;
      const kindLabel={brand:'品牌标志',selling_point:'卖点卡',annotation:'说明卡',specification:'规格位',swatch:'颜色块',promotion:'活动位',price:'价格位',other:'装饰位'};
      replace(form.querySelector('[data-album-preview]'),`<p>参考商品 ${escape(album.id)} · ${available(album)} / ${album.slots.length} 个图位可执行</p>
        <ol>${album.slots.map(slot => `<li>${escape(slot.title)}${slot.blocked_reason ? ' · '+escape(slot.blocked_reason) : ''}${slot.elements?.length && !slot.blocked_reason ? `<details><summary>${slot.elements.length} 个版式元素</summary>${slot.elements.map((element,index) =>
          `<label><input type="checkbox" data-album-element="${escape(slot.occurrence_id+':'+index)}" checked> ${escape(kindLabel[element.kind] ?? element.kind)}</label>`).join('')}</details>` : ''}</li>`).join('')}</ol>`);
    };
    form.elements.album?.addEventListener('change',renderAlbum);
    form.elements.category.addEventListener('change',renderAlbum);
    renderAlbum();
    const setError = message => {
      errorLine.textContent = message;
      errorLine.hidden = !message;
    };
    const showUpload = file => {
      if (generationPreview) URL.revokeObjectURL(generationPreview);
      const oversize = file?.size > 5_000_000;
      generationPreview = file && !oversize ? URL.createObjectURL(file) : '';
      if (generationPreview) preview.src = generationPreview;
      else preview.removeAttribute('src');
      preview.hidden = !generationPreview;
      setError(oversize ? '商品图不能超过 5 MB。' : '');
    };
    sampleButtons.forEach(button => button.addEventListener('click', () => {
      selectedSample = samples.find(sample => sample.id === button.dataset.sample);
      sampleButtons.forEach(candidate => candidate.setAttribute('aria-pressed', String(candidate === button)));
      fileInput.value = '';
      fileInput.required = false;
      showUpload(null);
      form.elements.category.value = selectedSample.category;
      form.elements.colors.value = selectedSample.colors.join('、');
      form.elements.sizes.value = selectedSample.sizes.join('、');
      renderAlbum();
    }));
    fileInput.addEventListener('change', () => {
      const file = fileInput.files[0];
      if (file) {
        selectedSample = null;
        fileInput.required = true;
        sampleButtons.forEach(button => button.setAttribute('aria-pressed','false'));
      }
      showUpload(file);
    });
    let lastBody, requestKey;
    form.addEventListener('submit', async event => {
      event.preventDefault();
      if (startingGeneration || limits.blocked_reason) return;
      const fields = new FormData(form);
      const file = fileInput.files[0];
      const product = {category:fields.get('category').trim(), colors:splitList(fields.get('colors')), sizes:splitList(fields.get('sizes'))};
      if (!selectedSample && (!file || file.size > 5_000_000)) return setError('请选择测试样图或上传一张不超过 5 MB 的商品原图。');
      if (!product.category || !product.colors.length) return setError('请填写实际品类和颜色。');
      const button = form.querySelector('[type=submit]');
      const inputs = form.querySelector('fieldset');
      startingGeneration = inputs.disabled = button.disabled = close.disabled = true;
      button.textContent = '正在提交…';
      setError('');
      try {
        const album=chosenAlbum();
        if (album && !available(album)) return setError('该相册需要补齐逐图模板。请选择有可执行图位的相册。');
        if (album && available(album)!==album.slots.length && !form.elements.allow_partial.checked) return setError('请先确认按相册顺序生成可执行图位。');
        const target = selectedSample ? {sample_id:selectedSample.id, sample_sha256:selectedSample.sha256} : {data:await readEffectImage(file)};
        const overlays={selling_points:fields.get('selling_points').split(/\r?\n/).map(line => line.trim()).filter(Boolean),use_detected:form.elements.use_detected.checked,
          review_detected:form.elements.review_detected.checked,
          disabled:[...form.querySelectorAll('[data-album-element]:not(:checked)')].map(element => element.dataset.albumElement)};
        for (const kind of ['logo','illustration']) {
          const asset=form.elements[kind].files[0];
          if (asset) overlays[kind]=await (kind==='logo' ? readSkillLogo(asset) : readEffectImage(asset));
        }
        const swatches=[...form.elements.swatches.files];
        if (swatches.length && swatches.length!==product.colors.length) return setError('色款素材须按颜色栏逐一对应。');
        if (swatches.length) overlays.swatches=await Promise.all(swatches.map(async (asset,index) => ({name:product.colors[index],data:await readEffectImage(asset)})));
        const body = JSON.stringify({...target, product_info:product,overlays,...(album ? {album_id:album.id,album_sha256:album.sha256,allow_partial_plan:form.elements.allow_partial.checked} : {})});
        if (lastBody !== body) {
          lastBody = body;
          requestKey = crypto.randomUUID();
        }
        const result = await collectionWrite(path, body, requestKey);
        dialog.close();
        toast('出图任务已排队。');
        navigate(skillRunURL({run:result.run_id,skill:skillKey(skill)}));
      } catch (error) {
        if (error.status === 401) disconnect(error.message);
        else setError(error.message);
      } finally {
        startingGeneration = inputs.disabled = button.disabled = close.disabled = false;
        button.textContent = '生成主图';
      }
    });
  } catch (error) {
    if (version !== dialogVersion || !dialog.open) return;
    if (error.status === 401) disconnect(error.message);
    replace(content, `<p role="alert">${escape(error.message)}</p>`);
  }
}
function showTaskSkills() {
  dialogVersion++;
  openDetail('任务 Skill');
  replace($('detail-content'), `<ul class="dialog-skills">${ui.detail.skills.map(skill =>
    `<li><div class="skill-info"><strong>${escape(skill.name)}</strong> <span class="state ${skillState(skill)}">${escape(labels[skill.status] ?? '已产出')}</span></div>
    ${skillButton(skill)}${downloadButton(skill.download,skill.filename)}</li>`).join('')}</ul>`);
}

function renderMedia(image, caption) {
  return `<div class="media"><button type="button" data-action="image" data-key="${escape(image.url)}" data-caption="${escape(caption)}" aria-label="放大查看${escape(caption)}">
    <img data-image="${escape(image.url)}" alt="${escape(caption)}"></button>
    ${downloadButton(image.url,'visual-style-image','下载图片')}</div>`;
}
async function openGallery(key) {
  const id = ui.chosen;
  const version = ++dialogVersion;
  openDetail(key === 'outputs' ? '商品与生成图' : '采集参考图');
  try {
    const detail = await data(detailURL(id) + '?images=1');
    if (version !== dialogVersion) return;
    const groups = key === 'outputs' ? [{
      title:'商品与生成图', images:detail.images,
      caption:(image,index) => image.kind === 'target' ? '目标商品原图' : '生成图片 ' + (index + 1),
    }] : detail.collection.products.filter(product => !key || product.id === key).map(product => {
      const title = product.title || (product.id === 'seed' ? '种子商品' : product.id);
      const galleryTitle = product.gallery_kind === 'learning' ? title + ' · 已归档的学习参考图' : title;
      return {title:galleryTitle, source_url:product.source_url, images:product.images, caption:(_,imageIndex) => title + ' 参考图 ' + (imageIndex + 1)};
    });
    const sections = groups.filter(group => group.images.length).map(group => `<section class="gallery-group">
      <h3>${escape(group.title)}${sourceLink(group.source_url)}</h3><div class="gallery">${group.images.map((image,index) => renderMedia(image,group.caption(image,index))).join('')}</div></section>`);
    replace($('detail-content'),sections.join('') || '<p class="empty">这个任务还没有可查看的图片。</p>');
  } catch (error) {
    if (version !== dialogVersion) return;
    if (error.status === 401) return disconnect(error.message);
    replace($('detail-content'),'<p class="empty">图片暂时无法读取，关闭后可重新打开。</p>');
  }
}
function showImage(path, caption) {
  $('image-title').textContent = caption || '图片预览';
  replace($('image-content'), `<img class="large" data-image="${escape(path)}" alt="${escape(caption || '任务图片')}">
    <div class="dialog-actions">${downloadButton(path,'visual-style-image','下载图片')}</div>`);
  $('image-dialog').showModal();
}
async function download(button) {
  const session = ui.session;
  button.disabled = true;
  try {
    const blob = await (await response(button.dataset.key,session)).blob();
    if (session !== ui.session) return;
    const file = button.dataset.filename;
    const suffix = blob.type === 'image/jpeg' ? '.jpg' : blob.type === 'image/png' ? '.png' : '';
    const url = URL.createObjectURL(blob);
    const link = document.createElement('a');
    link.href = url;
    link.download = file.endsWith(suffix) ? file : file + suffix;
    link.click();
    setTimeout(() => URL.revokeObjectURL(url),1000);
    toast('下载已开始。');
  } catch (error) {
    if (session === ui.session) {
      if (error.status === 401) disconnect(error.message);
      else toast('文件暂时无法下载，请稍后重试。');
    }
  } finally {
    button.disabled = false;
  }
}

function collectionFeedback(status='', error='') {
  $('collection-status').textContent = status;
  $('collection-error').textContent = error;
  $('collection-error').hidden = !error;
}

async function collectionWrite(path, body, key=crypto.randomUUID(), method='POST') {
  return (await response(path, ui.session, {method, body,
    headers:{'Content-Type':'application/json','Idempotency-Key':key}})).json();
}

function renderCollectionProfiles() {
  let host;
  try { host = new URL($('collection-link').value).hostname; } catch { host = null; }
  const platform = (ui.platforms || []).find(p => p.hosts?.includes(host));
  const accounts = (platform?.accounts || []).filter(a => a.status === 'ready');
  const field = $('collection-profile-field');
  const select = $('collection-profile');
  field.hidden = accounts.length < 2;
  if (field.hidden) { select.replaceChildren(); return; }
  const selected = select.value;
  select.replaceChildren(new Option('请选择账号',''), ...accounts.map(a => new Option(a.label,a.profile_id)));
  select.value = accounts.some(a => a.profile_id===selected) ? selected : '';
}
$('collection-link').addEventListener('input',renderCollectionProfiles);
let collectionSubmission = null;
let collectionFeedbackItem = null;
$('collection-form').addEventListener('submit', async event => {
  event.preventDefault();
  const session = ui.session;
  const fields = $('collection-fields');
  if (!session || fields.disabled) return;
  const input = $('collection-link');
  const supplements = $('supplement-links').value.split(/\r?\n/).map(v=>v.trim()).filter(Boolean);
  const profile = $('collection-profile');
  const manual=event.submitter?.id==='upload-pages-new' || !input.value.trim();
  if (!manual && !$('collection-profile-field').hidden && !profile.value) { collectionFeedback('请选择采集账号。'); return; }
  const body = JSON.stringify({url:input.value.trim(),...(manual?{manual:true}:{}),...(profile.value ? {profile_id:profile.value} : {}),...(supplements.length ? {supplements} : {}),pipeline_version:4});
  if (collectionSubmission?.body !== body) collectionSubmission = {body, key:crypto.randomUUID()};
  fields.disabled = true;
  collectionFeedbackItem = null;
  collectionFeedback('正在加入队列…');
  try {
    const result = await collectionWrite('/v1/workbench/collections', body, collectionSubmission.key);
    if (session !== ui.session) return;
    collectionSubmission = null;
    input.value = '';
    renderCollectionProfiles();
    $('supplement-links').value='';
    collectionFeedbackItem = result.duplicate ? null : result.items[0].id;
    collectionFeedback(result.platform==='manual-page' ? '上传 5 个同店商品页即可继续。' : result.duplicate ? '该商品已有采集任务。' : result.queue_position ? `已加入队列，前面还有 ${result.queue_position} 个任务。` : '正在打开商品页面检测登录状态…');
    refresh();
  } catch (error) {
    if (session !== ui.session) return;
    if (error.status === 401) disconnect(error.message);
    collectionFeedback('', error instanceof TypeError ? '连接中断，请重试提交。' : error.message);
  } finally {
    fields.disabled = false;
  }
});

async function collectionAction(button, action, key) {
  if (collectionActions.has(key)) return;
  if (action==='delete' && !window.confirm(button.dataset.running==='true' ?
    '该任务正在执行，将先停止再删除，已采集的素材会保留。确定吗？' : '确定删除该任务吗？已采集的素材会保留。')) return;
  collectionActions.add(key);
  button.disabled = true;
  try {
    const url = '/v1/workbench/items/' + encodeURIComponent(key);
    const result = action==='delete' ? await collectionWrite(url,'{}',undefined,'DELETE') : await collectionWrite(url+'/'+action,'{}');
    toast(action==='delete' ? (result.status==='removed' ? '采集任务已删除。' : '正在停止采集任务…') :
      result.status==='running' ? '请在专用浏览器完成验证。' : '已加入采集队列。');
    await refresh();
  } catch (error) {
    if (error.status === 401) disconnect(error.message);
    else toast(error.message);
  } finally {
    collectionActions.delete(key);
    for (const control of document.querySelectorAll('button[data-action="collection-verify"]')) {
      if (control.dataset.key===key) control.disabled=false;
    }
    button.disabled=false;
  }
}

$('skill-search').addEventListener('input',setFilters);
$('skill-brand').addEventListener('change',setFilters);
$('skill-run-filter').addEventListener('change',renderSkillWorkspace);
for (const id of ['detail','image']) {
  const dialog = $(id + '-dialog');
  dialog.querySelector('[data-close]').addEventListener('click', () => dialog.close());
  dialog.addEventListener('close', () => {
    if (dialog.open) return;
    if (id === 'detail') {
      dialogVersion++;
      if (generationPreview) URL.revokeObjectURL(generationPreview);
      generationPreview = '';
    }
    replace($(id + '-content'),'');
  });
}
$('detail-dialog').addEventListener('cancel', event => {
  if (startingGeneration) event.preventDefault();
});
document.addEventListener('click',event => {
  const link = event.target.closest('a[data-route]');
  if (link && !event.metaKey && !event.ctrlKey && !event.shiftKey && !event.altKey && event.button === 0) {
    event.preventDefault();
    if (location.href !== link.href) navigate(link.href);
    if (link.closest('dialog')) link.closest('dialog').close();
    if (currentTab() === 'overview' && link.closest('#queue')) $('workflow').scrollIntoView({block:'start'});
    return;
  }
  const button = event.target.closest('button[data-action]');
  if (!button || !ui.session) return;
  const {action,key,caption} = button.dataset;
  if (action === 'download') download(button);
  else if (action === 'skill') openSkill(key);
  else if (action === 'review-directory') openSkillDirectory('Skill 目录',key,key+'?layout=directory','skill.zip');
  else if (action === 'pipeline-skill') {
    const endpoint = '/v1/workbench/pipeline/' + encodeURIComponent(key) + '/download';
    openSkillDirectory(caption + ' Skill',endpoint,endpoint,caption + '.zip');
  }
  else if (action === 'skill-generate') openSkillGeneration(key);
  else if (action === 'task-skills') showTaskSkills();
  else if (action === 'gallery') openGallery(key);
  else if (action === 'image') showImage(key,caption);
  else if (action==='audit-toggle') {
    chainDrafts.set('show_skill',!chainDrafts.get('show_skill'));
    renderWorkflow();
    if (chainDrafts.get('show_skill') && !ui.detail.reviewedSkill)refresh();
  } else if (action==='audit-copy') {
    navigator.clipboard.writeText(key).then(() => toast('已复制完整 SHA-256。')).catch(() => toast('暂时无法访问剪贴板。'));
  } else if (action==='audit-dimension') {
    chainDrafts.set('skill_dimension',key);
    renderWorkflow();
    $('audit-dimension')?.scrollIntoView({block:'nearest'});
  } else if (action==='audit-edit') {
    chainDrafts.set('skill_changes',true);
    renderWorkflow();
    $('chain-skill-feedback')?.focus();
  } else if (action==='audit-template') {
    const template=ui.detail.reviewedSkill?.templates.find(row => row.id===key);
    if (template) {
      openDetail(templateName(template));
      replace($('detail-content'),`<div class="template-large">${templateLegend()}${templateVisual(template,true)}</div>`);
    }
  }
  else if (action === 'album') openAlbum(key);
  else if (['collection-verify','collection-retry','collection-recheck','collection-delete'].includes(action)) collectionAction(button,action.slice(11),key);
  else if (['chain-tokens','chain-effect-cancel','chain-review','chain-start-distill','chain-redistill','chain-skill-review','chain-model-switch'].includes(action)) chainAction(button,action.slice(6),key);
});
window.addEventListener('popstate', () => {
  if (ui.session) {
    renderView();
    refresh();
  }
});

connect();

function renderPipeline(rows,visible=rows) {
  const owners = {collection:'采集',distill:'蒸馏',acceptance:'验收',generation:'出图'};
  const states = {queued:'已排队',running:'执行中',collected:'采集完整',distilled:'已蒸馏',collection_incomplete:'采集不完整',distill_failed:'蒸馏失败',
    plan_unresolved:'请补充蒸馏意见',awaiting_review:'等待人工审核',discarded:'已作废',skill_accepted:'Skill 可用',skill_rejected:'已退回蒸馏',skill_blocked:'验收未通过',batch_ready:'本批已就绪',waiting_input:'待处理'};
  replace($('pipeline-stages'),rows.length ? '<section class="section"><h2>流水线进度</h2><ul>'+rows.map(row=>
    '<li>'+escape(row.brand)+' · '+owners[row.stage_owner]+' · '+escape(states[row.state]||row.state)+' · '+count(row.tokens)+' tokens '+
    escape((row.failed_checks||[]).map(check=>check.name+' · '+check.reason).join('，')||row.reason||'')+(row.review_url?' · <a href="'+escape(row.review_url)+'">打开审核页</a>':'')+'</li>').join('')+'</ul></section>' : '');
  const html = visible.map(row=>{
    const id=escape(row.id);
    if(row.fidelity) {
      const options=Array.from({length:row.main_count},(_,i)=>'<label><input type="checkbox" data-position="'+(i+1)+'" '+(row.switches[i+1]?'checked':'')+
        (row.offline?' disabled':'')+'>第 '+(i+1)+' 位纯规则</label>').join(' ');
      return '<section class="section" data-pipeline="'+id+'" data-version="'+escape(row.version)+'"><h2>'+escape(row.brand)+' · '+(row.offline?'已下线':'标准 Skill')+'</h2>'+
        '<details><summary>FIDELITY.md 验收报告</summary><pre class="pipeline-report">'+escape(row.fidelity)+'</pre></details>'+
        '<button type="button" data-action="pipeline-skill" data-key="'+id+'" data-caption="'+escape(row.brand)+'">查看 Skill 目录</button>'+
        downloadButton('/v1/workbench/pipeline/'+id+'/download',row.brand+'.zip')+(!row.offline?'<details><summary>生成主图</summary><form class="pipeline-generate">'+
        options+'<p><label>目标商品原图 <input name="target" type="file" required accept="image/*"></label> <label>品类 <input name="category" required></label></p>'+
        '<label>卖点（每行一条）<textarea name="points"></textarea></label><label>商品 Logo <input type="file" name="logo" accept="image/*"></label>'+
        '<button class="primary">生成主图</button></form></details><button data-pipeline-action="offline">下线版本</button>':'')+'</section>';
    }
    if(row.review_url)return '<section class="section"><h2>'+escape(row.brand)+' · '+escape(states[row.state]||row.state)+'</h2><a href="'+escape(row.review_url)+'">打开 Skill 审核页</a></section>';
    if(row.batch) return '<section class="section" data-pipeline="'+id+'" data-hash="'+escape(row.batch.hash)+'"><h2>'+escape(row.brand)+' · 已处理 '+row.batch.end+'/'+row.batch.total+' 位</h2><ol>'+
      row.batch.slots.map(slot=>'<li>第 '+slot.position+' 位 '+(slot.image?'<button data-action="image" data-key="'+escape(slot.image)+'" data-caption="第 '+slot.position+' 位">查看生成图</button>':escape(slot.state==='pending_distill'?'待补蒸馏':'生成失败')+' '+escape(slot.reason||''))+'</li>').join('')+'</ol>'+
      (row.batch.end<row.batch.total?'<button data-pipeline-action="continue">继续</button>':'')+
      (row.can_redo?'<button data-pipeline-action="redo">补做</button>':'')+'</section>';
    return '';
  }).join('');
  const container=$('pipeline-skills');
  if(container.dataset.content!==html) {
    replace(container,html);
    container.dataset.content=html;
  }
}

async function pipelineWrite(section, action, body) {
  await collectionWrite('/v1/workbench/pipeline/'+encodeURIComponent(section.dataset.pipeline)+'/'+action,
    JSON.stringify({...body,version:section.dataset.version,hash:section.dataset.hash}));
  await refresh();
}
$('pipeline-skills').addEventListener('submit', async event=>{
  const form=event.target;
  event.preventDefault();
  const button=form.querySelector('button');
  button.disabled=true;
  try {
    const points=form.elements.points.value.split(/\n/).map(p=>p.trim()).filter(Boolean);
    const overlays={selling_points:points};
    if(form.elements.logo.files[0])overlays.logo=await readSkillLogo(form.elements.logo.files[0]);
    await pipelineWrite(form.closest('section'),'generate',{data:await readEffectImage(form.elements.target.files[0]),
      category:form.elements.category.value,overlays});
    notice('主图批次已加入队列。');
  } catch(error){notice(error.message);} finally {button.disabled=false;}
});
$('pipeline-skills').addEventListener('click',async event=>{
  const action=event.target.dataset.pipelineAction;
  if(!action)return;
  if(action==='offline' && !confirm('下线这个 Skill 版本？'))return;
  try {await pipelineWrite(event.target.closest('section'),action,{});} catch(error){notice(error.message);}
});
$('pipeline-skills').addEventListener('change',async event=>{
  const input=event.target;
  if(!input.dataset.position)return;
  try {await pipelineWrite(input.closest('section'),'reference',{position:Number(input.dataset.position),pure_rules:input.checked});}
  catch(error){input.checked=!input.checked;notice(error.message);}
});

function renderAccounts(platforms) {
  const select = $('account-platform');
  const selected = select.value;
  replace(select, platforms.filter(p => !p.legacy).map(p =>
    `<option value="${escape(p.id)}">${escape(p.name)}</option>`).join(''));
  if (selected) select.value = selected;
  const showAccountHint = () => {
    $('account-family-hint').hidden = platforms.find(p => p.id === select.value)?.account_family !== 'alibaba';
  };
  select.onchange = showAccountHint;
  showAccountHint();
  const states = {ready:'就绪',needs_login:'待登录',needs_verification:'待核验',paused:'已暂停'};
  replace($('platform-accounts'),platforms.map(p => `<section class="section">
    <h2>${escape(p.name)} <small>v${escape(p.version)}</small></h2>
    <p>${p.legacy ? '沿用现有专用浏览器，在采集任务中登录和复查。' : p.missing.length ?
      '采集未开放，待完成'+escape(p.missing.join('、'))+'。' : '已通过接入验收。'}</p>
    ${p.accounts.map(a => `<div class="account-row"><strong>${escape(a.label)}</strong>
      <span>${escape(a.reason || states[a.status] || a.status)}${a.shared_with_tmall ? ' · 已与天猫共用' : ''}</span>
      <button type="button" data-account-action="${a.login_open ? 'confirm' : 'login'}"
        data-platform="${escape(p.id)}" data-profile="${escape(a.profile_id)}">${a.login_open ? '已登录，核对身份' : '登录'}</button></div>`).join('')}
    </section>`).join(''));
}
async function accountAction(action, body) {
  try {
    await collectionWrite('/v1/workbench/platform-accounts/'+action,JSON.stringify(body));
    $('account-feedback').textContent = {add:'专用账号已添加。',login:'请在专用 Chrome 窗口登录，然后在此核对身份。',confirm:'正在核对账号身份。'}[action];
    await refresh();
  } catch (error) { $('account-feedback').textContent = error.message; }
}
$('account-form').addEventListener('submit', async event => {
  event.preventDefault();
  await accountAction('add',{platform:$('account-platform').value,label:$('account-label').value});
});
$('platform-accounts').addEventListener('click', event => {
  const button=event.target.closest('[data-account-action]');
  if (button) accountAction(button.dataset.accountAction,{platform:button.dataset.platform,profile_id:button.dataset.profile});
});

function renderRepairs(issues) {
  replace($('platform-repairs'), issues.map(r => `<section class="section">
    <h2>${escape(r.platform)} 平台包修复</h2><p>${escape(r.reason)}</p>
    ${r.explanation ? `<p>${escape(r.explanation)}</p><details><summary>版本差异与夹具</summary><pre>${escape(r.diff)}</pre></details>` : ''}
    <p>${escape(({open:'待提交修复',review:'回放通过，待审核',published:'版本已发布',rejected:'修复已退回'})[r.status])}</p>
    ${(r.status==='review' ? [['approve','批准发布'],['reject','退回修复']] : r.status==='published' ? [['recollect','用新版本重新采集']] : []).map(([action,label]) =>
      `<button data-repair-action="${action}" data-ticket="${escape(r.id)}" data-sha="${escape(r.candidate_sha256)}">${label}</button>`).join('')}</section>`).join(''));
}
$('platform-repairs').addEventListener('click', async event => {
  const button=event.target.closest('[data-repair-action]');
  if (!button) return;
  button.disabled=true;
  try {
    await collectionWrite('/v1/workbench/platform-repairs/'+button.dataset.ticket+'/'+button.dataset.repairAction,JSON.stringify({sha256:button.dataset.sha}));
    await refresh();
  } catch (error) { $('account-feedback').textContent=error.message; }
  finally {button.disabled=false;}
});
