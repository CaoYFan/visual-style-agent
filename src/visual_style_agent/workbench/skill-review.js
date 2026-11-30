(async function(){
  const get=id=>document.getElementById(id);
  const embedded=get('snapshot');
  const query=new URLSearchParams(location.search);
  async function json(url,options){
    const response=await fetch(url,options);
    if(response.status===204)return null;
    const data=await response.json();
    if(!response.ok) throw new Error(data.error||response.statusText);
    return data;
  }
  try{
    if(!embedded) await json('/v1/workbench/session',{method:'POST'});
    const model=embedded?JSON.parse(embedded.textContent):await json('/v1/workbench/items/'+encodeURIComponent(query.get('run'))+'/skill-review'+(query.has('review')?'?review='+encodeURIComponent(query.get('review')):''));
    get('title').textContent=model.title;
    if(model.blocked){
      get('status').textContent=model.blocked;get('scores').textContent=model.detail;
      get('paths').closest('section').hidden=true;get('actions').closest('section').hidden=true;return;
    }
    if(model.manual){
      get('status').textContent='需人工补充';
      const hits=model.manual.copy_hits||[];
      get('layers').textContent=(hits.length?'“'+hits.join('、')+'”属于商品参数文案，建议从风格说明中排除。':'部分测量或说明缺少可核验的依据，建议定向重试该段。')+' 已用 '+(model.used_tokens||0)+' tokens。';
      get('scores').textContent=model.manual.field_errors.concat(model.manual.images||[]).join(' · ');
      for(const [choice,label] of model.choices||[]){
        const button=document.createElement('button');button.textContent=label;
        button.disabled=!!embedded;
        button.onclick=async()=>{
          try{button.disabled=true;await json('/v1/workbench/items/'+encodeURIComponent(model.job)+'/skill-wait',
            {method:'POST',headers:{'Content-Type':'application/json','Idempotency-Key':crypto.randomUUID()},
             body:JSON.stringify({hash:model.wait_hash,choice})});get('waitChoices').textContent='已记录选择，正在定向修正。';}
          catch(e){button.disabled=false;get('status').textContent=e.message;}
        };get('waitChoices').append(button);
      }
      get('availability').textContent='字段核对完成后可继续蒸馏。';
      get('paths').closest('section').hidden=true;
      return;
    }
    get('status').textContent=(model.status==='pending'?'待审核':'已记录决定')+(model.is_mock?' · 模拟数据':'');
    if(model.notice){
      get('notice').hidden=false;get('noticeText').textContent=model.notice;
      if(model.previous_opinion){get('previous').hidden=false;get('previous').textContent=model.previous_opinion;}
    }
    function watchPlan(){
      get('status').textContent='已提交，正在生成补蒸馏计划。';
      async function poll(){
        try{
          const result=await json('/v1/workbench/items/'+encodeURIComponent(model.job)+'/skill-review?'+new URLSearchParams({review:model.review_id,progress:'1'}));
          if(result.review){location.replace('/skill-review?'+new URLSearchParams({run:result.run,review:result.review}));return;}
          if(result.message){get('status').textContent=result.message;return;}
          setTimeout(poll,2000);
        }catch(error){get('status').textContent=error.message;}
      }
      poll();
    }
    if(model.planning&&!embedded)watchPlan();
    for(const name of ['格式检查','完整性检查','加载测试','两臂盲评']){
      const row=model.layers.find(r=>r.name===name),tag=document.createElement('span');
      tag.className='layer';tag.textContent=model.simple&&name==='两臂盲评'?'盲评 · 仅供参考，不影响通过':name+' · '+(!row?'未执行':row.passed?'通过':/待人工确认|盲评样本不足或单一，需要人工确认/.test(row.reason||'')?'待人工确认':'未通过');get('layers').append(tag);
    }
    get('sample').textContent='盲评样本'+({insufficient:'不足',single:'单一',sufficient:'充足'}[model.sample]||'待核对')+' · 两臂总分差 '+(model.difference??'未测')+' · 已记录 '+model.history.length+' 个版本';
    if(model.legacy)get('sample').append(' · 四层结果来自历史验收报告');
    if(!model.simple&&model.manual_conditions?.length){
      const list=document.createElement('ul');
      for(const item of model.manual_conditions){const li=document.createElement('li');li.textContent=item;list.append(li);}
      get('layers').after(list);
    }
    get('scores').textContent=JSON.stringify({得分:model.scores,无效题:model.invalid_questions,问题:model.issues,未通过:model.layers.filter(r=>!r.passed)
      .map(r=>r.name==='完整性检查'&&model.issues?.length?{name:r.name}:r)},null,2);
    if(model.plan.length){
      get('roundPlan').hidden=false;
      for(const item of model.plan){
        const row=get('planItems').insertRow();
        row.insertCell().textContent=item.quotes?.length?item.quotes.join(' / '):'—';
        const cell=row.insertCell(),target=document.createElement('small');
        target.textContent=item.target_label+((item.source||[]).includes('self_check')?' · 系统自查':'');
        cell.append(target,document.createElement('br'),item.instruction);
      }
    }
    for(const version of model.history){
      const li=document.createElement('li'),label='第 '+version.round+' 轮，第 '+version.attempt+' 次修正 · '+(version.decision||'待审核');
      if(embedded){li.textContent=label+' · '+version.run_id;}
      else{const link=document.createElement('a');link.textContent=label;link.href='/skill-review?'+new URLSearchParams({run:version.run_id,review:version.review_id});li.append(link);}
      get('versions').append(li);
    }
    get('history').textContent=model.diff.length?'本版变更文件\n'+model.diff.join('\n'):'没有可比较的文件差异。';
    const select=get('paths');
    for(const path of ['SKILL.md',...Object.keys(model.files).filter(k=>k!=='SKILL.md').sort()]) select.add(new Option(path,path));
    function show(){
      const path=select.value,content=model.files[path],view=get('content');view.replaceChildren();
      get('selected').textContent=path;
      get('derived').textContent=({'SKILL.md':'主图位清单由 blueprint 与逐位规则生成','references/slots.md':'由跨商品的图位类型生成','references/blueprint.json':'由种子商品实测图序生成','references/overlays.json':'由逐位叠加标签生成','references/uncertainty.md':'由规则、图位类型与盲评样本生成'}[path]||(path.startsWith('references/evidence/')?'由训练图册生成':''));
      if(content.image){const image=new Image();image.alt=path;image.src=content.image;view.append(image);return;}
      let text=content.text;
      if(path.endsWith('.json')){try{text=JSON.stringify(JSON.parse(text),null,2);}catch{/* A sealed answer shows its hash. */}}
      for(const part of (path==='SKILL.md'?text.split(/(?=^## )/m):[text])){
        const pre=document.createElement('pre');pre.textContent=part;view.append(pre);
      }
    }
    select.value='SKILL.md';select.onchange=show;show();
    if(model.simple){
      const layers=model.layers.slice(0,3).filter(row=>row.passed).length;
      get('status').textContent=layers+' / 3 层检查通过，盲评仅供参考。'+(model.scene_status||'')+(model.inferred_count?'有 '+model.inferred_count+' 个推测品类仅列入不确定项。':'');
      for(const record of model.resolutions||[]){
        const line=document.createElement('p');line.className=record.resolved_by==='agent'?'agent-resolution':'';
        line.textContent=(record.resolved_by==='agent'?'Agent':'使用者')+'通过'+record.method+'处理了等待项。';get('resolutions').append(line);
      }
      const briefs=Object.keys(model.files).filter(path=>/^references\/briefs\/slot-\d+\.md$/.test(path)).sort();
      function showBrief(path){
        const node=get('brief'),text=model.files[path].text,modern=text.includes('## 场景选择\n');
        const parts=modern?text.split('## 场景选择\n')[1].split(/^#{3,4} /m):text.split(/^### /m);
        node.replaceChildren();const heading=document.createElement('h3');heading.textContent='第 '+Number(path.match(/slot-(\d+)/)[1])+' 位';node.append(heading);
        if(modern){
          const layout=document.createElement('p');layout.textContent=text.split('## 本图位版式\n')[1].split('## 场景选择')[0].trim().split('\n').slice(1).join('\n').trim();node.append(layout);
        }
        const select=document.createElement('select'),label=document.createElement('label');
        label.className='scene-choice';label.append(modern?'查看场景描述':'本商品选哪个场景',select);
        const body=document.createElement('div');node.append(label,body);
        select.setAttribute('aria-label',modern?'查看场景描述':'本商品选哪个场景');
        for(const part of parts.slice(1)){
          const title=part.split('\n')[0];if(title!=='其他可选场景')select.add(new Option(title,part));
        }
        if(!modern){
          const measured=model.files[path.replace('/briefs/','/slots/').replace(/\.md$/,'.json')];
          if(measured){const scene=JSON.parse(measured.text).scene;
            const match=Array.from(select.options).find(option=>option.text===scene);if(match)select.value=match.value;}
        }
        select.onchange=()=>{
          body.replaceChildren();const part=select.value;
          const ref=part.match(/!\[[^\]]*\]\(([^)]+)\)/);
          if(ref){const file=new URL(ref[1],'https://local.invalid/'+path).pathname.slice(1);
            if(model.files[file]?.image){const img=new Image();img.src=model.files[file].image;img.alt='所选场景参考图';body.append(img);}}
          const lines=part.split('\n').slice(1).filter(line=>line&&!line.startsWith('!['));
          for(const line of lines){const para=document.createElement('p');para.textContent=line;body.append(para);}
          const copy=body.lastElementChild;
          if(copy?.tagName==='P'){copy.title='点击选中整段，复制出图描述';copy.onclick=()=>{
            const range=document.createRange();range.selectNodeContents(copy);
            const selection=window.getSelection();selection.removeAllRanges();selection.addRange(range);
          };}
        };select.onchange();
      }
      if(briefs.length){
        get('briefs').hidden=false;
        for(const path of briefs){
          const id=path.match(/slot-(\d+)/)[1],link=document.createElement('a');
          link.href='#brief';link.textContent='第 '+Number(id)+' 位';link.onclick=()=>showBrief(path);
          const ref=model.files['references/images/slot-'+id+'.jpg'];
          if(ref){const img=new Image();img.src=ref.image;img.alt='';link.prepend(img);}
          get('thumbnails').append(link);
        }
        showBrief(briefs[0]);
      }
      const container=get('paths').closest('section'),details=document.createElement('details'),summary=document.createElement('summary');
      summary.textContent='展开文件与技术详情';details.append(summary,...container.children);container.append(details);
      const form=document.querySelector('form');form.hidden=false;
      get('second').hidden=false;get('selfCheck').parentElement.hidden=true;get('submit').hidden=true;
      get('opinion').parentElement.firstChild.textContent='意见（可选）';
      get('opinion').value=model.previous_opinion||'';
      if(embedded){get('availability').textContent='这是离线快照，请在工作台打开本版本后提交。';form.hidden=true;return;}
      for(const [action,label] of Object.entries({approve:'通过',second:'二次蒸馏',redistill:'重新蒸馏'})){
        const button=document.createElement('button');button.textContent=label;button.disabled=!model.actions.includes(action);
        button.onclick=async()=>{
          const opinion=get('opinion').value.trim();
          const decision={action,review_id:model.review_id,hash:model.hash,reviewer:'caoyifan'};
          if(action==='second')Object.assign(decision,{opinion,self_check:!opinion});
          if(action==='redistill')Object.assign(decision,{reuse_measurements:true,redistill_reason:opinion});
          if(action==='approve'&&opinion)decision.review_note=opinion;
          for(const b of get('actions').children)b.disabled=true;
          try{await json('/v1/workbench/items/'+encodeURIComponent(model.job)+'/skill-review',{method:'POST',
            headers:{'Content-Type':'application/json','Idempotency-Key':crypto.randomUUID()},body:JSON.stringify(decision)});
            if(action==='second')watchPlan();else location.replace('/skill-review?'+new URLSearchParams({run:model.job}));}
          catch(e){get('message').textContent=e.message;for(const b of get('actions').children)b.disabled=!model.actions.includes(b.dataset.action);}
        };button.dataset.action=action;get('actions').append(button);
      }
      if(model.actions.includes('approve'))get('availability').textContent='审核人 caoyifan';
      if(!model.actions.includes('approve'))get('availability').textContent=model.is_mock?'这是模拟候选，请使用真实数据完成验收。':'当前版本无法通过，请查看验收详情后选择蒸馏方式。';
      return;
    }
    const labels={approve:'批准',second:'二次蒸馏',redistill:'重新蒸馏',discard:'作废'};
    get('availability').textContent=model.is_mock?'模拟候选仅可重新蒸馏或作废。':(!model.actions.includes('approve')?'批准不可用，请查看未通过的验收项。':'');
    if(model.legacy)get('availability').append(' 旧版缺少写作快照，首次二次蒸馏将重写写作部分。');
    function estimate(key){
      const info=model.estimate||{},node=get('estimate');
      if(!['second','redistill'].includes(key)){node.textContent='预计模型费用为 0。';return;}
      if(key==='redistill'&&info.units){
        const amount=get('reuse').checked?info.reuse:info.fresh;
        node.textContent='本轮预计费用 '+amount.toFixed(4)+' '+info.currency+'，按冻结工作量与重试系数估算。';return;
      }
      if(key==='second'){
        const selfOnly=!get('opinion').value.trim()&&get('selfCheck').checked;
        const units=info.second?.[selfOnly?'self':'upper'];
        node.textContent=selfOnly?'系统自查预计费用':'预计上限';
        if(units){
          const entries=Object.entries(units),factor=info.retry_factor||1;
          const calls=entries.reduce((sum,[,n])=>sum+Math.ceil(n*factor),0);
          node.append(' · '+calls+' 次模型调用');
          if(info.units)node.append(' · '+entries.reduce((sum,[task,n])=>sum+Math.ceil(n*factor)*info.units[task],0).toFixed(4)+' '+info.currency);
          else node.append(' · 暂无费用单价');
          if(!selfOnly)node.append('（含规划，原话引用校验失败时最多重试一次）');
        }else node.append(' · 当前配置缺少费用预估。');
        return;
      }
      node.textContent='复用测量会跳过对应的模型调用。当前配置缺少费用预估。';
    }
    let action;const form=document.querySelector('form');
    get('opinion').oninput=get('selfCheck').onchange=()=>estimate('second');
    get('reuse').onchange=()=>estimate('redistill');
    for(const [key,label] of Object.entries(labels)){
      const btn=document.createElement('button');btn.textContent=label;btn.disabled=!model.actions.includes(key);
      btn.onclick=()=>{action=key;for(const other of get('actions').children)other.setAttribute('aria-pressed',String(other===btn));
        form.hidden=false;get('second').hidden=key!=='second';get('fresh').hidden=key!=='redistill';
        get('ackBox').hidden=key!=='approve'||!model.ack;get('reviewerBox').hidden=!(embedded||model.pilot);get('personalBox').hidden=!embedded;
        get('submit').textContent=(embedded?'导出决定':'提交决定')+' · '+label;
        estimate(key);
      };get('actions').append(btn);
    }
    if(model.previous_opinion!=null&&model.actions.includes('second')){
      get('opinion').value=model.previous_opinion;
      [...get('actions').children].find(button=>button.textContent===labels.second).click();
    }
    form.onsubmit=async event=>{event.preventDefault();const decision={review_id:model.review_id,hash:model.hash,action};
      if(action==='second'){decision.opinion=get('opinion').value;decision.self_check=get('selfCheck').checked;
        if(!decision.opinion.trim()&&!decision.self_check){get('message').textContent='请填写优化意见或开启自查。';return;}}
      if(action==='redistill'){decision.reuse_measurements=get('reuse').checked;decision.redistill_reason=get('reason').value;}
      if(action==='approve'&&model.ack){decision.acknowledge_blind_sample=get('ack').checked;if(!decision.acknowledge_blind_sample){get('message').textContent='请确认盲评样本限制。';return;}}
      if(model.pilot||embedded)decision.reviewer=get('reviewer').value.trim();
      if(embedded){
        if(!decision.reviewer||!get('personal').checked){get('message').textContent='请填写审核人姓名并确认本决定由本人作出。';return;}
        Object.assign(decision,{submitted_via:'review_page',exported_at:new Date().toISOString(),personal_confirmation:true});
        const a=document.createElement('a');a.href=URL.createObjectURL(new Blob([JSON.stringify(decision,null,2)],{type:'application/json'}));a.download='decision.json';a.click();setTimeout(()=>URL.revokeObjectURL(a.href),1000);get('message').textContent='决定已导出，导入后生效。';return;}
      try{get('submit').disabled=true;await json('/v1/workbench/items/'+encodeURIComponent(model.job)+'/skill-review',{method:'POST',headers:{'Content-Type':'application/json','Idempotency-Key':crypto.randomUUID()},body:JSON.stringify(decision)});if(action==='second'){get('message').textContent='意见已提交，正在规划。';watchPlan();}
        else location.replace('/skill-review?'+new URLSearchParams({run:model.job}));}
      catch(e){get('message').textContent=e.message;get('submit').disabled=false;}
    };
  }catch(e){get('status').textContent=e.message;}
})();
