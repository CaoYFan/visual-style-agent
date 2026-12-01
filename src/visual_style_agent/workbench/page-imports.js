const pageTransfers = new Map();
const pageChunk = 4 * 1024 * 1024;
const safePageLink = value => /^https:\/\//.test(value || '') ? escape(value) : '';

function pauseEvidence(item) {
  const risk=item.risk_evidence || {};
  const reason={identity_risk:'天猫标记了账号身份风险',http_status:'天猫返回 HTTP '+risk.http_status,restriction_text:risk.restriction_excerpt || '天猫提示访问受限',
    challenge:'天猫弹出验证，请在专用浏览器里完成后点【继续】',login:'请在专用浏览器里登录后点【继续】'}[risk.trigger];
  const guidance=item.stage==='restricted' ? (item.restricted_until ? restrictionMessage(item.restricted_until) : '建议至少 2 小时后，先在专用浏览器里手动打开一个商品页，确认正常再点【继续】。') : '';
  const shot=item.screenshot_url ? '<img alt="暂停时的页面截图" data-image="'+escape(item.screenshot_url)+'">' : '';
  return '<p>'+escape([reason,guidance].filter(Boolean).join('。'))+'</p><details><summary>技术细节</summary><pre>'+
    escape(JSON.stringify({...risk,遮挡元素:item.obstruction || undefined},null,2))+'</pre>'+shot+'</details>';
}

function operationPanel(ops) {
  if (!ops?.length) return '';
  const names={enqueue:'加入队列',recheck:'继续采集',verify:'继续验证',probe:'检查专用浏览器',retry:'继续采集',
    checking:'检查页面',rechecking:'原地检查',awaiting_login:'等待登录或验证',collecting:'采集中',navigate:'打开',reload:'刷新',click:'翻页点击',
    batch_rest_start:'批次休息开始',batch_rest_end:'批次休息结束',not_dispatched:'尝试未发出',paused:'采集暂停',completed:'采集完成',normal:'常规节奏',soft_slow:'降低访问频率'};
  const groups=[['user','你的操作'],['navigation','真实页面访问'],['internal','程序内部']];
  return '<details class="page-records"><summary>操作记录</summary><div>'+groups.map(([key,title])=>'<section><h4>'+title+'</h4><ol>'+
    ops.filter(r=>r.group===key).map(r=>'<li>'+escape(new Date(r.at*1000).toLocaleTimeString('zh-CN',{hour12:false}))+' '+escape(names[r.kind] || r.kind)+
    (r.dispatched===true?' · 已发出':'')+(r.gap_seconds!=null?' · 间隔 '+escape(r.gap_seconds)+' 秒':'')+(r.url?'<small>'+escape(r.url)+'</small>':'')+'</li>').join('')+'</ol></section>').join('')+'</div></details>';
}

