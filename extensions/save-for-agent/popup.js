// 「保存给 Agent」弹窗：只在用户点击时读取当前标签页，不发起任何网络请求。
const FOLDER = '保存给Agent';
const SCRIPT_IDS = ['vsa-detail-observer', 'vsa-detail-relay'];
const MATCHES = ['https://detail.tmall.com/item.htm*'];
const $ = id => document.getElementById(id);

function show(text, kind = '') {
  $('status').textContent = text;
  $('status').className = kind;
}

function stamp() {
  const d = new Date(), pad = n => String(n).padStart(2, '0');
  return `${d.getFullYear()}${pad(d.getMonth() + 1)}${pad(d.getDate())}-${pad(d.getHours())}${pad(d.getMinutes())}${pad(d.getSeconds())}`;
}

// 按页面类型命名：商品页带商品 ID，其他天猫页面（如店铺目录）带域名。
function baseName(url) {
  const u = new URL(url);
  const id = u.searchParams.get('id');
  if (u.hostname === 'detail.tmall.com' && /^\d+$/.test(id || '')) return `tmall-item-${id}-${stamp()}`;
  return `tmall-page-${u.hostname.replace(/[^a-z0-9.-]/gi, '_')}-${stamp()}`;
}

function supported(url) {
  try {
    const u = new URL(url);
    return u.protocol === 'https:' && /(^|\.)(tmall|taobao)\.com$/.test(u.hostname);
  } catch { return false; }
}

async function download(blob, filename) {
  const url = URL.createObjectURL(blob);
  try {
    return await chrome.downloads.download({url, filename: `${FOLDER}/${filename}`, saveAs: false, conflictAction: 'uniquify'});
  } finally {
    setTimeout(() => URL.revokeObjectURL(url), 60_000);
  }
}

// 在页面里只读地数一下还没加载出来的懒加载图片，提醒用户先滚到底。
function pageCheck() {
  const imgs = [...document.images];
  const lazy = imgs.filter(img => {
    const src = img.currentSrc || img.src || '';
    const pending = img.dataset.src || img.dataset.ksLazyload || img.getAttribute('data-lazyload');
    return (!src || src.startsWith('data:') || /\/[st]\.gif$/.test(src)) && pending;
  }).length;
  const atBottom = window.scrollY + window.innerHeight >= document.documentElement.scrollHeight - 200;
  return {lazy, atBottom, images: imgs.length};
}

async function recorded(tabId) {
  try {
    const reply = await chrome.tabs.sendMessage(tabId, {type: 'vsa-get-responses'});
    return Array.isArray(reply?.responses) ? reply.responses : [];
  } catch { return []; }
}

async function main() {
  const [tab] = await chrome.tabs.query({active: true, currentWindow: true});
  if (!tab?.url || !supported(tab.url)) {
    $('page').textContent = '当前页面不是天猫或淘宝页面，无法保存。';
    return;
  }
  const name = baseName(tab.url);
  $('page').textContent = `将保存为：${name}.mhtml`;
  $('save').disabled = false;

  const registered = await chrome.scripting.getRegisteredContentScripts({ids: SCRIPT_IDS});
  $('record').checked = registered.length === SCRIPT_IDS.length;

  $('save').addEventListener('click', async () => {
    $('save').disabled = true;
    try {
      const [{result: check}] = await chrome.scripting.executeScript({target: {tabId: tab.id}, func: pageCheck});
      const notes = [];
      if (!check.atBottom) notes.push('页面还没滚到底，详情图可能缺失。');
      if (check.lazy) notes.push(`还有 ${check.lazy} 张图片未加载。`);
      show('正在保存页面…');
      const mhtml = await chrome.pageCapture.saveAsMHTML({tabId: tab.id});
      await download(mhtml, `${name}.mhtml`);
      const responses = await recorded(tab.id);
      if (responses.length) {
        const blob = new Blob([JSON.stringify(responses)], {type: 'application/json'});
        await download(blob, `${name}.responses.json`);
      }
      const done = `已保存到「下载/${FOLDER}」。` + (responses.length ? `同时导出 ${responses.length} 条详情接口数据。` : '');
      show([done, ...notes, '用 ./agent saved-page 文件 检查是否完整。'].join('\n'), notes.length ? 'warn' : 'ok');
    } catch (error) {
      show('保存失败：' + error.message, 'error');
    } finally {
      $('save').disabled = false;
    }
  });

  $('record').addEventListener('change', async event => {
    try {
      if (event.target.checked) {
        const granted = await chrome.permissions.request({origins: ['https://detail.tmall.com/*']});
        if (!granted) { event.target.checked = false; return; }
        await chrome.scripting.registerContentScripts([
          {id: SCRIPT_IDS[0], js: ['observer.js'], matches: MATCHES, runAt: 'document_start', world: 'MAIN', persistAcrossSessions: true},
          {id: SCRIPT_IDS[1], js: ['relay.js'], matches: MATCHES, runAt: 'document_start', persistAcrossSessions: true},
        ]);
        show('已开启。请刷新商品页后再保存。', 'warn');
      } else {
        await chrome.scripting.unregisterContentScripts({ids: SCRIPT_IDS});
        await chrome.permissions.remove({origins: ['https://detail.tmall.com/*']});
        show('已关闭接口记录。');
      }
    } catch (error) {
      event.target.checked = !event.target.checked;
      show('设置失败：' + error.message, 'error');
    }
  });
}

main().catch(error => show('出错：' + error.message, 'error'));
