'use strict';

const $ = id => document.getElementById(id);
const collectionActions = new Set();
const escape = value => String(value ?? '').replace(/[&<>"']/g, char => ({'&':'&amp;', '<':'&lt;', '>':'&gt;', '"':'&quot;', "'":'&#39;'}[char]));
const labels = {
  validate:'任务准备', capture:'素材采集', learn:'风格学习', skill:'Skill 产出与审核', generate:'图片制作', review:'图片质检',
  running:'执行中', queued:'排队中', waiting_input:'待处理', waiting_confirmation:'待审核',
  completed:'已完成', failed:'失败', cancelled:'已取消', cancelling:'取消中', created:'已创建',
  validating:'校验中', received:'已接收', needs_identity:'待确认商品身份', invalid:'校验失败',
  pending:'待审核', approved:'已审核', rejected:'已拒绝', changes_requested:'待返修', generated:'已产出', reused:'沿用已有 Skill',
  succeeded:'已完成', retrying:'重试中', partial:'已部分采集', skipped:'已跳过',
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
  stage_retry_rate:'阶段重试率触发暂停',
  provider_disabled:'当前图片服务未启用', image_auth:'图片服务授权异常', image_failed:'图片服务返回失败',
  image_timeout:'等待核对超时的出图任务', uncertain_external:'外部结果待核对', page_not_found:'商品页未找到',
  product_unavailable:'商品页不可用', link_invalid:'商品链接无法使用', unsupported_platform:'未配置该平台的采集器',
  page_unviewable:'无法读取商品详情',
};
const verificationMessages = {
  platform_verification_evidence:'商品页证据不足。请确认商品详情、参数和图片可见后再试。',
  platform_restricted:'天猫暂时限制了商品访问，采集已暂停。',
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
const ui = {session:null, jobs:[], pending:[], skills:null, skillCursor:null, albums:null, detail:null, chosen:null, version:0, timer:null, toast:null, phase:null};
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
const nameOf = job => [job.brand, job.category].filter(Boolean).map(part => ({footwear:'鞋履', apparel:'服饰', unspecified:''}[part] ?? part)).filter(Boolean).join(' ') || job.id;
const runURL = id => '/?run=' + encodeURIComponent(id);
const detailURL = id => '/v1/workbench/runs/' + encodeURIComponent(id);
const sourceLink = url => /^https?:\/\//.test(url || '') ?
  `<a class="source-link" href="${escape(url)}" target="_blank" rel="noopener noreferrer" title="${escape(url)}">商品原链接</a>` : '';
const skillKey = skill => skill.source_id + '/' + skill.id;
const query = () => new URLSearchParams(location.search);
const currentTab = () => ['skills','images'].includes(query().get('tab')) ? query().get('tab') : 'overview';

async function response(path, session=ui.session, options={}) {
  if (!session || !path.startsWith('/v1/') || new URL(path, location.origin).origin !== location.origin) {
    throw new Error('本机工作台连接中断。');
  }
  const result = await fetch(path, {...options, mode:'same-origin', signal:session.controller.signal});
  if (!result.ok) {
    let message = result.status === 401 ? '本机工作台正在重新连接。' : '读取失败，请稍后重试。';
    if (options.method === 'POST' && result.status !== 401) {
      const detail = await result.json().catch(() => null);
      message = detail?.error || '提交失败，请稍后重试。';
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
  element.innerHTML = html;
  element.rendered = html;
  for (const img of element.querySelectorAll('[data-image]')) {
    if (img.classList.contains('large')) loadImage(img);
    else observer.observe(img);
  }
  if (restoreFocus) {
    const target = [...element.querySelectorAll(restoreFocus[0])].find(item =>
      item.getAttribute('href') === restoreFocus[1] && item.getAttribute('data-action') === restoreFocus[2] && item.dataset.key === restoreFocus[3]);
    target?.focus({preventScroll:true});
  }
}

function queueState(job) {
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
  return {
    queued:item.queue_position ? `排队中（第 ${item.queue_position} 位）` : '等待检测',
    checking:'正在检测登录状态和访问权限',
    awaiting_login:`请在弹出的${platform}窗口中${item.challenge ? '完成验证' : '登录'}（剩余 ${clock}）`,
    rechecking:'检测到风控，正在复查',
    collecting:'正在采集',
    restricted:'该采集任务已被风控',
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
  if (item.can_recheck) controls.push(['recheck','重新检测']);
  if (item.can_delete || item.stop_timeout) controls.push(['delete',item.stop_timeout ? '重试停止' : '删除']);
  if (!controls.length) return '';
  const disabled = collectionActions.has(item.item_id) ? 'disabled' : '';
  return `<div class="collection-controls">${controls.map(([action,label]) =>
    `<button type="button" data-action="collection-${action}" data-key="${escape(item.item_id)}"
      data-running="${['checking','awaiting_login','rechecking','collecting','stopping'].includes(item.stage)}" ${disabled}>${escape(label)}</button>`).join('')}</div>`;
}

function collectionNote(item) {
  return [item.stage==='restricted' && item.account_display ? '账号 '+item.account_display : '',
    restrictionMessage(item.restricted_until), shortfallReason(item.shortfall)].filter(Boolean).join('，');
}

function renderQueue() {
  const submissions = ui.pending.filter(item => item.collection_only);
  const otherPending = ui.pending.filter(item => !item.collection_only);
  const submitted = collectionFeedbackItem && [...submissions,...ui.jobs].find(item => item.item_id===collectionFeedbackItem);
  if (submitted && !['queued','checking'].includes(submitted.stage)) {
    collectionFeedbackItem = null;
    collectionFeedback();
  }
  $('queue-count').textContent = count(ui.jobs.length + submissions.length) + ' 条';
  const groups = [
    ['执行中', job => job.status === 'running' && job.reason !== 'image_pending'],
    ['排队中', job => job.status === 'queued' && queueState(job)[0] === 'queued'],
    ['等待出图', job => queueState(job)[0] === 'external'],
    ['待处理', job => ['review','failed'].includes(queueState(job)[0])],
    ['已完成', job => job.status === 'completed'],
  ];
  replace($('queue-summary'), groups.map(([label,test]) => `<span>${label}<b>${count(ui.jobs.filter(test).length + (label === '待处理' ? submissions.length : 0))}</b></span>`).join(''));
  if (!ui.jobs.length) {
    replace($('queue'), submissions.length ? '' : '<p class="empty">当前还没有采集任务。</p>');
  } else {
    const rows = ui.jobs.map(job => {
      const [state, label] = queueState(job);
      const selected = job.id === ui.chosen;
      const status = collectionStage(job) ?? reasons[job.reason] ?? (job.active_phase ? labels[job.active_phase] : '—');
      return `<tr class="${selected ? 'current' : ''}"><th scope="row">
        <a href="${runURL(job.id)}" data-route ${selected ? 'aria-current="true"' : ''}>${escape(nameOf(job))}</a>
        ${selected ? '<span class="selected-task">正在查看</span>' : ''}</th>
        <td><span class="state ${state}">${escape(label)}</span></td><td class="queue-brief">${escape(status)}${collectionNote(job) ? `<p class="verification-note">${escape(collectionNote(job))}</p>` : ''}</td><td>${time(job.updated_at)}${collectionControls(job)}</td></tr>`;
    });
    replace($('queue'), `<table class="queue"><colgroup><col><col><col><col></colgroup>
      <thead><tr><th scope="col">任务</th><th scope="col">运行状态</th><th scope="col">当前进展</th><th scope="col">更新</th></tr></thead>
      <tbody>${rows.join('')}</tbody></table>`);
  }
  const pendingRow = item => {
    if (item.stage) {
      const title = collectionStage(item) ?? reasons[item.reason] ?? '采集失败';
      const summary = item.product_id ? `${item.platform_label}商品 ${item.product_id}` : item.platform_label;
      const note = collectionNote(item);
      return `<li><div><strong class="${item.stage==='restricted' ? 'collection-restricted' : ''}">${escape(title)}</strong>
        <span>${escape(summary)}</span>${note ? `<p class="verification-note">${escape(note)}</p>` : ''}</div>
        ${collectionControls(item)}</li>`;
    }
    const verifying = item.verification?.status === 'running';
    const verify = item.manual_verification && !verifying;
    const key = escape(item.item_id);
    const label = item.kind === 'notification' ? '通知待处理' : labels[item.status] ?? '待处理';
    const status = verifying ? '人工验证进行中' : item.checking ? '正在检查登录态和访问权限' :
      item.collection_only && ['login','captcha'].includes(item.reason) && !verify ? '等待同账号恢复' :
      reasons[item.reason] ?? (item.collection_only && item.status==='validating' ? '等待后台检查' : label);
    const summary = item.product_id ? '天猫商品 ' + item.product_id : item.item_id ?? item.run_id ?? '';
    const explanation = verifying ? '请在专用浏览器完成本次操作，原任务会自动继续。' : verify ?
      verificationMessage(item.verification) || '请在专用浏览器完成一次操作，恢复后原任务会自动继续。' :
      restrictionMessage(item.restricted_until);
    return `<li><div><strong>${escape(status)}</strong><span>${escape(summary)}</span>
      ${explanation ? `<p class="verification-note">${escape(explanation)}</p>` : ''}</div>
      ${verify ? `<button type="button" data-action="collection-verify" data-key="${key}" ${collectionActions.has(item.item_id) ? 'disabled' : ''}>打开天猫验证</button>` : ''}</li>`;
  };
  $('pending-section').hidden = !otherPending.length;
  $('collection-pending').hidden = !submissions.length;
  replace($('collection-pending'), submissions.map(pendingRow).join(''));
  replace($('pending'), otherPending.map(pendingRow).join(''));
}

function currentStep(detail) {
  if (detail.active_phase) return detail.active_phase;
  if (!['waiting_input','waiting_confirmation','failed','queued'].includes(detail.status)) return null;
  const blocked = Object.entries(detail.phases).filter(([,phase]) => ['failed','waiting_input','waiting_confirmation'].includes(phase.state));
  const exact = detail.reason && blocked.find(([,phase]) => phase.reason === detail.reason);
  return (exact || blocked.sort((a,b) => (b[1].started_at ?? 0) - (a[1].started_at ?? 0))[0])?.[0] ?? null;
}
function taskRoute(detail, current) {
  const keys = detail.collection_only ? ['validate','capture'] : ['validate','capture','learn','skill',...(detail.learning_only ? [] : ['generate','review'])];
  return keys.map((key, index) => {
    const phase = detail.phases[key] ?? {};
    const state = phase.state ?? (detail.reused && ['capture','learn'].includes(key) ? 'skipped' : 'pending');
    const isAwaiting = state === 'waiting_input' || state === 'waiting_confirmation';
    const isActive = key === current;
    const css = (state === 'succeeded' ? 'done' : state === 'failed' ? 'error' : isActive ? 'active' : 'future') + (isAwaiting ? ' waiting' : '');
    const stateLabel = state === 'pending'
      ? (['completed','failed','cancelled'].includes(detail.status) ? '无节点记录' : '未开始')
      : labels[state] ?? '无节点记录';
    const symbol = state === 'succeeded' ? '✓' : String(index + 1).padStart(2,'0');
    return `<li class="${css}" data-phase="${key}" ${isActive ? 'aria-current="step"' : ''}><span class="route-symbol" aria-hidden="true">${symbol}</span><strong>${labels[key]}</strong><small>${stateLabel}</small></li>`;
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
    const visual = product.cover
      ? `<img data-image="${escape(product.cover)}" alt="${escape(title)}">`
      : '<span class="product-blank">暂无主图</span>';
    const figure = `<figure>${visual}<figcaption><strong title="${escape(title)}">${escape(title)}</strong>
      <span>${product.image_count == null ? (product.cover ? '有参考图' : '图片未登记') : count(product.image_count) + ' 张'}</span></figcaption></figure>`;
    return `<li class="product-cell"><button type="button" data-action="gallery" data-key="${escape(product.id)}" aria-label="查看${escape(title)}采集图">${figure}</button>${sourceLink(product.source_url)}</li>`;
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
  const explanation = reasons[detail.reason] || reasons[detail.phases[currentPhase]?.reason] || phaseNames[detail.phases[currentPhase]?.name];
  const recovery = detail.collection_recovery;
  const recoveryButton = recovery && (!detail.stage || detail.stage==='failed') ? `<div class="capture-actions">${recovery.verification?.status === 'running' ?
    '<span class="flow-reason">人工验证进行中，通过后将继续采集。</span>' : recovery.manual_verification ?
    `<button type="button" data-action="collection-verify" data-key="${escape(recovery.item)}" ${collectionActions.has(recovery.item) ? 'disabled' : ''}>打开天猫验证</button>` :
    recovery.actions.includes('inspect_platform_restriction') ? '<span class="flow-reason">账号已暂停，等待平台访问恢复。</span>' :
    `<button type="button" data-action="collection-retry" data-key="${escape(recovery.item)}">${recovery.actions.includes('restart_collection') ? '从头采集' : '继续采集'}</button>`}
    ${[verificationMessage(recovery.verification),restrictionMessage(recovery.restricted_until)].filter(Boolean)
      .map(message => `<p class="flow-reason">${escape(message)}</p>`).join('')}</div>` : '';
  const imageCount = detail.images.length;
  const hasReferences = detail.collection.products.some(product => product.cover);
  const flow = `<section class="flow" aria-labelledby="run-title"><div class="diagram">
    <header class="diagram-head"><div><div class="diagram-context"><p>执行流程</p><span class="flow-status ${statusClass}"><span class="dot" aria-hidden="true"></span>${escape(status)}</span></div>
    <h2 id="run-title">${escape(nameOf(detail))}</h2></div>
    <div class="diagram-time">${detail.updated_at ? `<time>${time(detail.updated_at)} 更新</time>` : ''}${detail.is_mock ? '<span class="mock-label">MOCK 演示</span>' : ''}</div></header>
    <ol class="route ${detail.collection_only ? 'collection-route' : detail.learning_only ? 'learning-route' : ''}" aria-label="执行阶段">${taskRoute(detail,currentPhase)}</ol>
    ${explanation ? `<p class="flow-reason">${escape(collectionStage(detail) || explanation)}</p>` : ''}
    ${detail.stage && detail.stage!=='failed' ? collectionControls(detail) : ''}${recoveryButton}
    ${capturePanel(detail)}</div>
    ${detail.collection_only ? '' : `<div class="task-outputs" aria-label="当前任务产物"><h3>任务产物</h3>
      <div class="output-unit"><strong>参考图</strong>
        ${hasReferences ? `<button type="button" data-action="gallery" data-key="">查看图片</button>` : '<span>暂无</span>'}</div>
      <div class="output-unit"><strong>Skill</strong>
        ${detail.skills.length ? `<button type="button" data-action="task-skills" data-key="">查看 ${detail.skills.length} 个</button>` : '<span>暂无产物</span>'}</div>
      <div class="output-unit"><strong>商品与生成图</strong>
        ${imageCount ? `<button type="button" data-action="gallery" data-key="outputs">查看 ${imageCount} 张</button>` : '<span>暂无产物</span>'}
        ${detail.delivery ? downloadButton(detail.delivery.url,'套图交付.zip','下载交付包') : ''}</div>
    </div>`}</section>`;
  const before = view.rendered;
  replace(view,flow);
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

function renderLibrary() {
  if (ui.skills === null) {
    replace($('library'), '<p class="empty">正在读取 Skill…</p>');
    return;
  }
  const params = query();
  const brands = [...new Set(ui.skills.map(skill => skill.brand).filter(Boolean))].sort((a,b) => a.localeCompare(b,'zh-CN'));
  replace($('skill-brand'), '<option value="">全部品牌</option>' + brands.map(brand => `<option value="${escape(brand)}">${escape(brand)}</option>`).join(''));
  $('skill-brand').value = brands.includes(params.get('brand')) ? params.get('brand') : '';
  const search = params.get('q') ?? '';
  if ($('skill-search').value !== search) $('skill-search').value = search;
  const needle = search.trim().toLocaleLowerCase();
  const brand = $('skill-brand').value;
  const filtered = ui.skills.filter(skill => (!brand || brand === skill.brand) &&
    [skillTitle(skill), skill.name, skill.source_id, skill.brand, skill.category].some(field => String(field ?? '').toLocaleLowerCase().includes(needle)));
  $('library-count').textContent = count(filtered.length) + ' 个';
  if (!filtered.length) {
    const message = ui.skills.length ? '没有符合条件的 Skill。可以清除搜索或切换品牌。' : '当前数据目录还没有已生成的 Skill。';
    replace($('library'), `<div class="section"><p class="empty">${message}</p></div>`);
    return;
  }
  replace($('library'),`<ul class="cover-grid" aria-label="已生成的 Skill">${filtered.map(skill => {
    const caption = skill.brand || '来源品牌未记录';
    const cover = skill.cover ? `<img data-image="${escape(skill.cover)}" alt="${escape(caption)}采集封面">` : '<span class="cover-empty">暂无品牌采集图</span>';
    return `<li class="cover-card"><figure>${cover}</figure><div class="cover-copy">
      <div class="cover-meta"><span class="brand-name">${escape(caption)}</span><span class="state ${skillState(skill)}">${escape(labels[skill.status] ?? '已产出')}</span></div>
      <h2>${escape(skillTitle(skill))}</h2><p>${escape(skill.filename)}${skill.is_mock ? ' · MOCK 演示' : ''}</p>
      <div class="cover-meta cover-source"><span>来源任务 ${skill.archived ? escape(skill.source_id) : `<a href="${runURL(skill.source_id)}" data-route>${escape(skill.source_id)}</a>`}</span>
        <span class="file-spec">${skill.version != null ? 'v' + escape(skill.version) : '版本未记录'}</span></div>
      </div><div class="cover-actions">${skillButton(skill)}${downloadButton(skill.download,skill.filename)}</div></li>`;
  }).join('')}</ul>`);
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
  for (const item of ['overview','skills','images']) {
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
  } else if (tab === 'images') {
    renderAlbums();
  } else {
    renderLibrary();
  }
}

async function refresh(initial=false) {
  const session = ui.session;
  const version = ++ui.version;
  clearTimeout(ui.timer);
  try {
    const overview = await data('/v1/workbench',session);
    if (version !== ui.version) return;
    ui.jobs = overview.jobs.sort((a,b) => taskSort(a) - taskSort(b));
    ui.pending = overview.pending;
    const requested = query().get('run');
    const selected = ui.jobs.find(job => job.id === requested) ?? ui.jobs[0];
    ui.chosen = selected?.id ?? null;
    if (!selected) ui.detail = null;
    const tab = currentTab();
    if (initial) {
      $('nav').hidden = false;
      $('local').hidden = false;
    }
    const outcomes = await Promise.allSettled([
      tab === 'overview' && selected ? data(detailURL(selected.id),session) : null,
      ui.skillCursor !== overview.cursor || ui.skills === null ? data('/v1/workbench/skills',session) : null,
      tab === 'images' ? data('/v1/workbench/images',session) : null,
    ]);
    if (version !== ui.version) return;
    const failure = outcomes.find(result => result.status === 'rejected');
    if (outcomes[0].value) ui.detail = outcomes[0].value;
    if (outcomes[1].value) {
      ui.skills = outcomes[1].value.skills;
      ui.skillCursor = overview.cursor;
    }
    if (outcomes[2].value) ui.albums = outcomes[2].value.albums;
    if (failure?.reason.status === 401) throw failure.reason;
    $('connection').textContent = failure ? '数据读取异常' : '本机服务在线';
    notice(failure ? '部分数据暂时无法读取，页面会自动重试。' : '');
    renderView();
    if (failure && tab === 'overview' && selected && ui.detail?.id !== selected.id) {
      replace($('workflow'), '<section class="flow empty-flow"><div class="diagram"><h2>执行流程</h2><p>任务详情暂时无法读取，正在自动重试。</p></div></section>');
    }
    if (failure && tab === 'images' && ui.albums === null) replace($('albums'), '<p class="empty">图库暂时无法读取，正在重试。</p>');
    if (failure && tab === 'skills' && ui.skills === null) replace($('library'), '<p class="empty">Skill 暂时无法读取，正在自动重试。</p>');
  } catch (error) {
    if (version !== ui.version) return;
    if (initial || error.status === 401) disconnect(error.status === 401 ? error.message : '暂时无法连接本机服务，请检查服务后重试。');
    else {
      $('connection').textContent = '连接中断';
      notice('本机服务暂时无法访问，正在自动重试。');
    }
  } finally {
    if (version === ui.version && session === ui.session) ui.timer = setTimeout(refresh, 4000);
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
async function openSkill(key) {
  const skill = [...(ui.skills ?? []),...(ui.detail?.skills ?? [])].find(item => skillKey(item) === key);
  if (!skill) return;
  const version = ++dialogVersion;
  openDetail(skillTitle(skill));
  const action = `<div class="dialog-actions">${downloadButton(skill.download,skill.filename)}</div>`;
  try {
    const result = await data('/v1/workbench/skills/' + encodeURIComponent(skill.source_id) + '/' + encodeURIComponent(skill.id));
    if (version !== dialogVersion) return;
    replace($('detail-content'), action + `<div class="skill-text">${skillMarkdown(result.markdown)}</div>`);
  } catch (error) {
    if (version !== dialogVersion) return;
    if (error.status === 401) return disconnect(error.message);
    replace($('detail-content'), '<p>Skill 正文暂不可预览。可以尝试下载归档包。</p>' + action);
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

let collectionSubmission = null;
let collectionFeedbackItem = null;
$('collection-form').addEventListener('submit', async event => {
  event.preventDefault();
  const session = ui.session;
  const fields = $('collection-fields');
  if (!session || fields.disabled) return;
  const input = $('collection-link');
  const body = JSON.stringify({url:input.value.trim()});
  if (collectionSubmission?.body !== body) collectionSubmission = {body, key:crypto.randomUUID()};
  fields.disabled = true;
  collectionFeedbackItem = null;
  collectionFeedback('正在加入队列…');
  try {
    const result = await collectionWrite('/v1/workbench/collections', body, collectionSubmission.key);
    if (session !== ui.session) return;
    collectionSubmission = null;
    input.value = '';
    collectionFeedbackItem = result.duplicate ? null : result.items[0].id;
    collectionFeedback(result.duplicate ? '该商品已有采集任务。' : result.queue_position ? `已加入队列，前面还有 ${result.queue_position} 个任务。` : '正在打开天猫页面检测登录状态…');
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
for (const id of ['detail','image']) {
  const dialog = $(id + '-dialog');
  dialog.querySelector('[data-close]').addEventListener('click', () => dialog.close());
  dialog.addEventListener('close', () => {
    if (dialog.open) return;
    if (id === 'detail') dialogVersion++;
    replace($(id + '-content'),'');
  });
}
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
  else if (action === 'task-skills') showTaskSkills();
  else if (action === 'gallery') openGallery(key);
  else if (action === 'image') showImage(key,caption);
  else if (action === 'album') openAlbum(key);
  else if (['collection-verify','collection-retry','collection-recheck','collection-delete'].includes(action)) collectionAction(button,action.slice(11),key);
});
window.addEventListener('popstate', () => {
  if (ui.session) {
    renderView();
    refresh();
  }
});

connect();
