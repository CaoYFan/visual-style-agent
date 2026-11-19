# V4 第四阶段：真实接入方案与配置准备

2026-11-13 补充：文本 Agent 已选 GLM 5.3，用户指定映初 V3 网关并仅授权离线改造。已实现多模型路由、learning_only 和内存协议适配，详见 [当前接入记录](yingchu-v3.md)；真实 transport、已发布工具续接契约、多图证据与 token/金额硬预算仍待完成。[六商品学习方案](model-learning-v4.md) 中的 30 元提议未获批准，真实调用及素材外发继续禁用。

2026-11-12。用户已指定天猫种子商品，图片生成已选 Seedream 5.0 Pro，Qwen Image 3.0 Pro 保留备选，确认使用 Relay Station 中转；已提供 Base URL 与对话补全文档。按用户授权用 OpenCLI 在 Chrome 核对后，首轮视觉理解选定网关 ID qwen3.5-omni-plus，实际账号权限和模型效果仍待验证。视觉/图片模型仍只做离线接入；后续用户已授权天猫真实采集并完成本机登录，模型预算确认前不调用服务。第一至三阶段已完成；本文件不代表真实服务已经验收。实施进度统一记录在 [实施清单](implementation-v4.md)。

天猫采集已改为 Playwright Python＋Chromium/CDP，并通过同店自动发现、六商品相册/详情全量、断点续采与跨日会话复用测试；中转模型与异步图片后端已做离线测试，配置、协议事实、用量记录与真实验收边界见 [Relay Station 接入记录](relay-station.md)。

## 已收到的信息及本轮离线范围

天猫种子 URL 由操作者填写，例如 `https://detail.tmall.com/item.htm?id=ITEM_ID`。使用商品 item ID 识别独立参考，广告追踪参数和 skuId 不作为独立商品身份。真实商品链接与登录配置仅保存在本机。

已实现 `tmall.product_link`、输入端商品 ID 提取与页面校验门槛。仅解析 URL 的身份记录为 `tmall_url_parameter_unverified`；不会据此创建已验证品牌。通用 HTTP 探测遇到天猫空壳页、登录跳转或无法核对相同商品 ID 的结构化身份时，返回 `needs_input/tmall_session_verification_required`，显式补品牌不能跳过验证。专用 TmallPlatform 默认直接使用 Playwright/Chromium/CDP，解析受支持的正常响应与真实 DOM；保留 HTTP/JSON-LD 和授权快照兼容路径，LinkWorker 复用证据策略；缺字段等待 needs_evidence，登录/验证码暂停对应账号。尚未实现平台官方 API 或任意私有页面字段解析。

[天猫准备草稿](../config/tmall-preparation.example.json) 已填入种子 URL、Relay Station 的 Base URL、文档、协议及视觉模型 qwen3.5-omni-plus，未填入 token 或真实调用授权。选择依据及权限边界见 [模型接入记录](relay-station.md)。以用户提供的一个商品为入口，现已自动从其真实店铺补齐五个同品牌同品类参考商品，并完成六商品主图及相册/详情全量验收；发现过程限定目录页数和候选数，不进行无限全店爬取。六商品真实模型学习仍待后续验收。

## 已确认走中转：下一步只需先提供这些信息

1. 已收到中转地址 `https://relay-station.czyfwpla.cn/v1` 与用户指定文档，公开文档入口也已找到，无需重复提供。
2. 首轮视觉理解已按用户委托选定 qwen3.5-omni-plus，图片生成选 doubao-seedream-5-0-pro，qwen-image-3.0-pro 保留备选。无需用户再次选择视觉模型；当前网关文档明确列出图片/工具能力，实际 Key 权限与真实能力仍未实测。
3. 鉴权方式及 token 的环境变量就绪状态。默认准备名为 `VSA_RELAY_API_KEY`；如服务拆分不同密钥，分别填写 vision/images.api_key_env。实际值只保存在本机，不贴对话。
4. 图片上传/提交/查询协议已从中转公开文档整理；无需用户手工抄接口。实际账号模型权限与视觉/工具能力仍需在真实联调时核对。

已先用离线请求/响应 fixture 实现中转对话补全协议，调用仍经 pi 预算授权，并默认禁止联网。Seedream 异步后端现已实现，提交仍经 image_generate 与操作账本；等待释放执行名额，定时查询同一 ID，不自动重复提交。不假定中转兼容官方 SDK、模型名、重试策略或幂等。当前保留未授权真实调用状态；预算和外发范围可在真实联调前确认。

## 图片候选与需要准备的凭据

以下按 2026-11-12 阅读的官方文档整理，作为能力对照；用户已选择中转，这些官方地址、模型 ID 与凭据不是最终中转配置。中转未明确转发能力时，不能直接继承官方的能力声明。

