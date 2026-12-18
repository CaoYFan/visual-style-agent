# 可配置适配契约

## 固定边界

第四阶段选型、URL/模型 ID/凭据准备与开发顺序见 [真实接入方案](integration-v4.md)。准备文件不是 AgentConfig；供应商未选定前不填虚构工厂路径，也不将离线预检视为真实服务通过。运行配置中的 options 会持久保存，token 应由适配器从环境变量读取。

业务节点只通过 `PiRuntime.run()` 调用模型。Node 使用真正的 pi Agent Core；mock 只替换 StreamFn 的响应与图像工具后端。平台采集和无模型处理直接用 Python 工具。审核批准接口不暴露为 pi 工具。

包中包含规则、配方、参考图及五轮证据；执行时从 `.skill` ZIP 校验文件清单和哈希，重新构建 pi 上下文，不把学习节点的私有状态注入生成。短期图片 URL 不固化在包中。

## 平台接口

配置 `platform_adapter="your_package:PlatformFactory"`，工厂接收配置字典（含 `seed_url` 和 `asset_directory`），返回符合 `PlatformAdapter` 的实例：

```python
class Platform:
    def discover(self, seed: dict) -> list[dict]:
        # 每项：id、brand、category、series。
        # 独立规范商品 ID；同款变体共享商品身份。
        ...

    def collect(self, product_id: str) -> dict:
        # product_id == "seed" 时解析 seed_url。
        # 返回 Product：id、brand、category、series、source_url、
        # asset（已下载的可读本地图）、sha256、is_mock=False。
        ...
```

缺失商品抛 `ProductUnavailable`，允许预算内替换；登录/账号风控抛 `NeedsInput("login", ...)`，必须暂停。内置天猫适配的离线实现见下方；其他真实适配器需按平台处理浏览器、账号、限额、翻页及原图，不承诺任意页面均可采集。

### 天猫 Playwright/Chromium/CDP 适配

工厂仍为 `visual_style_agent.tmall:TmallPlatform`。默认 source_mode=browser，直接使用 Playwright Python 控制已安装的 Chrome（Chromium 引擎）；生产采集不再调用 OpenCLI。支持本机 cdp_url，例如 http://127.0.0.1:9222；CDP 仅创建/关闭本次标签页，退出时断开连接，不关闭用户已有浏览器。自行启动使用 Playwright 原生协议。Chrome 默认个人 profile 不作为自动化 profile 打开或复制；CDP 浏览器需由用户以独立 user-data-dir 启动。[Playwright 后端](https://playwright.dev/python/docs/api/class-browsertype)、[Chrome 调试端口规则](https://developer.chrome.com/blog/remote-debugging-port)。

platform_options 使用稳定 account_id；session_directory 由 Tools/LinkWorker 注入数据目录，profile_directory 可指定本机专用 profile 的绝对路径，便于 CLI 和队列共用。headless 默认为 false；browser_timeout_seconds 默认 25，允许 5～45。浏览器等待账号栏、商品参数就绪，不使用固定 4 秒命令超时，也不等待永远空闲的广告网络。天猫链接校验子进程上限为 70 秒、租约 90 秒，通用链接仍为 6 秒；提交立即返回 validating，排队时间另计。

读取商品正常加载的受支持详情响应，再结合真实 DOM：核对商品 ID、品牌参数、标题/填充物与品类、主图/相册，采集时滚动至图文详情读取懒加载媒体。支持普通参数行和“值在前、名称在后”的重点参数卡片；不依赖页面提供 JSON-LD，旧 JSON-LD 和授权快照仍可使用。当前真实核验品类为羽绒服，品类依据为商品标题与填充物，未冒称取得官方类目 ID；其他页面/品类缺证据时停在 needs_evidence。不会从店铺名猜品牌。discover 在登记候选不足时自动从种子页面的真实店铺入口发现，限定同店铺、同品牌、同品类；最多 3 个目录页/20 个候选，逐商品读取证据，不用店铺标题代替商品品牌。已有显式候选和授权快照保持兼容。

