// Offline provider responses. Never used by a configured model provider.
export function visualFixture(task, input) {
  const mock = {is_mock:true};
  const layout = {role:'flatlay',purpose:'平铺展示',subject:{x:.15,y:.1,width:.7,height:.8},whitespace:'两侧对称',crop:'全貌',
    people:[],background:'影棚',background_color:'灰白',light_direction:'左侧',light_quality:'柔和',labels:[],
    observed:'主体高度八成，左右留白等宽。',inferred:'以固定留白比较不同品类轮廓。'};
  if (task==='visual_measure') return {...mock,frames:input.images.map(row=>({image_id:row.image_id,layout,source_copy:[]}))};
  if (task==='visual_rules') return {...mock,
    principles:['保留对称留白','侧光勾勒轮廓','整件呈现比例'].map(rule=>({rule,evidence:input.evidence.map(r=>r.id),
      transfer:'鞋类平铺时保留侧边留白。',distinctive:'稳定复现的边距与侧光组合',exception:'信息图例外',prior_delta:'加深'})),
    heuristics:['有模特时保留脚部','无模特时平铺','有卖点时加入卡片','无资料时留白','暗色商品调亮背景'],
    categories:Object.fromEntries(input.categories.map(c=>[c,{anchor:'商品中心',detail:'主要材质',adjustment:'主体高度六至八成'}])),
    inference_method:'沿用留白，按轮廓调整中心。',misreadings:['侧光并非固定色温','留白不等于白底'],boundaries:['未验证鞋类效果']};
  if (task==='visual_author') return {...mock,sections:Object.fromEntries(input.sections.map(s=>[s,'按图位读取规则，保留原商品。'])),
    brand_style:'MOCK 等距留白与侧光。',cards:input.references.map(r=>({reference:r.reference,purpose:r.layout.purpose,
      arrangement:'左右留白',intent:'看清轮廓',transfer:'适配商品中心',limits:'不可迁移商品身份。'}))};
  if (task==='visual_load') {
    const bp=JSON.parse(input.runtime['references/blueprint.json']);
    const slots=bp.slots.slice(0,bp.main_image_count);
    return {...mock,slots,selling_points_present:'use_target_copy',selling_points_absent:'omit_group',
      logo_present:'use_target_logo',logo_absent:'omit_group',plan:slots.map(row=>({...row,subject:layout.subject,model_count:0,light_direction:layout.light_direction,execution:'按实测框居中调整目标商品。'}))};
  }
  if (task==='visual_answer') return {...mock,composition:input.runtime?'主体高度八成，两侧留白':'居中',people:'无人',
    light:input.runtime?'左侧柔光':'影棚照明',overlays:'无需叠加'};
  if (task==='visual_grade') {
    const grade=answer=>({composition:answer.composition.includes('八成')?2:1,people:2,light:answer.light.includes('左侧')?2:1,overlays:2});
    return {...mock,first:grade(input.answers[0]),second:grade(input.answers[1]),reason:'按封存件逐维对照。'};
  }
  if (task==='visual_boundary') return {...mock,inferred:true,rationale:'依据跨品类留白原则推断。',uncertainties:['该品类的最佳裁切未经验证']};
  throw new Error('Unknown visual fixture');
}