function manualPanel(item) {
  const m=item.manual_import;
  if (!m) return '';
  const key=escape(item.item_id);
  const btn=(action,label,id='')=>'<button type="button" data-import="'+action+'" data-id="'+escape(id)+'">'+label+'</button>';
  const review=p=>{
    if (!p.image_choices?.length) return '';
    const images=p.image_choices.map(c=>'<button type="button" draggable="true" data-photo="'+escape(c.key)+'" data-role="'+escape(c.role)+'"><img alt="" width="56" data-image="/v1/workbench/items/'+key+'/page-preview/'+escape(p.id)+'/'+escape(c.key)+'"><span>'+({main:'主图',detail:'详情图',unused:'不用'}[c.role])+'</span></button>').join('');
    if(p.status!=='图片分组待确认')return '<span>图片分组 · '+(p.adjusted?'已调整':p.reviewed?'按推荐使用':'沿用同店规则')+'</span>';
    return '<fieldset data-group="'+escape(p.id)+'" data-hash="'+escape(m.list_hash)+'"><legend>图片分组 · 由页面结构推断</legend>'+
      '<label><input type="radio" name="group-'+escape(p.id)+'" checked value="recommended">按推荐使用</label>'+
      '<label><input type="radio" name="group-'+escape(p.id)+'" value="adjust">调整</label><div data-photos>'+images+'</div>'+
      '<label>品牌 <input data-brand value="'+escape(p.brand)+'"></label>'+btn('review','确认分组',p.id)+'</fieldset>';
  };
  const rows=m.products.map((p,i)=>'<tr><td>'+(p.cover?'<img alt="" data-image="'+escape(p.cover)+'">':'')+escape(p.title || '待保存商品')+(i===0?'（种子）':'')+
    '</td><td>'+escape(p.source || '—')+'</td><td>'+(p.main??'—')+' / '+(p.detail??'—')+'</td><td>'+escape(p.status)+(p.main_size?' · '+escape(p.main_size.join(' × '))+' 像素':'')+(p.lower_resolution?' · 图片较小':'')+'</td><td>'+
    (safePageLink(p.url)?'<a href="'+safePageLink(p.url)+'" target="_blank" rel="noopener noreferrer">打开商品页</a> '+btn('copy','复制链接',p.url):'')+
    (p.status==='缺详情图'?btn('choose','重新上传'):'')+(p.status==='店铺待确认'?btn('confirm','计入',p.id):'')+
    (p.source==='手动保存'?btn('remove','移除',p.id):'')+(m.upload_only && i && p.source?btn('seed','设为种子',p.id):'')+'</td>'+(m.products.some(product=>product.image_choices?.length)?'<td>'+review(p)+'</td>':'')+'</tr>').join('');
  const alternatives=m.can_finish && m.valid<m.target ? btn('finish','现在就用这 '+m.valid+' 个开始蒸馏（推荐）',m.list_hash)+btn('choose','继续上传') : '';
  const storeName=escape(m.shop || m.shop_label || '种子商品所在');
  return '<section class="manual-pages" data-item="'+key+'"><h3>'+(m.upload_only?'上传商品页创建任务':'补齐商品')+'</h3><p>'+(m.upload_only?(m.unsupported_link?'该平台暂未接入自动采集，上传 5 个同店商品页即可继续。':'上传至少 5 个同店商品页。'):escape(m.platform_label)+'自动采集已暂停。')+'已采集 '+m.valid+' 个，还差 '+m.missing+' 个（最少 '+m.minimum+'，目标 '+m.target+'）。</p>'+
    (m.upload_only?'<label>店铺名称（选填）<input data-shop maxlength="120" value="'+escape(m.shop_label || m.shop || '')+'"></label>'+btn('shop','保存店铺名称'):'')+
    '<details open><summary>怎么保存</summary><ol><li>在自己的浏览器里打开商品页。</li><li>滚到「图文详情」最底部，让图片加载完成。</li><li>按 Ctrl+S（Mac 按 ⌘S）保存，请连同同名资源文件夹上传，或保存为单个文件 MHTML。</li></ol></details>'+
    '<div class="page-drop"><p>把网页、配套文件夹或 ZIP 拖到这里</p>'+btn('choose','选择文件')+btn('folder','选择文件夹')+
    '<input type="file" multiple hidden accept=".html,.htm,.mhtml,.mht,.zip" data-files><input type="file" multiple webkitdirectory hidden data-folder></div><div data-transfers></div>'+
    '<table><thead><tr><th>商品</th><th>来源</th><th>主图 / 详情图</th><th>状态</th><th>操作</th>'+(m.products.some(p=>p.image_choices?.length)?'<th>图片分组</th>':'')+'</tr></thead><tbody>'+rows+'</tbody></table>'+
    (m.missing && !m.products.some((p,i)=>i && p.status==='未上传')?'<p>请从'+storeName+'店铺任选 '+m.missing+' 个商品保存。'+(safePageLink(m.shop_url)?'<a href="'+safePageLink(m.shop_url)+'" target="_blank" rel="noopener noreferrer">打开店铺</a>':'')+'</p>':'')+
    m.files.filter(f=>f.message || ['uploading','parsing','queued'].includes(f.status)).map(f=>'<p>'+escape(f.name)+' · '+
      (f.status==='uploading'?'等待上传，可重新选择同一文件。 '+btn('abandon','取消上传',f.id):escape(f.message || '等待解析'))+'</p>').join('')+
    (!m.seed_ready?'<p>请先补齐种子商品。</p>':'')+alternatives+
    (m.handoff_error?'<p>'+escape(m.handoff_error)+'</p>'+(m.can_finish && m.valid>=m.target?btn('finish','重新交接',m.list_hash):''):'')+
    (m.upload_only?'':'<details><summary>专用浏览器</summary>'+pauseEvidence(item)+'<p>如果你在自己的浏览器里能正常打开商品页，可以手动保存商品页补齐。</p>'+
    (!m.busy && item.can_recheck && item.platform==='tmall' && Date.now()/1000>=item.probe_after?btn('probe','检查专用浏览器是否恢复'):'')+'</details>')+'</section>';
}

