() => {
  const text = (element, selector) => element.querySelector(selector)?.textContent.trim() || "";
  const properties = {};
  for (const row of document.querySelectorAll('[class^="generalParamsInfoItem--"]')) {
    const key = text(row, '[class^="generalParamsInfoItemTitle--"]');
    if (key) properties[key] = text(row, '[class^="generalParamsInfoItemSubTitle--"]');
  }
  const images = [];
  function add(selector, role) {
    for (const img of document.querySelectorAll(selector)) {
      const url = img.dataset.original || img.dataset.src || img.getAttribute("src");
      if (url) images.push({role, url, label: img.alt || img.closest('[class^="valueItem--"]')?.textContent.trim() || "",
                            sku_id: img.closest("[data-sku-id]")?.getAttribute("data-sku-id"), order_evidence: "dom_order"});
    }
  }
  add('[class^="thumbnailItem--"] img[class^="thumbnailPic--"]', "main");
  add('img[class^="valueItemImg--"]', "sku");
  add("img.descV8-singleImage-image", "detail");
  const shop = text(document, '[class^="shopName--"]');
  const shopLink = document.querySelector('[class^="shopNameWrap--"] a[href],a[href*=".taobao.com"][class^="shopName"]');
  return {title: text(document, '[class^="MainTitle--"]') || document.title, properties,
    brand: properties["品牌"] || "", shop, shop_url: shopLink?.href || "",
    region_error: !images.some(r => r.role === "main") || !images.some(r => r.role === "detail") ?
      "主图或详情选区缺少可核对的图位" : "",
    category: properties["产品类别"] || properties["品类"] || "", images,
    candidates: Array.from(document.querySelectorAll('a[href*="item.taobao.com/item.htm"]'), a => a.href)};
}
