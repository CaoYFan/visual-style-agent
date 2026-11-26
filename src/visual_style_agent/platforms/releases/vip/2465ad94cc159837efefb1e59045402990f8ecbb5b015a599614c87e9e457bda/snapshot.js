() => {
  const text = selector => document.querySelector(selector)?.textContent.trim() || "";
  const source = img => img?.dataset.original || img?.getAttribute("src") || "";
  const images = [], skipped = [];
  const colors = new Map();
  const selected = new Set();
  for (const option of document.querySelectorAll("a.J-colorItem")) {
    const id = option.id.match(/^J-colorItem-(\d+)$/)?.[1];
    if (!id) continue;
    const label = option.title || option.querySelector(".color-name")?.textContent.trim() ||
      option.querySelector("img")?.alt || option.textContent.trim();
    colors.set(id, label);
    if (option.matches(".color-selected,[aria-selected=true]")) selected.add(id);
  }
  const urlId = location.pathname.match(/\/(?:detail|product)-\d+-(\d+)\.html$/)?.[1];
  const seed = urlId || [...selected][0];
  const panels = [...document.querySelectorAll("#J-img-content,[data-vip-gallery]")];
  let ambiguous = !seed || selected.size > 1 || (selected.size && !selected.has(seed));
  let seedPanels = 0;
  for (const panel of panels) {
    const owner = panel.dataset.productId || (panels.length === 1 && colors.has(seed) ? seed : "");
    if (!owner || (owner !== seed && !colors.get(owner))) {
      ambiguous = true;
      continue;
    }
    if (owner === seed) seedPanels++;
    const zooms = [...document.querySelectorAll(".J-mer-bigImgZoom")].filter(zoom => {
      const group = zoom.closest("[data-product-id]");
      return group ? group.dataset.productId === owner : panels.length === 1;
    }).map(zoom => [source(zoom.querySelector(".slide-mid-pic")), source(zoom.querySelector(".zoomWrapperImage img"))]);
    for (const item of panel.querySelectorAll(".J-picSlider-items")) {
      if (item.querySelector(".small-image-play-icon,video")) {
        skipped.push("video_cover");
        continue;
      }
      const url = source(item.querySelector(".J-mer-smallImg"));
      const full = zooms.find(([preview]) => preview && preview === url)?.[1];
      if (url) images.push({url, download_url: full || url, role: owner === seed ? "main" : "sku",
        label: colors.get(owner) || "", order_evidence: "dom_order"});
    }
  }
  const grouped = !ambiguous && seedPanels === 1;
  const ordered = grouped ? [...images.filter(r => r.role === "main"), ...images.filter(r => r.role === "sku")] : [];
  for (const [selector, role] of [[".color-pic-wrapper img","sku"], ["img.img-detail-images","detail"]]) {
    for (const img of document.querySelectorAll(selector)) {
      const url = source(img);
      const option = img.closest("a.J-colorItem");
      if (url) ordered.push({url, role, label: colors.get(option?.id.replace(/^J-colorItem-/,"")) ||
        img.alt || img.closest("[title]")?.title || "", sku_id: img.closest("[data-sku-id]")?.dataset.skuId,
        order_evidence: "dom_order"});
    }
  }
  const merchant = text(".J-merchant-name, .merchant-name, .J-shop-name");
  const campaign = text(".J-campaign-name, .J-special-name, .special-name");
  const unavailable = !document.querySelector(".J-mer-smallImg") && /商品已下架|档期已结束|专场已结束/.test(document.body.innerText);
  return {title: text(".pib-title-detail"), brand: text(".J_brandName"), shop: merchant || campaign,
    shop_source: merchant ? "merchant_name" : campaign ? "campaign_name" : "", category: "", properties: {},
    unavailable, skipped, images: ordered, group_error: grouped ? "" : "无法核对种子颜色对应的主图组",
    candidates: Array.from(document.querySelectorAll(".J_recommend_brandStore a[href]"), a => a.href)};
}
