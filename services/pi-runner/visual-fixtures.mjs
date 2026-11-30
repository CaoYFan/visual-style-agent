// Offline provider responses. Never used by a configured model provider.
export function visualFixture(task, input) {
  const mock = {is_mock:true};
  const layout = {role:'flatlay',purpose:'product_showcase',subject:{x:.15,y:.1,width:.7,height:.8},whitespace:'两侧对称',crop:'garment_only',
    people:[],background_kind:'light_solid',background_note:'影棚',background_color:'灰白',light_direction:'左侧',light_kind:'studio_soft',light_note:'柔和',labels:[],
    observed:'主体高度八成，左右留白等宽。',inferred:'以固定留白比较不同品类轮廓。'};
  if (task==='visual_measure') return {...mock,frames:input.images.map(row=>({image_id:row.image_id,layout,source_copy:[]}))};
  if (task==='visual_style_rules') {
    const products=new Set(), evidence=[];
    for (const row of input.evidence) {
      if (row.products.some(id=>!products.has(id))) {
        evidence.push(row.id);
        row.products.forEach(id=>products.add(id));
      }
    }
    return {...mock,rules:Object.entries(examples).flatMap(([dimension,rows])=>rows.map((_,i)=>
      example({id:dimension+'-'+(i+1),dimension,layer:'brand_visual',type:'visual_style',scope:'general',evidence},i)))};
  }
  if (task==='visual_review_plan') {
    const items=[];
    for(const quote of input.opinion.split(/[；;。\n]+/).map(s=>s.trim()).filter(Boolean)){
      const allowed=Object.keys(input.allowed);
      let targets=allowed.filter(t=>quote.includes(t)||t.startsWith('sections/')&&quote.includes(t.slice(9))||t.startsWith('inferred/')&&quote.includes(t.slice(9)));
      for(const match of quote.matchAll(/第\s*(\d+)\s*位/g))targets.push('slots/slot-'+match[1].padStart(2,'0')+'.json');
      if(!targets.length&&/参考图.*重复/.test(quote)){
        const slots=allowed.filter(t=>t.startsWith('slots/')&&input.allowed[t].reference);
        targets=slots.filter(t=>slots.some(other=>other!==t&&input.allowed[other].observation===input.allowed[t].observation));
        if(!targets.length)targets=slots;
      }
      if(!targets.length&&/规则|背景|光线|颜色|品牌调性|氛围|模特/.test(quote)){
        targets=allowed.includes('rules')?['rules']:allowed.filter(t=>!t.includes('/')).slice(0,1);
        if(quote.includes('氛围')&&allowed.includes('sections/brand-style'))targets.push('sections/brand-style');
      }
      const instruction=/颜色太灰/.test(quote)?'调整用色规则，减轻灰感，保留商品本色。':
        /冬季户外/.test(quote)?'强化冬季户外场景的光线与人物自然姿态。':
        /参考图.*重复/.test(quote)?'在同用途训练图中重新选取未重复的参考图。':quote;
      for(const target of new Set(targets))if(allowed.includes(target))items.push({target,instruction,quote});
    }
    return {...mock,items,...(items.length?{}:{explanation:"请描述希望改变的画面效果。"})};
  }
  if (task==='visual_rules') return {...mock,
    principles:['保留对称留白','侧光勾勒轮廓','整件呈现比例'].map(rule=>({rule,evidence:input.evidence.map(r=>r.id),
      transfer:'鞋类平铺时保留侧边留白。',distinctive:'稳定复现的边距与侧光组合',exception:'信息图例外',prior_delta:'加深'})),
    heuristics:['有模特时保留脚部','无模特时平铺','有卖点时加入卡片','无资料时留白','暗色商品调亮背景'],
    categories:Object.fromEntries(input.categories.map(c=>[c,{anchor:'商品中心',detail:'主要材质',adjustment:'主体高度六至八成'}])),
    misreadings:['侧光并非固定色温','留白不等于白底'],boundaries:['未验证鞋类效果']};
  if (task==='visual_inference') return {...mock,inferred:Object.fromEntries(input.categories.map(c=>[c,{
    applicable_rule_ids:[],adjustments:[],not_applicable:'现有规则依赖衣身轮廓。',uncertain:['实际留白比例']}]))};
  if (task==='visual_author') return {...mock,sections:Object.fromEntries(input.sections.map(s=>[s,'按图位读取规则，保留原商品。'])),
    brand_style:'MOCK 等距留白与侧光。'};
  if (task==='visual_cards') {
    const values={intent:'看清轮廓',transfer:'适配商品中心',limits:'仅在留白充足时使用。'};
    return {...mock,cards:Object.fromEntries(Object.entries(input.fields).map(([ref,fields])=>
      [ref,Object.fromEntries(fields.map(k=>[k,values[k]]))]))};
  }
  if (task==='visual_load') {
    const bp=JSON.parse(input.runtime['references/blueprint.json']);
    const slots=bp.slots.slice(0,bp.main_image_count);
    const guide=input.runtime['references/scenes.md']||'';
    const table=new Map();
    for(const line of (guide.split('## 场景适配表')[1]||'').split('\n')){
      const cells=line.split('|').slice(1,-1).map(value=>value.trim());
      if(cells.length===5)table.set(cells[0].replace('（兜底）',''),cells);
    }
    const scenePlans=Object.fromEntries((input.test_products||[]).map(product=>[product,slots.map(row=>{
      const slot=JSON.parse(input.runtime[row.rule]),reference=slot.scene;
      const mapping=table.get(reference);
      const matches=tags=>tags.split('、').some(tag=>tag&&product.includes(tag));
      const graphic=reference==='平面设计底'&&(!slot.layout.people.length||slot.layout.role==='information');
      let scene=graphic||reference==='浅灰影棚'?reference:'白底影棚';
      let reason='未识别到商品特征，按兜底';
      if(mapping&&matches(mapping[3])){
        scene=mapping[4];reason='商品特征列在不适合栏，采用替换场景';
      }else if(mapping&&matches(mapping[2])){
        scene=reference;reason='商品特征列在适合栏，保留参考图场景';
      }
      return {position:row.position,arrangement:slot.arrangement,reference_scene:reference,scene,reason};
    })]));
    return {...mock,...(input.test_products?{scene_plans:scenePlans}:{}),slots,selling_points_present:'use_target_copy',selling_points_absent:'omit_group',
      logo_present:'use_target_logo',logo_absent:'omit_group',plan:slots.map(row=>{
        const measured=JSON.parse(input.runtime[row.rule]).layout;
        return {...row,subject:measured.subject,model_count:measured.people.length,light_direction:measured.light_direction,execution:'按实测框居中调整目标商品。'};
      })};
  }
  if (task==='visual_answer') return {...mock,composition:input.runtime?'主体高度八成，两侧留白':'主体居中，占画面高度七成',people:'无人',
    light:input.runtime?'左侧柔光':'影棚照明',overlays:'无需叠加'};
  if (task==='visual_grade') {
    const grade=answer=>({composition:answer.composition.includes('八成')?2:1,people:2,light:answer.light.includes('左侧')?2:1,overlays:2});
    return {...mock,first:grade(input.answers[0]),second:grade(input.answers[1]),reason:'按封存件逐维对照。'};
  }
  if (task==='visual_boundary') return {...mock,inferred:true,rationale:'依据跨品类留白原则推断。',uncertainties:['该品类的最佳裁切未经验证']};
  throw new Error('Unknown visual fixture');
}