详情支持普通 descV8 图片与实际观察到的 `.descV8-richtext` 下 richImg 模板；优先读取 data-ks-lazyload/data-src/data-original 中的真实图片地址，不依赖当前 src 已完成滚动加载。忽略富文本锚点，剔除已确认的加载占位图；共用“价格说明”图保留为 notice，不能作为商品详情就绪证据。只剩说明/占位图或仍有未解析详情时必须 partial/needs_evidence，历史误报 complete 的相同回执也会重新核验。description_candidates 仅记录商品描述中的公开图片 URL/类名用于诊断，不导出账号或完整 HTML。

图片优先复用本次浏览器已正常加载的、与实际商品 DOM 来源 URL 一致的阿里 CDN 图片响应，内存缓存上限 100MB；不读取第三方、非图片、异常状态或超限响应作为素材。缺失图片才使用无平台 Cookie 的独立 Playwright request context，按默认 1.5～4 秒随机间隔串行补下载；重定向逐次重新核验 HTTPS/域名并计入操作预算。不使用任意 URL 的私网校验豁免；public_http 兼容路径仍保留原有 DNS/IP 校验。保存原始字节与规范 PNG，核验类型、尺寸、双哈希、角色与来源；max_images 默认 20、允许 1～120，单图 25MB、每商品原始素材累计 100MB。相册和主图在可确认文件扩展名时去掉 CDN 缩略后缀，保留来源 URL 与实际下载 URL，原图返回 404/410 时回退到已观察的 URL。普通单图失败记录 missing_media；主动补下载遇 401/403/429 则保守暂停账号，不继续批量尝试。

每张图片落盘后更新 `.source.json`，包含商品/变体/参数、页面哈希、原始与 PNG 哈希、gallery、missing_media、missing_modules、truncated_media、cached_media、transfer_stats 和 collection_status。transfer_stats 区分浏览器已加载响应复用与额外 CDN 请求；cached_media 是本地已验证文件复用，不能混为一次新的网络下载。预算中断保留 paused 清单；下次复核路径边界与双哈希后复用已采图片。数量截断、缺失、详情未就绪或 DOM 达到 80 图片提取边界明确为 partial，不能当成 complete。当前下游 Product.asset 仍为主图，完整相册/详情在来源清单中；未把多图采集等同于模型已分析全部图片。

### 同店铺参考自动发现

自动发现由 TmallDiscovery 实现。先从种子商品的实际店铺链接进入目录，记录服务端正常跳转所建立的店铺域名关联；候选仍要在各自商品页核验店铺归属、品牌与品类。URL/广告/SKU 变体按规范商品 ID 合并，货号重复或已采主图哈希重复均排除；页面未提供货号时不拒绝，改用“店铺名+店铺域名+商品名称”作为去重与重启核对键（记录 article_number_source=not_provided_by_page），不足规定数量则保存原因并进入 needs_evidence，不凑数。

生产 discover 与独立采集入口共用候选采集/哈希验证：先核验素材，再占用参考名额，避免不同 ID 的重复主图在后续选择时才被剔除。采集范围仍由 platform_options 决定，已验证且清单完整的素材可在后续发现轮次直接复用。

目录来源、候选、核验与排除原因、已选商品和图片保存在该 Run 资产目录的 .discovery 清单，绑定种子/品牌/品类/种子哈希及采集范围。后续轮次、重启和 collect(id) 可复用已核实记录与授权 URL；缓存图片重新验证原始与 PNG 哈希。预算/验证中断保留进度；数据集与 profile/账号有独立跨进程锁，不能并发改写同一发现清单。输入范围变更需新 Run/输出目录。

