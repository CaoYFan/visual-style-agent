media => {
  const text = selector => document.querySelector(selector)?.textContent.trim() || "";
  const source = img => img?.dataset.lazyload || img?.dataset.lazyImg || img?.dataset.original ||
    (img && !img.matches(media.placeholder.selector) ? img.getAttribute("src") : "") || "";
  const images = [], skipped = [], colors = [];
  for (const [index, item] of [...document.querySelectorAll("#spec-list li, .spec-list .lh > li")].entries()) {
    if (item.matches(".video,.video-item,[data-type=video]") || item.querySelector("video,.video-icon,.video-play")) {
      skipped.push({role:"video_cover", position:index + 1, order_evidence:"dom_order"});
      continue;
    }
    const img = item.querySelector("img");
    const url = source(img);
    const zoomUrl = img?.dataset.zoom || item.dataset.zoom ||
      (item.matches(".selected,.img-hover") ? document.querySelector("#spec-img")?.getAttribute("jqimg") : "");
    const zoom = zoomUrl && [...document.querySelectorAll("#spec-img, .zoomdiv img, .zoom-image")].find(el =>
      (el.currentSrc || el.src) === new URL(zoomUrl, document.baseURI).href);
    if (url) images.push({role:"main", url, zoom_url:zoomUrl,
      zoom_larger:!!zoom && img.naturalWidth > 0 && img.naturalHeight > 0 &&
        zoom.naturalWidth > img.naturalWidth && zoom.naturalHeight > img.naturalHeight, order_evidence:"dom_order"});
  }
  for (const option of document.querySelectorAll("#choose-attr-1 .item, [data-attr-name='颜色'] .item")) {
    const img = option.querySelector("img");
    const label = option.dataset.value || option.title || img?.alt || option.textContent.trim();
    if (label) colors.push(label);
    const url = source(img);
    if (url) images.push({role:"sku", url, label, sku_id:option.dataset.sku, order_evidence:"dom_order"});
  }
  const detail = document.querySelector("#J-detail-content, #J-detail-con, .detail-content");
  const positions = [];
  if (detail) for (const [index, el] of [detail, ...detail.querySelectorAll("*")].entries()) {
    const role = el.closest(media.notice.selectors) ? "notice" : "detail";
    const top = el.getBoundingClientRect().top;
    const urls = [];
    const background = getComputedStyle(el).backgroundImage;
    for (const match of background.matchAll(/url\(["']?([^"')]+)["']?\)/g)) urls.push(match[1]);
    if (el.matches("img")) urls.push(source(el));
    for (const url of urls.filter(Boolean)) positions.push({top, index, row:{url, role, order_evidence:"dom_position"}});
  }
  positions.sort((a,b) => a.top - b.top || a.index - b.index);
  images.push(...positions.map(entry => entry.row));

  const properties = {};
  for (const item of document.querySelectorAll("#detail .parameter2 li, #parameter-brand li, #detail .p-parameter li")) {
    const parts = item.textContent.trim().match(/^([^：:]+)[：:]\s*(.+)$/);
    if (parts) properties[parts[1].trim()] = parts[2].trim();
  }
  const shop = text("#crumb-wrap .name a, #shop-name a, .J-hove-wrap .name a, .shop-name a");
  const direct = document.querySelector("#crumb-wrap .u-jd, #shop-name .u-jd, .shop-name .self-operated");
  const merchant = text("#shop-name .shop-type, #crumb-wrap .shop-type, .shop-name .shop-type");
  const type = direct && /自营/.test(direct.textContent) ? "direct" : /第三方|商家店铺/.test(merchant) ? "third_party" : "";
  return {title:text(".sku-name, #name h1"), shop, store_type:type,
    shop_url:document.querySelector("#crumb-wrap .name a, #shop-name a, .J-hove-wrap .name a, .shop-name a")?.href || "",
    shop_source:shop ? "store_name" : "",
    brand:properties["品牌"] || text("#parameter-brand a"), properties, colors, images, skipped,
    category:properties["类别"] || "", unavailable:!images.length && /商品已下架|商品不存在/.test(document.body.innerText),
    candidates:[...document.querySelectorAll("#shop-recommend a[href], .shop-recommend a[href]")].map(a => a.href)};
}
