() => {
  const text = selector => document.querySelector(selector)?.textContent.trim() || "";
  const source = img => img?.dataset.original || img?.getAttribute("src") || "";
  const images = [], skipped = [];
  const zooms = Array.from(document.querySelectorAll(".J-mer-bigImgZoom"), panel =>
    [source(panel.querySelector(".slide-mid-pic")), source(panel.querySelector(".zoomWrapperImage img"))]);
  for (const item of document.querySelectorAll(".J-picSlider-items")) {
    if (item.querySelector(".small-image-play-icon,video")) {
      skipped.push("video_cover");
      continue;
    }
    const url = source(item.querySelector(".J-mer-smallImg"));
    const full = zooms.find(([preview]) => preview && preview === url)?.[1];
    if (url) images.push({url, download_url: full || url, role: "main", order_evidence: "dom_order"});
  }
  for (const [selector, role] of [[".color-pic-wrapper img","sku"], ["img.img-detail-images","detail"]]) {
    for (const img of document.querySelectorAll(selector)) {
      const url = source(img);
      if (url) images.push({url, role, label: img.alt || img.closest("[title]")?.title || "",
                            sku_id: img.closest("[data-sku-id]")?.getAttribute("data-sku-id"), order_evidence: "dom_order"});
    }
  }
  const brand = text(".J_brandName");
  const shop = document.querySelector("a.J_brandName");
  return {title: text(".pib-title-detail"), brand, shop: brand, shop_url: shop?.href || "",
    category: "", properties: {}, skipped, images,
    unavailable: !images.some(item => item.role === "main") && /商品已下架|档期已结束|专场已结束/.test(document.body.innerText),
    candidates: Array.from(document.querySelectorAll(".J_recommend_brandStore a[href]"), a => a.href)};
}