platform_options 支持 automatic_discovery（默认 true）、discovery_count、discovery_pages（1～3）；生产 Tools 将 discovery_count 绑定 AgentConfig.reference_count。当前以真实店铺第一页完成了五个参考验证；分页实现有边界和离线覆盖，不宣称任意店铺模板均支持。

platform-reference-collect 是不运行模型的独立验收入口。默认 media_scope=main、max_images=1：每商品只下载主图，清单明确 unrequested_modules/excluded_by_scope；complete 仅表示声明范围已完成，不表示参考商品全量相册/详情已下载。media_scope=full 保留完整图片采集路径与限额。CLI 和六商品真实结果见 README/实施清单。

已有主图集合升级为全量时，使用 `--references-from /原集合/reference-set.json --media-scope full --max-images 60`，输出必须换到新目录。固定原六个规范商品及其货号、店铺范围，不重新搜索或换款；验证原始主图/身份清单后冻结输入摘要，进度写入 reference-set-progress.json。每个完成商品复核素材与店铺证据后跳过页面，部分商品逐图续采；原回执缺店铺证据则重新读页面核对并复用素材。全部商品在声明范围内 complete 才写最终 reference-set.json；重验失败时移除旧的最终回执，避免把历史成功当作当前结果。输入/范围变更需要新输出目录。

### 登录态持久化与失效恢复