const examples={
  product:[['structure_preservation','保留目标商品可见的门襟与口袋结构。'],['color_accuracy','色卡使用已确认的商品色名。'],['front_back_pair','同款正背图成对排列。']],
  lighting:[['scene_lighting','背景明亮，阴影边缘柔和。'],['color_accuracy','保留面料在自然光下的本色。'],['detail_closeup','近景以浅阴影呈现纹理起伏。']],
  layout:[['hero_composition','主体居中，顶部留出标题空间。'],['label_stack','信息标签沿左侧纵向排列。'],['typography','标题字重高于说明文字。']],
  detail:[['detail_closeup','裁切至可见的缝线细节。'],['spec_card','规格信息使用独立圆角卡片。'],['icon_row','图标沿底边水平等距排列。']],
  outfit:[['model_pose','人物双臂自然下垂展示衣身。'],['flatlay_sku','多色单品等宽平铺。'],['recommendation_board','穿搭推荐区按套分组展示。']]
};
export function example(rule,i){
  const [topic,instruction]=examples[rule.dimension][i];
  return {...rule,topic,instruction:'MOCK '+instruction,exceptions:[],
    slot_role:{product:'flatlay',lighting:'hero',layout:'hero',detail:'detail',outfit:'worn'}[rule.dimension]};
}
