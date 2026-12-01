() => {
 const DOM_IMAGE_LIMIT=__DOM_IMAGE_LIMIT__;
 const area=document.getElementById('page-content-area')||document.body;
 const text=area.innerText||'';
 const start=text.indexOf('参数信息\n\n');
 let end=start<0?-1:text.indexOf('\n\n尺码信息',start);
 if(end<0&&start>=0)end=text.indexOf('\n\n图文详情',start);
 const nav=document.querySelector('#J_SiteNavLogin a[href*="my_itaobao"]');
 const item=window.__ICE_APP_CONTEXT__?.loaderData?.home?.data?.res?.item;
 const urlId=new URL(location.href).searchParams.get('id');
 const currentCategoryId=urlId && String(item?.itemId)===urlId ? String(item?.categoryId??'') : '';
 const shopLabel=Array.from(area.querySelectorAll('span[title]')).find(e=>/旗舰店|专卖店|专营店/.test(e.title));
 const shopAnchor=shopLabel?.closest('a[href]');
 const properties={};
 for(const row of area.querySelectorAll('[class^="generalParamsInfoItem--"],[class^="emphasisParamsInfoItem--"]')){
   const emphasis=row.className.startsWith('emphasisParamsInfoItem--');
   const title=row.querySelector('[class^="generalParamsInfoItemTitle--"],[class^="emphasisParamsInfoItemTitle--"]')?.textContent?.trim();
   const subtitle=row.querySelector('[class^="generalParamsInfoItemSubTitle--"],[class^="emphasisParamsInfoItemSubTitle--"]')?.textContent?.trim();
   if(title&&subtitle)properties[emphasis?subtitle:title]=emphasis?title:subtitle;
 }
 const sourcesOf=i=>[i.getAttribute('data-ks-lazyload'),i.getAttribute('data-src'),i.getAttribute('data-original'),i.currentSrc,i.src].filter(Boolean);
 const sourceOf=i=>sourcesOf(i)[0];
 const images=Array.from(area.querySelectorAll('img')).filter(i=>!i.classList.contains('desc_anchor')&&(/^(mainPic--|thumbnailPic--|descV8-)/.test(i.className)||(i.classList.contains('richImg')&&i.closest('.descV8-richtext')))).slice(0,DOM_IMAGE_LIMIT).map(i=>({
   role:i.className.startsWith('mainPic--')?'main':i.className.startsWith('thumbnailPic--')?'gallery':'detail',
   url:sourceOf(i)||'',alternate_urls:sourcesOf(i).slice(1),width:i.naturalWidth,height:i.naturalHeight}));
 return {url:location.href,title:document.title,product_title:area.querySelector('[class^="mainTitle--"]')?.textContent?.trim()||'',
   /* VARIANT_FIELDS */
   parameters:start>=0?text.slice(start,end>start?end:start+5000):'',properties,images,current_category_id:currentCategoryId,
   description_candidates:Array.from(area.querySelectorAll('img')).filter(i=>i.closest('[class*="desc"],[class*="Desc"]')&&/alicdn\.com/.test(i.src)).slice(0,DOM_IMAGE_LIMIT).map(i=>({url:i.currentSrc||i.src,source_url:sourceOf(i),class:i.className,parent_class:i.parentElement?.className||''})),
   shop:shopLabel?.title||null,shop_url:shopAnchor?.href||null,
   authenticated:!!nav&&!!nav.textContent?.trim()&&!/登录/.test(nav.textContent),
   login_prompt:/请登录/.test(document.querySelector('#J_SiteNavLogin')?.innerText||''),
   login_frame:Array.from(document.querySelectorAll('iframe')).some(f=>/login\.taobao\.com/.test(f.src)&&f.getBoundingClientRect().height>100),
   jsonld:Array.from(document.querySelectorAll('script[type="application/ld+json"]')).slice(0,20).map(s=>s.textContent.slice(0,500000))};
}