| 能力 | 官方候选与地址 | 需用户准备 |
| --- | --- | --- |
| Seedream 图片编辑/生成 | Model ID `doubao-seedream-5-0-pro-260628`；Base URL `https://ark.cn-beijing.volces.com/api/v3`；POST `/images/generations` | 方舟 API Key，本机环境变量 `ARK_API_KEY`；确认官方直连或中转 |
| Qwen 图片编辑/生成 | Model ID `qwen-image-3.0-pro`；按百炼地区和 Workspace ID 确定域名；原生 DashScope 与兼容协议均需按所选文档单独实现 | 百炼 API Key，本机环境变量 `DASHSCOPE_API_KEY`；地区、Workspace ID、准确 Base URL；若中转则提供中转文档 |
| 商品视觉理解 | 候选为具备图片理解/工具调用的模型；准确 model_id 待用户确认，不能用上述两个图片生成模型名称代替 | 视觉服务商、文档 URL、Base URL 和 model_id；若选择方舟，可按账号权限复用 ARK_API_KEY |

Seedream Pro 的完整 ID 与单图/多图输入见 [官方图片教程](https://docs.volcengine.com/docs/ark/image-generation-tutorial?lang=zh)。首轮仅准备单张 PNG，不使用不受该型号支持的组图或流式假设。Qwen 3.0 的编辑输入上限为三张图，须明确选取“目标 + 最多两张参考”，不能直接传入六张学习参考加目标；学习样本数不因此减少。候选协议、地域和编辑参数见 [Qwen 官方接口文档](https://help.aliyun.com/en/model-studio/qwen-image-generation-and-editing-api-reference)。参考选择需进入冻结生成载荷，不能在适配器内静默截断。

当前只做离线协议/故障测试，没有真实调用授权；不采集登录态、不上传商品图片、不调用上述 API。用户当前只需要准备中转 token，不要求同时开通两个官方账号；预算和素材外发范围确认前不进行真实联调。

## 首轮范围与待确认选项

首轮固定一个平台、一个品牌、一个品类、一个视觉模型和一个图片后端。建议选择用户素材最齐全的一类商品，并先限制为一张输出、零自动返工，跑通后再提高预算。学习沿用一个种子加五个独立商品；另准备一个未参与学习的商品及目标原图。

| 待确认 | 建议与选择依据 |
| --- | --- |
| 平台与品牌 | 提供实际品牌/店铺 URL，优先现有可访问、原图来源明确的页面；先核验页面，再确定具体采集路径 |
| 商品品类 | 鞋/包/服装等任选一类，首轮不混品类；品牌、系列、子风格有明确边界 |
| 平台读取 | 有已授权官方 API 则优先评估 API；公开静态商品页可评估 HTTP/JSON-LD；动态/需登录页面再评估专用浏览器会话 |
| 视觉模型 | 优先用户已有账号和额度；准确模型 ID 必须支持图片输入，首选多图、工具调用与稳定结构化结果；只给产品展示名不足以配置 |
| 图片服务 | 商品美工需要目标图编辑/保真能力及参考图输入；纯文生图不能直接替代商品编辑。先核验服务是否接受这些输入、尺寸和数量 |
| 数据外发 | 明确哪些商品原图/参考图可传给哪家服务；同意视觉服务不自动等于同意另一家图片服务 |
| 预算 | 明确币种、首轮总预算、模型请求次数、图片调用次数和最终输出数量；金额硬限额优先在供应商项目/账号侧设置 |

页面 JSON-LD 只是一条身份线索。Schema.org 的 Product 可包含 brand/category/SKU 等属性，但字段可能缺失或类型不同，采集器需按实际页面校验，不能将 HTTP 200 或站点域名当品牌事实。[Product 官方定义](https://schema.org/Product)。

浏览器方案只在实际页面需要时引入；若采用 CDP，Playwright 官方说明其只支持 Chromium，且保真度低于自身协议连接。浏览器版本、会话持久化、页面字段和素材下载均需对目标平台单独测试。[Playwright BrowserType 文档](https://playwright.dev/python/docs/api/class-browsertype#browser-type-connect-over-cdp)。现已按原方案安装并锁定 Playwright Python，使用专用持久 Chrome profile；直接解析实际天猫响应、参数、相册和详情，使用账号锁、操作预算和私有会话快照。OpenCLI 仅保留为人工诊断工具，不再作为生产采集后端。

## 用户需要准备的内容

| 分类 | 请提供的信息 | 是否含秘密 |
| --- | --- | --- |
| 平台 | 平台名称、一个种子商品 URL 或品牌/店铺 URL；品牌/品类如已知可直接提供。六个学习商品可由后续采集发现或用户补充 | 普通信息；若 URL 本身带临时签名则按敏感数据处理 |
| 登录 | 页面是否需要登录；若需要，后续在本机专用浏览器会话登录，提供稳定 account_id；无需提供账号密码、验证码或整段 Cookie | 会话保存在本机，不写业务 JSON |
| 平台 API（如有） | 官方 API 文档 URL、接口 Base URL、所需 API 版本/权限、token 对应环境变量名 | token 仅保存在本机环境变量 |
| 视觉服务 | 服务商、API 文档 URL、Base URL、接口类型/版本、准确模型 ID、是否中转、图片/工具/结构化能力说明 | 密钥放 `VSA_VISION_API_KEY` |
| 图片服务 | 服务商、API 文档 URL、Base URL、接口类型/版本、准确模型 ID、编辑/多参考图能力、支持尺寸、返回格式、任务查询/幂等接口 | 密钥放 `VSA_IMAGE_API_KEY` |
| 验收素材 | 一个未见商品的目标原图本机绝对路径、希望保留与改变的部分；有商品 URL 可一并提供 | 明确原图是否允许外发 |
| 测试授权 | 总预算与币种、最大模型请求数/图片调用次数、输出图数量、两家服务各自的数据外发范围、是否授权真实调用 | 费用授权需明确；不从配置齐全推定已授权 |

如两种模型由同一服务商提供，可复用同一密钥，但仍需分别提供准确模型 ID 和调用协议。服务地址、部署名与模型名不能互相替代；若使用中转，必须说明实际协议、图片传输和任务查询能力，不能仅根据“兼容”字样实现接口。

可以直接在对话中回复以下非秘密信息，密钥只需回复“环境变量已设置”：

```text
平台 / 品牌 / 品类：
品牌或店铺 URL：
学习商品 URL（6 个不同商品）：
未见商品目标原图绝对路径 + 商品 URL（如有）：
视觉服务：服务商 / 文档 URL / Base URL / 接口类型 / 模型 ID / 是否中转
图片服务：服务商 / 文档 URL / Base URL / 接口类型 / 模型 ID / 是否中转
是否需要平台登录或 API token：
允许外发的素材及服务范围：
首轮预算（币种+金额）/ 图片调用上限 / 输出图片数：
是否授权真实调用：
```

## 配置准备与离线检查

通用模板：[integration-preparation.example.json](../config/integration-preparation.example.json)；本次草稿：[tmall-preparation.example.json](../config/tmall-preparation.example.json)。这是接入信息收集文件，**不是可直接交给 worker 的 AgentConfig**；不填虚构适配器路径或模型名称冒充接入完成。将填写结果保存到本机私有位置，例如 `/绝对路径/私有目录/integration-preparation.json`，配置中只写环境变量名。

```sh
./agent integration-check --file /绝对路径/私有目录/integration-preparation.json
```

- `platform.access_mode`：`public_http`、`browser_session` 或 `official_api`。浏览器方式需要 account_id；API 方式需要 credential_env，如 `VSA_PLATFORM_API_TOKEN`。
- `vision/images`：service、api_docs_url、base_url、api_type、model_id、api_key_env。Base URL 不带账号密码、query token 或 fragment；密钥值不写入 JSON。实际适配器将读取环境变量，当前预检只检查是否存在。
- `acceptance`：独立目标 URL（可选）、本机原图路径、预算币种和金额、请求/图片调用次数、allow_remote_assets 及 live_test_authorized。自有未上架商品可以只提供目标图，真实验收仍检查其未参与学习。allow_remote_assets 记录初步选择；具体服务范围在对话/方案确认后落实到运行配置，false 时不能走外发图片的云端流程。
- 环境变量必须由启动命令的进程可见。设置在当前终端的变量不会自动进入已经运行的 worker；修改后需在同一环境重新启动相关进程。凭据值不回显、不进入快照/包/日志。

预检不访问 DNS/网络、不导入供应商模块、不创建任务或扣费；报告只输出缺失/无效字段和环境变量是否存在。缺配置或格式错误退出码 2；验收材料齐全退出码 0。六商品暂未齐全时仍可开始离线开发，不要求预检先通过。`preparation_complete=true` 只说明准备项齐全，`live_services_verified` 始终为 false。只核对文件存在和 URL 规范性，不证明原图质量、网络可达、真实身份、不同款或接口能力；这些由后续采集与协议测试完成。即使两个 URL 不同，也可能是同商品变体，需要真实规范商品 ID 与图像哈希去重。

金额是预算计划，当前系统硬限制的是请求/工具/图片次数和阶段时限，不能据此宣称金额精确封顶。首轮建议把 `max_image_calls` 设为 1，运行配置 `output_count=1`、`max_auto_repairs=0`；宽高等待所选后端支持规格确认后再定。不要直接沿用 mock 的尺寸假定真实后端支持。

## 按 V4 顺序开发与验收

1. **P4-01 选型冻结。** 获取上述材料，阅读选定服务商官方文档，确认访问路径、实际协议、模型能力、尺寸、图片传输、预算及授权。输出明确可运行配置、环境变量引用与材料核对结果。目前平台/视觉/出图型号已按文档选定；真实品类、访问路径、账号权限、素材和预算仍待冻结。
2. **P4-02 平台采集。** 先用一个商品读取实际品牌/品类/规范商品身份与原图，再扩到六商品；专用适配器实现 discover/collect。输入端 LinkWorker 接入相同平台识别策略，受保护页面只能由专用会话做进一步验证，未验证不能绕过门槛。账户风险暂停对应资源，禁止假装采集成功。下载的原图需检查来源、访问地址、格式、大小、路径和哈希，临时 URL 不作为长期包资产。
3. **P4-03 视觉模型。** 实现真正的 StreamFn，保留 pi 工具调用、实际图片、Schema、取消与预算握手。先单张图观察，再多图比较和结构化校验。服务商内部重试不能绕过请求计数；记录真实 token/用量与可获得的成本，不把当前 mock Model/usage 当真实调用结果。
4. **P4-04 图片服务。** 只由 image_generate 工具提交固定载荷；提交前记 operation_id，收到外部任务 ID 即持久化。结果未知先查询/人工对账，不盲重提；无查询/幂等能力时明确人工恢复边界。校验目标/参考传输、取消、失败、丢响应、下载和输出规格/哈希/provenance；按供应商能力生成准确规格，不伪造成功回执。
5. **P4-05 真实闭环。** 六个不同商品学习 → 固定 skill 包编译/重载 → 未见商品生成 → 文件和自动质量检查 → 用户审核；记录真实输入、包哈希、输出、用量、耗时、错误恢复和人工决定。用户尚未审核时停在 waiting_confirmation，不能自动完成。

每一步先离线协议/故障测试，再按授权做最小真实请求，确认后扩大。保持第一至三阶段回归，不将 fixture 结果记为真实平台通过。第五阶段另用多个未见商品与固定预算评估泛化；第四阶段一次成功出图不能代替第五阶段效果验收。

## 当前交付与后续配置边界

当前完成天猫 Playwright/CDP 采集、登录态维护、同店同品牌同品类自动发现与六商品全量真实测试；中转模型协议、Seedream 异步图片后端与进度展示完成离线实现；视觉模型已通过 OpenCLI 文档核对并从 Claude 更换为 Qwen 3.5 Omni Plus。更多真实平台模板、模型账号权限和服务/品牌效果尚未验收；真实联调前再确认凭据、素材外发和预算。保留现有 platform_adapter/provider_module/image_adapter 接口，沿用 [适配契约](adapters.md)，避免把秘密写进会持久化的 options。


## 现有工厂与运行配置映射

准备文件仍不是运行配置。未来获准联调后，把已确认材料映射到 AgentConfig；不要直接给现有任务改 options，创建新的配置冻结 Run。完整契约见 [适配器](adapters.md)。

| 字段 | 本轮确定的实现 |
| --- | --- |
| execution / platform_adapter | custom / visual_style_agent.tmall:TmallPlatform |
| platform_options | source_mode=browser（默认）；account_id、profile_directory 指向本机专用 profile，session_directory 由数据目录注入；可选本机 cdp_url，离线快照用 capture_manifest |
| provider_module | 本项目 services/pi-runner/providers/relay-chat.mjs 的绝对路径 |
| model_id / provider_options | qwen3.5-omni-plus；base_url 为已给中转，max_tokens 默认 4096、最多 65536 |
| image_adapter / image_options | visual_style_agent.relay_images:RelayImages；model_id=doubao-seedream-5-0-pro，poll_interval_seconds=2、pending_timeout_seconds=300 |
| 输出 | output_count=1；width/height 必须与供应商实际规格一致；首轮 max_auto_repairs=0，图片调用上限 1 |
| 数据与费用门槛 | 真实远端模型需 model_location=remote、allow_remote_assets=true，仍须先确认预算和素材外发；配置示例不是调用授权 |

真实天猫需 VSA_TMALL_LIVE_ENABLED=1；真实中转模型/图片需 VSA_RELAY_LIVE_ENABLED=1 和 VSA_RELAY_API_KEY。天猫开关仅在获准采集命令中启用；中转模型/图片的真实开关与授权仍未启用。查询图片的等待状态不占生产名额；超时、失败、认证异常和未知提交结果均保留操作 ID/状态，人工动作复用既有 reconcile/cancel，不把取消解释为远端已撤销。
