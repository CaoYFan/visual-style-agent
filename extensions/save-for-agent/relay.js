// 扩展隔离环境：收集页面旁听到的详情接口响应，等弹窗来取。数据只留在本标签页内存里。
const captured = [];
document.addEventListener('vsa-save-capture', event => {
  const text = event.detail;
  if (typeof text === 'string' && !captured.includes(text) && captured.length < 20) captured.push(text);
});
chrome.runtime.onMessage.addListener((message, _sender, reply) => {
  if (message?.type === 'vsa-get-responses') reply({responses: captured});
});