function drawTransfers() {
  for (const panel of document.querySelectorAll('.manual-pages')) {
    const slot=panel.querySelector('[data-transfers]');
    slot.innerHTML=[...pageTransfers.values()].filter(t=>t.item===panel.dataset.item).map(t=>
      '<p>'+escape(t.path)+' <progress max="100" value="'+t.progress+'"></progress> '+escape(t.message || '')+
      (!t.done?'<button type="button" data-import="cancel" data-id="'+t.key+'">取消</button>':'')+'</p>').join('');
  }
}
async function readEntry(entry,base='') {
  if (entry.isFile) return [{file:await new Promise((ok,no)=>entry.file(ok,no)),path:base+entry.name}];
  const reader=entry.createReader(),all=[];
  while (true) {
    const children=await new Promise((ok,no)=>reader.readEntries(ok,no));
    if (!children.length) break;
    for (const child of children) all.push(...await readEntry(child,base+entry.name+'/'));
  }
  return all;
}

async function refreshImport(item) {
  const state=await data('/v1/workbench/items/'+encodeURIComponent(item)+'/import-state',ui.session);
  if (ui.detail?.item_id===item) {
    if (state.stage==='completed') ui.detail=await data('/v1/workbench/runs/'+encodeURIComponent(ui.detail.id),ui.session);
    else Object.assign(ui.detail,state);
    renderWorkflow();
  }
  const index=ui.pending.findIndex(p=>p.item_id===item);
  if (index>=0) {
    const pending=Object.assign(ui.pending[index],state);
    const row=[...$('collection-pending').children].find(node=>node.dataset.item===item);
    if (row) replace(row,pendingContent(pending));
  }
  drawTransfers();
}
async function uploadPages(item,files) {
  const path='/v1/workbench/items/'+encodeURIComponent(item)+'/page-imports';
  const send=(tail,body)=>collectionWrite(path+tail,JSON.stringify(body));
  const reserved=[];
  for (const {file,path:relative} of files.filter(r=>/\.(html?|mhtml?|mht|zip|png|jpe?g|bmp|webp|gif|avif|ico)$/i.test(r.path))) {
    const t={key:crypto.randomUUID(),item,path:relative,progress:0,done:false,message:'准备上传'};
    pageTransfers.set(t.key,t);drawTransfers();
    try {
      if (!file.size || file.size>60*1024*1024) throw new Error('单个文件上限 60 MB');
      const hash=await crypto.subtle.digest('SHA-256',await file.arrayBuffer());
      const sha256=Array.from(new Uint8Array(hash),b=>b.toString(16).padStart(2,'0')).join('');
      if(t.cancelled)throw new Error('已取消');
      const result=await send('',{filename:file.name,relative_path:relative,size:file.size,sha256});
      t.id=result.upload_id;
      if (t.cancelled && !result.duplicate) {await send('/'+t.id+'/cancel',{});throw new Error('已取消');}
      if (result.duplicate) {t.done=true;t.progress=100;t.message='已上传过';}
      else reserved.push({file,t});
    } catch(e) {t.message=e.message;t.done=true;}
  }
  reserved.sort((a,b)=>Number(/\.(html?|mht|mhtml|zip)$/i.test(a.file.name))-Number(/\.(html?|mht|mhtml|zip)$/i.test(b.file.name)));
  for (const {file,t} of reserved) {
    try {
      for(let offset=0,index=0;offset<file.size;offset+=pageChunk,index++){
        if(t.cancelled)throw new Error('已取消');
        const bytes=new Uint8Array(await file.slice(offset,offset+pageChunk).arrayBuffer());
        const parts=[];
        for(let pos=0;pos<bytes.length;pos+=32768)parts.push(String.fromCharCode(...bytes.subarray(pos,pos+32768)));
        await send('/'+t.id+'/chunks',{index,data:btoa(parts.join(''))});
        t.progress=Math.round(100*(offset+bytes.length)/file.size);t.message='正在上传';drawTransfers();
      }
      if(t.cancelled)throw new Error('已取消');
      await send('/'+t.id+'/complete',{});t.message='上传完成';
    } catch(e) {t.message=e.message;}
    t.done=true;drawTransfers();
  }
  await refreshImport(item);
}
document.addEventListener('change',e=>{
  if(!e.target.matches('.manual-pages input[type=file]'))return;
  const files=Array.from(e.target.files,file=>({file,path:file.webkitRelativePath || file.name}));
  uploadPages(e.target.closest('.manual-pages').dataset.item,files).catch(e=>toast(e.message));
});
document.addEventListener('dragover',e=>{if(e.target.closest('.page-drop'))e.preventDefault();});
document.addEventListener('drop',async e=>{
  const panel=e.target.closest('.manual-pages');
  if(!panel)return;
  e.preventDefault();
  const entries=Array.from(e.dataTransfer.items,i=>i.webkitGetAsEntry?.()).filter(Boolean);
  const flat=Array.from(e.dataTransfer.files,file=>({file,path:file.name}));
  try{await uploadPages(panel.dataset.item,entries.length?(await Promise.all(entries.map(entry=>readEntry(entry)))).flat():flat);}
  catch(err){toast(err.message);}
});
document.addEventListener('click',async e=>{
  const button=e.target.closest('button[data-import]');if(!button)return;
  const panel=button.closest('.manual-pages'),item=panel.dataset.item,action=button.dataset.import,id=button.dataset.id;
  const path='/v1/workbench/items/'+encodeURIComponent(item);
  try{
    if(action==='choose' || action==='folder'){panel.querySelector(action==='folder'?'[data-folder]':'[data-files]').click();return;}
    if(action==='copy'){await navigator.clipboard.writeText(id);toast('商品链接已复制');return;}
    if(action==='cancel'){
      const t=pageTransfers.get(id);t.cancelled=true;
      if(t.id)await collectionWrite(path+'/page-imports/'+t.id+'/cancel','{}');
      t.message='已取消';drawTransfers();return;
    }
    button.disabled=true;
    if(action==='abandon')await collectionWrite(path+'/page-imports/'+encodeURIComponent(id)+'/cancel','{}');
    if(action==='probe')await collectionWrite(path+'/probe','{}');
    if(action==='remove')await collectionWrite(path+'/page-imports/'+encodeURIComponent(id),'{}',undefined,'DELETE');
    if(action==='finish')await collectionWrite(path+'/page-imports/finish',JSON.stringify({list_hash:id}));
    if(action==='shop')await collectionWrite(path+'/page-imports/shop',JSON.stringify({shop_name:panel.querySelector('[data-shop]').value}));
    if(action==='seed')await collectionWrite(path+'/page-imports/seed',JSON.stringify({product_id:id}));
    if(action==='review'){
      const group=button.closest('[data-group]');
      const adjusted=group.querySelector('input[value=adjust]').checked;
      const choices=adjusted?[...group.querySelectorAll('[data-photo]')].map(el=>({key:el.dataset.photo,role:el.dataset.role})):null;
      await collectionWrite(path+'/page-imports/review',JSON.stringify({product_id:id,brand:group.querySelector('[data-brand]').value,list_hash:group.dataset.hash,choices}));
    }
    if(action==='confirm')await collectionWrite(path+'/page-imports/confirm',JSON.stringify({product_id:id}));
    await refreshImport(item);
  }catch(err){
    toast(err.message);
    if(action==='finish')await refreshImport(item).catch(e=>toast(e.message));
  }finally{button.disabled=false;}
});

document.addEventListener('click',e=>{
  const photo=e.target.closest('[data-photo]');
  if(!photo)return;
  const g=photo.closest('[data-group]');
  g.querySelector('input[value=adjust]').checked=true;
  photo.dataset.role=({main:'detail',detail:'unused',unused:'main'})[photo.dataset.role];
  photo.querySelector('span').textContent=({main:'主图',detail:'详情图',unused:'不用'})[photo.dataset.role];
});
let draggedPhoto=null;
document.addEventListener('dragstart',e=>{draggedPhoto=e.target.closest('[data-photo]');});
document.addEventListener('dragend',()=>{draggedPhoto=null;});
document.addEventListener('dragover',e=>{if(draggedPhoto && e.target.closest('[data-photos]')===draggedPhoto.parentElement)e.preventDefault();});
document.addEventListener('drop',e=>{
  const target=e.target.closest('[data-photo]');
  if(!target || !draggedPhoto || target.parentElement!==draggedPhoto.parentElement)return;
  e.preventDefault();e.stopPropagation();target.before(draggedPhoto);target.closest('[data-group]').querySelector('input[value=adjust]').checked=true;
},true);
