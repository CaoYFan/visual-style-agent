# 保存给 Agent（Chrome 扩展）

把当前天猫页面一键另存为单个 `.mhtml` 文件，供 `./agent saved-page` 离线解析。效果等同于右键「另存为 → 网页，单个文件」，只是省去选格式和起文件名。

## 安装

1. Chrome 打开 `chrome://extensions`，打开右上角「开发者模式」。
2. 点「加载已解压的扩展程序」，选择本目录 `extensions/save-for-agent`。
3. 把「保存给 Agent」固定到工具栏。

## 使用

1. 用日常的 Chrome 打开天猫商品页（或店铺目录页），等加载完，**滚动到页面最底部**，确认详情图都显示出来。
2. 点工具栏的「保存给 Agent」→「保存当前页面」。弹窗显示「已保存」前不要关闭它。
3. 文件在「下载/保存给Agent/」里：
   - 商品页：`tmall-item-<商品ID>-<时间>.mhtml`
   - 其他天猫页面：`tmall-page-<域名>-<时间>.mhtml`
4. 检查：`./agent saved-page 下载/保存给Agent/tmall-item-….mhtml`。同目录有同名 `.responses.json` 时会自动一起读取。

弹窗会提示「页面还没滚到底」或「还有 N 张图片未加载」，看到提示就先滚到底再存一次。

## 可选：同时记录详情接口数据

默认关闭。勾选「同时记录详情接口数据」后（Chrome 会请求 `detail.tmall.com` 的访问权限），刷新商品页再保存，会多导出一个 `.responses.json`，内容是页面自己收到的 `mtop.taobao.pcdetail.data.get` 响应文本，用于补充品牌、类目等字段。取消勾选即撤销脚本和权限。

开启后扩展会在商品页里挂一个旁听脚本（包装页面的 fetch、XHR 和 JSONP 回调来复制响应）。它不发起、不修改任何请求，但页面脚本理论上能察觉函数被包装过。保存件本身已经能解析出标题、属性和图片，接口数据只是补充，所以对封号风险敏感时保持关闭即可。

## 它不会做什么

- 不发起任何网络请求，不读取 Cookie，不使用 `chrome.debugger`、`webRequest`，不开远程调试端口。
- 只在你点击按钮时读取当前标签页（`activeTab`），不在后台运行。
- 文件只写到本机下载目录，不上传。

`tests/test_saved_pages.py::test_save_extension_stays_read_only` 会检查权限清单和以上限制。
