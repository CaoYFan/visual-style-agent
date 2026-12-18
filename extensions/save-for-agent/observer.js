// 在页面环境里旁听详情接口 mtop.taobao.pcdetail.data.get 的响应（fetch、XHR、JSONP）。
// 只复制页面自己已经收到的响应文本，不发起、不修改、不重放任何请求。
(() => {
  const API = 'mtop.taobao.pcdetail.data.get';
  const LIMIT = 4_000_000;
  const emit = text => {
    if (typeof text === 'string' && text.length <= LIMIT) {
      document.dispatchEvent(new CustomEvent('vsa-save-capture', {detail: text}));
    }
  };
  const matches = url => typeof url === 'string' && url.includes(API);

  const nativeFetch = window.fetch;
  window.fetch = function (input, init) {
    const promise = nativeFetch.apply(this, arguments);
    const url = typeof input === 'string' ? input : input?.url;
    if (matches(url)) {
      promise.then(res => res.clone().text().then(emit)).catch(() => {});
    }
    return promise;
  };

  const nativeOpen = XMLHttpRequest.prototype.open;
  XMLHttpRequest.prototype.open = function (method, url) {
    if (matches(String(url))) {
      this.addEventListener('load', () => {
        try { emit(this.responseType === '' || this.responseType === 'text' ? this.responseText : JSON.stringify(this.response)); } catch {}
      });
    }
    return nativeOpen.apply(this, arguments);
  };

  // JSONP：脚本插入页面时，包一层页面已经定义好的回调，把收到的数据复制一份。
  const wrapJsonp = script => {
    if (!matches(script.src)) return;
    let name;
    try { name = new URL(script.src, location.href).searchParams.get('callback'); } catch { return; }
    if (!name || typeof window[name] !== 'function' || window[name].__vsa) return;
    const original = window[name];
    const wrapped = function (data) {
      try { emit(JSON.stringify(data)); } catch {}
      return original.apply(this, arguments);
    };
    wrapped.__vsa = true;
    window[name] = wrapped;
  };
  new MutationObserver(records => {
    for (const record of records) {
      for (const node of record.addedNodes) {
        if (node.tagName === 'SCRIPT' && node.src) wrapJsonp(node);
      }
    }
  }).observe(document, {childList: true, subtree: true});
})();
