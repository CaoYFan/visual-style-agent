(options = {}) => {
  const text = selector => document.querySelector(selector)?.textContent.trim() || "";
  const source = img => img?.dataset.original || img?.getAttribute("src") || "";
  const images = [], skipped = [], covers = [];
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
        covers.push({url: source(item.querySelector("img")), label: colors.get(owner) || ""});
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
  const crumb = document.querySelector("#J_detail_crumbs, [aria-label='面包屑'], .breadcrumb");
  const crumbs = crumb ? [...crumb.querySelectorAll("a, [itemprop=name]")].map(el => el.textContent.trim())
    .filter(value => value && value !== "首页" && value !== text(".J_brandName") && value !== text(".pib-title-detail")) : [];
  const survey_meta = {category: crumbs.at(-1) || "", breadcrumb: crumbs, sku_names: [...new Set([...colors.values()].filter(Boolean))], merchant, campaign_name: campaign,
    campaign: location.pathname.match(/(?:detail|product)-(\d+)-/)?.[1] || "",
    main_count: ordered.filter(row => row.role === "main").length, video_count: covers.length, covers};
  // Preserve only selector-bearing product DOM. Never serialize the page, account header or scripts.
  if (options?.survey) {
    const rules = ["#J_detail_crumbs", "[aria-label=面包屑]", ".breadcrumb", ".pib-title-detail", ".J_brandName", ".J-merchant-name", ".merchant-name",
      ".J-shop-name", ".J-campaign-name", ".J-special-name", ".special-name", "a.J-colorItem", ".color-name",
      "#J-img-content", "[data-vip-gallery]", ".J-picSlider-items", ".small-image-play-icon",
      ".J-mer-smallImg", ".J-mer-bigImgZoom", ".slide-mid-pic", ".zoomWrapperImage", ".zoomWrapperImage img",
      ".color-pic-wrapper", ".color-pic-wrapper img", "img.img-detail-images"];
    const selector = rules.join(",");
    const draft = document.implementation.createHTMLDocument("");
    const clones = new Map();
    for (const node of document.querySelectorAll(selector)) {
      const copy = draft.createElement(node.matches("img") ? "img" : node.matches("a") ? "a" : "div");
      for (const rule of rules.filter(rule => rule.startsWith(".") && !rule.includes(" "))) {
        if (node.matches(rule)) copy.classList.add(rule.slice(1));
      }
      if (node.matches("a.J-colorItem")) {
        copy.classList.add("J-colorItem");
        if (node.matches(".color-selected,[aria-selected=true]")) copy.classList.add("color-selected");
        if (/^J-colorItem-\d+$/.test(node.id)) copy.id = node.id;
        copy.title = colors.get(node.id.replace("J-colorItem-", "")) || "";
      }
      if (node.matches("#J-img-content,#J_detail_crumbs")) copy.id = node.id;
      if (node.matches("[data-vip-gallery]")) copy.dataset.vipGallery = "";
      if (/^\d+$/.test(node.dataset.productId || "")) copy.dataset.productId = node.dataset.productId;
      if (node.matches("img")) {
        if (node.matches("img.img-detail-images")) copy.classList.add("img-detail-images");
        const raw = source(node);
        if (raw) {
          const url = new URL(raw, location.href);
          if (url.protocol === "https:" && options.hosts.some(host => url.hostname === host || url.hostname.endsWith("."+host)))
            copy.setAttribute("src", url.origin + url.pathname);
        }
      } else if (node.matches(".pib-title-detail,.J_brandName,.J-merchant-name,.merchant-name,.J-shop-name,.J-campaign-name,.J-special-name,.special-name,.color-name")) {
        copy.textContent = node.textContent.trim();
      }
      if (node === crumb) copy.id = "J_detail_crumbs";
      if (node === crumb) for (const label of crumbs) {
        const part = draft.createElement("a"); part.textContent = label; copy.append(part);
      }
      const parent = node.parentElement?.closest(selector);
      (clones.get(parent) || draft.body).append(copy);
      clones.set(node, copy);
    }
    survey_meta.fixture_html = "<!doctype html><meta charset=utf-8>" + draft.body.innerHTML;
  }
  return {title: text(".pib-title-detail"), brand: text(".J_brandName"), shop: merchant || campaign,
    shop_source: merchant ? "merchant_name" : campaign ? "campaign_name" : "", category: survey_meta.category, properties: {},
    survey_meta, unavailable, skipped, images: ordered, group_error: grouped ? "" : "无法核对种子颜色对应的主图组",
    candidates: Array.from(document.querySelectorAll(".J_recommend_brandStore a[href]"), a => a.href)};
}