Cookie/LocalStorage 只存本机专用 profile 和私有 session-state.json，目录 0700、快照 0600，已加入忽略规则；不写入业务数据库、skill、API 结果或验证报告。正常采集前只补回缺失且尚未过期的 Cookie/LocalStorage，不覆盖浏览器中已有的更新状态；页面确认登录后、采集结束或正常本地中断后，保存服务端更新的状态，风控暂停不会被结束保存覆盖。profile 绑定稳定 account_id，不能改账号引用来清零保护；仅处理淘宝/天猫域。状态查询增加 verification_required（上次核验超过 6 小时或未登录）、next_navigation_at 和 navigation_pause_kind，不返回 Cookie 值；历史 authenticated 不代表今天已实测，一条 Cookie 的最早到期时间也不等于整个账号会话到期。[认证状态说明](https://playwright.dev/python/docs/auth)。

不能保证 Cookie 永不过期，也不会修改服务端到期时间或在无人使用时持续刷新保活。登录跳转、验证码、平台主文档/业务响应 401/403/429 或会话失效信号会在账号级持久暂停，其他 profile 同样不能继续；忽略不属于本次控制页面的响应及无关 CDN 资源，主动素材下载被拒绝则保守暂停。导航栏还未渲染则为 platform_timeout，保留原登录态，避免误判失效。platform-login 由用户完成登录/验证并复核，成功后更新快照；队列账号暂停仍需显式 queue-unblock，再重试校验或 resume。不会自动反复刷新登录/风控页面。

访问限制与登录失效分开记录：401、SESSION_EXPIRED/NEED_LOGIN及登录页使用login；匹配当前商品ID的pcIdentityRisk/pcResistDetail、403/429、明确的受限路径或页面提示使用 platform_restricted，对应会话状态 access_restricted。USER_VALIDATE/RGV587 和验证 URL 结合可见验证码判断，只有已确认的挑战才进入人工验证；单独的接口或 URL 提示会暂停。可识别的处罚提示记录脱敏短语及北京时间的预计解除时间。到点后仍须人工核验。同账号在链接校验和浏览器启动前被阻断，无自动到期重试。已受限时后续登录错误不能降级限制；platform-login必须使用原受限商品链接，同时核验认证、无风险信号、真实参数/品牌/品类和详情图，不能用首页或已登录头部解除暂停。成功写入访问核验回执后才能queue-unblock；随后仍须显式重试原链接或resume。工作台限制期间不显示直接重试入口，恢复操作仍通过本机CLI完成。

全量浏览器采集等待后只取得主图/相册、没有可用商品详情图时，在补下载或进入下一候选前以 `platform_detail_missing` 暂停账号（这不等同于平台已确认限制）。保留已完成商品和目录/候选检查点，不把异常商品淘汰。使用同一数据目录、账号及 `platform-session` 报告的 `verification_url` 手动运行 `platform-login` 核验原商品；队列任务核验成功后仍须 `queue-unblock`，然后显式恢复暂停的任务。普通链接校验仍沿用身份核验。

同一台机器上，真实验收与正式采集使用同一个 `account_id`，并将验收配置的 `platform_options.session_directory` 指向正式队列数据目录下的 `platform-sessions`。验收报告输出目录和专用 `profile_directory` 不承担账号状态；账号根目录下共享访问暂停和导航/CDN 额度，固定批次休息仍由账号级共享账本管理。迁移旧账号目录时保留受限状态，采集检查点留在原数据集，不通过切换目录恢复访问。

完整天猫浏览器采集失败后，原任务会占住该账号的采集队列，账号核验成功不会自动启动采集。核验对同一原商品页做有时限的只读等待；如果页面证据不足，记录缺项而不更改账号暂停，只有身份、真实类目证据、商品参数及详情图齐全且无风险信号时才更新核验回执。手动核验后刷新工作台，或使用 `queue-collection-recovery <任务ID> retry` 明确授权优先续采。先验证原检查点；无效时不会从头采。此时可显式使用 `restart`，在同任务 ID 的独立目录重新采集，或使用 `skip` 结束原任务并允许同账号继续排队。若再次受限，仍要重新核验和授权。持有原任务时直接 `queue-unblock` 不会放行后面的任务。

如果不再续采原任务，使用工作台「仅取消任务（不解锁账号）」或 `cancel <任务ID>`。取消仅结束任务并保留检查点；不清除账号暂停，不启动后续任务。后续仍需核验原受限商品，再单独执行 `queue-unblock account:<账号>`。核验类目可取自当前商品的明确参数、绑定同一商品 ID 的 JSON-LD 或页面已收到的同商品类目 ID；不按标题猜类目，不主动补发详情接口请求。仍需通过原链接、登录、商品参数、详情图和访问限制检查。

队列外的历史验收目录仅在手动执行 `queue-import-collection <验收目录> --config <已授权配置>` 时注册。目录需要中断的 references 报告和可核验的检查点；注册保留报告中的原任务 ID，不会启动浏览器。随后使用同样的人工授权流程。历史恢复只继续采集，不启动学习或生图；在 `queue-run <任务ID>` 查看采集回执。

新建 v2 天猫浏览器生产任务和采集验收使用 `discovery_entry=seed_click`：如果共享会话仍在种子商品页，直接在当前页点击已核实的店铺入口，否则先打开种子页；店铺目录续页复用断点。候选读取顺序（`discovery_rank=verified_sales`）为：同口径销量从高到低，其次店铺榜单标记（“榜单第N名”/卡片开头“TOP N”）从小到大，其余随机；每款只读一次，顺序随目录冻结。仍然逐款核验同店、品牌与商品证据。旧入口可用核验过的捕获和素材哈希直接跳转已记录的店铺，不套用新任务设置。页面图片读取上限为 200 张（含重复）。正式任务每款最多保留 60 张验图、去重后的商品图，主动超限另行记录；通用 `--max-images` 调试默认值不变（`platform-reference-collect` 为 1，其他同类命令为 20）。

账号与 profile 使用跨进程锁。每 3 次导航尝试（含点击换页）后，从该次导航结束开始休息，默认 180 秒，可用 `platform_options.pacing.batch_rest_seconds` 配置为 180～900 秒。批次计数和截止时间按账号保存在 `~/.visual-style-agent/navigation-batches`，跨任务、数据目录及 profile 生效。第 3 次导航异常终止后，下次启动从当时起完成已登记的休息，较短配置不会缩短已登记的时间。共享采集默认在 45～60 秒间抽样，显式配置的换页区间上下限均须达到 45 秒，采用旧短间隔的配置需要更新。降速至少 60 秒，独立冷却和额度同时生效。采集导航额度沿用每 10 分钟 30 次、每小时 60 次，改用滚动窗口。另外每个账号每天（北京时间日历日）最多打开 150 个页面（`pacing.navigation_per_day`，只能调低），0:00～7:00 不打开页面（`pacing.quiet_end_hour`，默认 7，只能延后到 12）；计数存于账号的 `activity.json`（`day_navigations`）。碰到这两条时不启动浏览器、不在进程里等待，而是以 `platform_budget` 退出并带 `retry_at`（当天或次日 7:00），调度器与链接校验在 36 小时内的 `retry_at` 到点自动续跑。人工登录与人工验证不受限制、不计数。升级时旧桶保留到原到期时间，新操作记录真实时间。共享账号的 worker 和 CLI 应使用同一代码版本。CDN 补下载默认每 10 分钟最多 360 次、抽样间隔 1.5～4 秒、最多 2 个在途，网络下载仍为串行。缓存命中不计入补下载额度。详见[生产学习](production-learning.md)。

真实访问仍需 VSA_TMALL_LIVE_ENABLED=1；不需要也不会开启 VSA_RELAY_LIVE_ENABLED。仅采集的 CLI 见 README。离线授权快照继续配置 capture_manifest，路径相对 manifest，拒绝越界；测试的合成 custom 标识不代表真实来源。

## 模型 StreamFn

已内置 [Relay Station 对话补全适配](relay-station.md)，按用户指定中转文档实现并完成离线协议测试；默认禁止真实调用。运行配置的 provider_options 会传给 createStream 并参与阶段输入哈希，空配置兼容旧缓存身份；凭据只能由适配器从环境变量读取。

配置 `execution="custom"`、绝对路径 `provider_module`、实际 `model_id` 和数据策略。ESM 模块导出：

```javascript
export async function createStream({ task, payload, model_id, response_schema, image_resources, provider_options, allow_remote_assets }) {
  return async function streamFn(model, context, options) {
    // 使用已注册的模型服务，返回 pi 兼容 AssistantMessageEventStream。
    // 使用 options.signal 传播取消，返回结构化 JSON 终态。
    // provider 错误通过 error 事件结束，不能在模块初始化时调用模型。
  };
}
```

返回的 StreamFn 被预算握手层包装，每次请求先持久化授权。适配模块是用户信任的代码，不能在工厂、工具或摘要中隐藏独立模型循环。任何真实网络模型调用、摘要、回退和重试都必须经过相同计数层；尚未配置 token/费用实现时不能宣称有金额精确封顶。

中转适配可在 assistant 终态附加 relay_usage，Python 对字段/范围再次校验并保存 provider_usage 回执。金额保留原始十进制字符串与 billing_unit，不以模型请求计数或 pi 的未定价 cost 占位替代账单；CLI 和 API 提供回执列表。未收到的用量继续视为未知。其他 provider 未返回此扩展时沿用原行为。

模型需根据 `task` 输出 `domain.py` 对应 Schema。读取上下文工具固定为 `inspect_context`；生成阶段才有 `image_generate`。图像工具参数来自已校验、不可被模型扩大数量的阶段 payload。

V4 增加 analyze_target 任务，并将 response_schema 交给工厂和 pi 系统提示词。observe、analyze_target、plan、evaluate 的首条用户消息实际携带经过源哈希验证的 JPEG 预览（最长边 1024），顺序由 image_resources 的 role/source_sha256 标识；plan 返工还含 previous_output。StreamFn 必须保留 context 中的 image 内容并传给视觉服务，不能只读取 payload 里的路径。模型输出要使用当前 Schema：Style 明确 missing_dimensions/missing_layers；Comparison 对每条规则分别归入 supported/conflicts/unresolved；Evaluation 可包含 findings，error/hard_failure 强制失败。mock 模式禁止加载自定义 provider。

## 图片后端

配置 `image_adapter="your_package:ImageFactory"`，工厂接收 `image_options`，返回：

```python
class Images:
    def generate(self, payload: dict, directory: Path) -> dict:
        # payload 含 plan、loaded_hash、target、reference_images、mode、brief。
        # reference_images 是从已验证包中解出的本地参考图（id、path、sha256）。
        # directory 是该操作的输出目录。
        # 调用你选择的真实编辑/生成服务；结果保存于 directory 内。
        # 返回 {"outputs": [{"path": ..., "sha256": ..., "is_mock": False}],
        #       "is_mock": False}。
        ...
```

该方法只由 pi 的 `image_generate` 工具回调执行。账本在外部请求前登记 running，结果持久后登记 succeeded；running 但无结果的真实请求停止等待核对。供应商是否支持 operation_id 幂等查询必须单独确认，不能从本地 ID 推定。

V4 的输出固定为符合计划尺寸、数量的 PNG，输出路径必须位于该次操作 directory 内且不得重复；每项 is_mock 必须和顶层及执行模式一致。模型终态必须与工具结果完全一致，缓存恢复再次校验。payload 增加 target_asset（path、sha256）。图片工具执行前核验加载回执、目标与参考哈希。

推荐实现以下可选扩展以支持恢复和合作取消；旧的二参数 generate 仍可接入，但不支持即时中断：

```python
def generate(self, payload, directory, *, context):
    context.check_cancel()
    # context.operation_id 作为供应商幂等键。
    external_id = submit_to_provider(payload, idempotency_key=context.operation_id)
    context.record_external_id(external_id)  # 收到后立即持久化
    # 轮询中检查 context.check_cancel()；已提交操作仍需对账。
    return download_result(external_id, directory)

def query(self, operation, directory):
    # operation 含 operation_id、external_id（若已取得）、payload、input_hash。
    # 未取得 external_id 时可用幂等键查询；禁止在 query 中重新提交。
    # 返回 running、failed，或 succeeded + 完整 result。
    return {"status": "succeeded", "result": downloaded_result}
```

生成调用抛异常且没有持久结果时进入 uncertain_external。CLI reconcile 查询结果；running 不授权重提，failed 只有显式 retry-failed 才创建新操作 ID，保留旧账本与用量；succeeded 校验后继续。适配器无查询能力时，可通过带当前 operation_id 和核对说明的人工结果清单对账。取消任务也可对账，但不重启制作。

### Seedream 异步后端（离线已测）

工厂 `visual_style_agent.relay_images:RelayImages`，model_id 固定为 doubao-seedream-5-0-pro；image_options 可配置 base_url（仅已核对的中转地址）、poll_interval_seconds（默认 2）、pending_timeout_seconds（默认 300）。allow_remote_assets 由顶层 AgentConfig 注入，不能靠 image_options 绕过。真实调用需要环境门槛和 Key，见 [接入记录](relay-station.md)。

提交固定目标图优先、随后冻结参考图，1～10 张，不静默截断；每张核验哈希/格式/大小。一次提交只出一张 PNG，精确宽高不符即等待对账，不缩放伪造回执。上传映射、external_id 与进度持久保存；context.record_state 保存脱敏可展示状态。受理后抛 image_pending，让出 worker slot、品牌/模型/账号租约；队列持久安排 poll_image，每次只 GET 该任务，无睡眠轮询或新的付费提交。二参数旧后端继续保持原行为。

queued/in_progress/storing 继续等待，completed 下载验收后恢复图流程，failed 必须显式授权新尝试。查询 429/5xx 有界退避；认证/格式/未知 ID/下载异常等待人工。默认 300 秒到期停止自动查询，保留 ID，reconcile 可再只读查询。丢失提交响应且无 ID 时禁止自动重提；已保存 ID 的异常退出可恢复查询。取消停止本地调度，未实现远端撤销，取消后对账不会恢复制作。

补充参考通过 references 命令保存；平台工厂的配置还包含 supplied_candidates。工厂需要能够将规范 ID 映射到对应 source_url，采集结果仍由业务层核对品牌与品类。普通 resume 不刷新已冻结候选计划。

`model_location="remote"` 时必须显式 `allow_remote_assets=true`。本地模式不等于已隔离任意插件的网络能力；适配器本身属于受信任代码。

## 通知和确认

当前本地 outbox 把消息写入 notifications 目录，终端输出明确待确认状态；mock-fail 可注入投递失败。飞书 CLI 与真实系统弹窗尚未接入。

## 批量执行与身份边界

第二阶段批量输入支持显式 brand（namespace/id/name）、product_id、category、series、substyle；证据标为 user_declared，mock 编码链接标为 mock_fixture。第三阶段通用 JSON-LD、第四阶段天猫专用证据策略用于页面身份，不根据域名猜品牌；真实平台字段仍待联调。未来模型辅助仍必须进入有 Batch/Item 归属与预算的 pi 阶段。

队列为每个 Run 冻结 learning_scope 与 batch_inputs。平台工厂收到 scope 对应 brand/category/series、seed_url、batch_inputs 和 supplied_candidates；可由 batch_inputs 的 id/product_id/value 将本地阶段 ID 或规范商品 ID 映射到实际 URL。外层 ScopedPlatform 映射提交商品到 seed/input-ID，并核对实际品牌和品类（含显式别名）。真实适配器不能借此跳过商品身份校验。提交的本地图片直接进入资产读取，原文件先转 PNG 冻结和核验；真实图片来源不代表真实模型已调用。

platform_options.account_id 用于账号资源锁及登录暂停，需填稳定 profile 标识，不能填 Cookie/Token。普通 resume 不解除账号暂停；处理风险后显式 queue-unblock。worker 的 slot/品牌/模型/账号租约在等待/失败时释放；外部状态未知不盲重放。既有二参数图片接口与 context/query 扩展继续兼容。

后续通知适配器应发送固定审核快照，返回通道消息 ID，不直接修改任务接受状态。审核由本地 CLI 的 snapshot hash 与 scope 明确提交，真实消息回复/卡片回调需要认证并关联 review ID。通知结果不明不能重新触发生图。


映初 V3 图片工厂为 `visual_style_agent.yingchu_images:YingchuImages`，不同于 Relay `/v1` 的工厂。它实现异步 generate/query，以及显式原 operation_id 绑定的 recover_submission。恢复只使用原请求/幂等键/业务凭据绑定和原费用预留；已知 ID 只查，取消后不重放。allow_uploads 可在明确素材授权下借用 Relay 上传，不代表 V3 有原生上传接口。完整约定见 [V3 记录](yingchu-v3.md) 与 [API](api-v1.md)。

店铺候选目录完成后，仅在已观察到的同店候选中随机访问顺序，再稳定保留品类关键词优先；每个候选仍逐项核验品牌/品类/店铺/货号及图片去重，随机顺序不构成身份通过。新目录结果标记candidate_order=randomized_frozen，保存在发现状态和.catalog.json，恢复后不重新打乱。旧冻结目录保持原顺序；相册/详情原顺序与学习证据不重排。

目录分页与入口新增独立.catalog.json进度，绑定种子身份/素材SHA及页数/候选上限；在正常店铺入口或下一页点击之前，持久保存已读目录、候选、实际店铺来源和经白名单清理的下一页URL。遇本地冷却释放资源，恢复后仅正常打开已观察的待访问地址，不为恢复重复打开种子/已读目录页。变更范围或跨店待访问地址在启动浏览器前停止；最终候选随机顺序也持久保存，完成后读取无需再次访问平台。此机制不解除账号风控暂停，也不读取/重试受限真实账号。
