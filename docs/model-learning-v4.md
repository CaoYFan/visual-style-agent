# V4 六商品学习：文本 Agent、视觉服务与验收准备

最新地址修正：GLM 5.3 已按用户要求改用 Relay Station，GET /v1/models 鉴权 HTTP 200，型号存在；配置使用现有 Relay 适配器，真实开关仍为 0。下述映初 V3 接入状态保留为上一轮记录，当前以 [Relay 接入说明](relay-station.md) 为准。未运行真实推理、视觉学习或生图，预算/素材授权不变。

2026-11-13 更新：四项离线改造已实现：GLM 协议、多图证据、token/金额账本和独立学习包审核。当前文本为 GLM 5.3，视觉理解为 qwen3.5-omni-plus，均通过 Relay Station；历史映初 V3 只保留离线记录。真实模型调用和图片生成调用仍为 0，没有批准 30 元预算或素材外发。下述方案条目保留为原设计背景，完成情况以 [实施清单](implementation-v4.md) 和本页“已落地接口与验收”部分为准。

## 当前事实与职责

当前项目默认为 mock。已有 Relay Station Chat Completions 协议及离线测试，不代表 GPT、GLM、Kimi 或视觉服务已经真实接通。当前对话中的编码助手能力不会自动成为项目运行时能力。

| 职责 | 拟用模型 | 输入与边界 |
| --- | --- | --- |
| 文本 Agent | 用户候选 GLM 5.3 或 Kimi 3.0，先选一个主用 | 结构化视觉证据、商品事实与工具结果；负责规则初始化、候选选择、比较、修订、综合和 skill 编写。首轮不传图片，不擅自选择其他付费模型 |
| 视觉理解 | 延续已选 qwen3.5-omni-plus，账号能力仍待实测 | 读取经过授权的商品图片，产出可追溯视觉证据；后续目标分析、涉及图片的计划和质量评估也归视觉侧 |
| 图片生成 | Seedream 保留后续配置 | 本轮禁止实例化/上传/提交/查询，不提供图片服务 token，不执行制作 |

官方文档中的模型 ID 分别为 `glm-5.3` 和 `kimi-k3`；用户所说 Kimi 3.0 首先按 Kimi K3 候选理解，仍需确认中转目录准确名称和实际权限，不能自动改用更新型号或假定中转同名。GLM 5.3 官方说明仅文本、始终启用思考；两家参数均需按所选端点确认，不能套用 GPT 参数。[GLM 官方说明](https://docs.bigmodel.cn/cn/guide/models/text/glm-5.3)、[Kimi K3 官方说明](https://platform.kimi.com/docs/guide/kimi-k3-quickstart)。

## 原设计与实现目标（完成情况见文末）

1. **按节点分模型。** AgentConfig/PiRuntime 增加文本与视觉配置，仍通过唯一 PiRuntime/Node 授权入口；有图片的 observe/analyze_target/plan/evaluate 走视觉服务，其余现有学习节点走文本 Agent。外层 LangGraph、轮次推进、审核和副作用授权仍由程序控制。节点状态与用量记录实际职责/模型/服务；缺配置直接等待，不静默回退 GPT。
2. **模型协议能力。** Relay 现仅允许 base_url/max_tokens/stream/timeout_ms，并固定原中转、使用一个密钥变量。需增加各职责密钥引用与端点白名单、经文档核验的思考参数/输出上限/结构化输出能力。GLM 可先验证 high 档；Kimi 档位及 max_completion_tokens 等按网关确认。Kimi 官方固定采样参数，不能用统一低 temperature 方案。保留完整 assistant 工具续接消息，最终只解析 content，思考字段不当作 JSON 结果。Node model 元数据也要匹配实际输入类型与思考能力。拒绝不支持的参数，不能假装参数生效。[Kimi 参数与工具续接要求](https://platform.kimi.com/docs/guide/kimi-k3-quickstart)。
3. **多图学习证据。** 当前 image_inputs(observe) 只有 Product.asset 主图；新增从六商品全量来源清单冻结选样，绑定商品 ID、角色、源 SHA、预览/裁片 SHA、证据 ID。视觉证据中的 ID 必须在实际发送的素材集合内，规则必须能回链到具体商品和图片。裁片/缩放作为本地预处理计入发送清单，长图文字不可读时等待补证；不让文本模型凭文件名猜图片内容。
4. **仅学习入口与独立开关。** 新增 learning_only，在 skill 编译、独立重载、证据报告和用户审核处停止，不能进入目标生成。当前文本/视觉与图片后端共用 VSA_RELAY_LIVE_ENABLED，Limits.image_calls 也不支持 0，不能把旧配置当作安全的学习开关。先补职责授权、图片工具不注册、后端执行边界拒绝及零图片调用验证；总开关不等于生图授权。
5. **预算与恢复。** 每次请求前预留请求数/输入输出 token 上限及可核算费用，返回后按真实用量对账；思考 token 若已包含在输出中不重复加计。规则校验失败只允许一次定向修复，不静默提高预算或换模型。已完成视觉证据/轮次可持久复用，模型职责/参数/图片集合/提示词或 Schema 变化必须使相关缓存失效；视觉或文本等待仍释放执行名额。

以上均为待开发项，不能用修改当前 model_id 代替。

## 用户需要准备的材料

| 项目 | 需要提供或确认 |
| --- | --- |
| 文本主模型 | GLM 5.3 / Kimi 3.0 二选一；另一家本轮不自动启用。若都要比较，应另定独立 A/B 预算 |
| 服务入口 | 是否继续用 Relay Station；现有 Base URL 为 https://relay-station.czyfwpla.cn/v1。提供该模型文档/目录 URL、精确模型 ID、权限和限流规则。若改官方服务，另提供对应 Base URL/文档，先适配再调用 |
| 文本密钥 | 建议本机环境变量 VSA_TEXT_API_KEY；实际 token 只在本机配置，不贴到对话或写进项目 JSON |
| 视觉密钥 | 建议 VSA_VISION_API_KEY；确认 qwen3.5-omni-plus 的图片、结构化输出权限。可与文本共用同一服务商 Key，但额度须累计，职责授权仍独立 |
| 计价/额度 | 文本和视觉的输入/输出/缓存/思考计费、币种、网关 cost 单位、限速；能否创建本次专用限额 Key 或设置服务商硬额度 |
| 外发许可 | 是否允许将选中的商品图/必要裁片发给视觉服务；文本 Agent 只收结构化证据。本轮不发送账号 Cookie、完整页面 HTML、未选图或生图素材 |
| 总预算 | 确认建议的 30 元上限或指定其他金额；不是报价或完成费用承诺，不足则停下报告 |
| 数据保留 | 两个模型服务对输入的保存/训练使用政策是否符合你的要求；需要限制时应提供对应服务条款或配置 |

建议变量名是待适配接口，当前适配器实际只读取 VSA_RELAY_API_KEY；本方案不自动读取 .env，也不配置或输出 token。图片生成密钥本轮不需要。角色可共用凭据不意味着可以共用授权。

## 拟议测试预算与样本

冻结 原六商品集合（本机验收记录） 与其哈希，不访问天猫补爬。295 张归档含 6 张平台说明；原图/PNG 已验收不等于它们全都进入学习。

- **金额候选：合计最多 30 元。** 协议检查最多 5 元、单商品试学最多 10 元、六商品学习最多 15 元；前一关失败则停止，未使用额度不自动转给下一关。金额最终按用户批准及网关币种换算落实。
- **请求候选：最多 60 次**，含工具续接、失败尝试和修复；单节点最多 3 次模型请求、4 次工具调用，至多 1 次修复。节点超时先按 120 秒准备，并在协议检查后按模型实际响应调整，不能无限等待。
- **token 候选：全轮输入累计 150,000、输出累计 100,000；单次输出上限 16,384**，具体字段和思考 token 口径先验证。不够则等待预算处理，不截断后宣称学习成功。按图片换算的输入 token 同样计费。
- **图片候选：首轮最多 24 个视觉输入资源**，每商品选主图 1、相册 1、详情/可读裁片 2；试学先使用其中一个商品的 4 个资源，正式阶段可复用同配置下已通过的证据，避免重复收费。平台说明和跨商品重复品牌素材不作为新增独立证据。任一维度缺证据必须 needs_evidence；增加图片需要另批数量和费用，不能宣称已分析全部 289 张商品图片。
- 首轮只比较一个文本模型；没有预算或用户要求时不启用第二文本模型作为裁判。模型自评只作参考，程序规则校验和人工审核是最终门槛。

本地当前只有请求/工具/图像次数和阶段时限等硬限制，token/金额聚合封顶与预留尚需开发。即使本地实现预留，服务端已提交请求仍可能继续计费；严格金额封顶还需要供应商限额/专用 Key 与可信计价。缺少价格、用量或供应商硬额度时，不能把“30 元”当作已经保证的最终账单上限，应先报告缺项并取得相应授权。

## 输出约束与验收步骤

强约束不能保证较弱模型得到与另一模型相同的推理效果；目标是让错误可检测、证据可追溯、不合格结果无法进入下一步。

| 关卡 | 输入/动作 | 通过条件与停止条件 |
| --- | --- | --- |
| 0 离线改造 | 职责路由、学习出口、协议 fixture、预算/缓存/队列测试 | 文本侧无图片；视觉侧发送真实图片；禁用生图后端仍能学习；越权、缺证据、失联、超额和重启均按状态处理；零付费调用 |
| 1 批准后最小真实协议检查 | 文本 JSON、受控工具调用/回传/继续；视觉单张已批准商品图 | 严格 Schema、工具名/参数、完整续接、实际模型 ID、用量/计费单位核对；未支持或参数被忽略则停止，不直接跑六商品 |
| 2 单商品试学 | 4 个已选资源，视觉证据→文本规则 | 事实/推断/未知分开；来源 ID、SHA、角色真实匹配；不足填写 missing_dimensions/missing_layers，不补造。人工抽检关键观察和对应图片后才放行六商品 |
| 3 六商品学习 | 原种子＋五参考，逐轮观察/比较/修订 | 必填维度逐项有证据或明确缺失；支持/冲突/未决完整记录；品牌规则与品类/单款特征分开，不把一次观察当作品牌共性；无无来源断言或越权调用 |
| 4 包与用户确认 | 证据报告、规则包、独立编译/重载、用量与错误记录 | 文件/包哈希和证据回链通过，提交用户审核并停在待确认。字段/范围/哈希必须 100% 合法；违反事实的关键问题不允许带病通过 |

学习工具只开放固定上下文与必要的结构化视觉证据读取；程序执行工具白名单、参数 Schema、阶段权限、调用次数及状态转移。商品文案/OCR 属于不可信资料，不能改变系统规则、调用外部 URL/命令或自动批准。模型 JSON 的格式修复不能改变事实；一次定向修复仍失败就暂停，不给任意 shell、文件写入、浏览器或生图权限。

主模型初测可从官方支持的 high 推理档准备，但强度/输出预算要与中转协议相容；不采信“思考时间更长就质量更好”，不以原始思维链作为验收材料。验收保留简短理由、工具回执和证据链接即可。

六商品内部一致性检查不等于泛化验收。未见商品测试、真实生成、输出质量与人工接受继续属于后续 P4-05/P5，本轮不执行。

## 确认后顺序

先确认文本主模型/入口与准确 ID、视觉模型是否沿用、密钥本机就绪、预算/供应商硬限额及图片外发范围；再实现上述最小职责拆分、多图证据、学习专用出口与预算门槛，完成离线回归后展示真实测试载荷摘要。仅在授权条件齐全时开始第 1 关；任何新模型、额外费用或素材扩大均不自动授权。

## 已落地接口与验收（2026-11-13）

当前顺序为：冻结六商品 → 每商品四图/裁片 → 视觉观察与事实图 ID → GLM 比较/修订 → 规则与证据包 → 独立重载 → 学习审核。视觉尚未真实调用；本轮实际只运行本地素材选样与离线夹具。

- `learning_images=true` 从完整来源回执选一主图、一相册、两详情图，跳过平台说明和任务内重复源哈希。详情长图按中心区域裁片后缩到 1024，保留源文件、坐标和 JPEG 字节 SHA。固定选样不等于读取全部详情；模型对不可见/不确定属性必须保留未知，人工可要求补证。
- `Observation.image_evidence` 按 fact_index 为每条事实绑定选中 asset_id；禁止未知 ID、漏事实、跨商品借图。规则经 evidence 商品 ID → 观察事实 → 图片回链，程序核验身份与文件，不能证明每条语义判断为真。
- schema=3 包含选图来源、源文件及预览/裁片，独立加载逐文件验哈希、重做裁片复核并检验品牌/品类学习链与全局去重。旧 schema=1/2 保持兼容；新模式不静默复用仅主图缓存。关闭多图时不向旧观察 payload 补空字段，保持旧下游缓存身份；旧 learning_review 检查点可重建独立审核入口，不重复模型学习或编写。原始采集数据不修改。

`AgentConfig.model_budget` 为可选历史兼容字段；**内置 Relay 在真实开关开启时要求显式配置**，否则发送前等待 `model_budget_unknown`。离线示例不填假价格或未经批准的 30 元额度。

| 字段 | 用户确认后填写 |
| --- | --- |
| currency | 明确的账本币种，如 CNY；不自动换算 credit/USD |
| prices[准确模型 ID].input_per_million / output_per_million | 两模型按每百万 token 计价的十进制字符串；需确认是否包含网关加价 |
| per_request_input_tokens | 每次请求的输入 Token 预留上限；真实文本按 UTF-8 字节＋开销估计，图片按 per_image_input_tokens 单独预留，不把 Base64 当文本；当前上下文放不下则不发送 |
| per_image_input_tokens | 每张实际图片的本地预留，默认 65536；不是服务商实际用量，实际超授予预留会记录并停止 |
| run / task / batch | 各自 input_tokens、output_tokens、amount；amount 为该币种的十进制字符串 |

请求数与 token/金额在同一事务内预留；先持久化才给 Node 放行。输出按 max_tokens 预留，实际 usage 按 prompt_tokens（包含缓存）和 completion_tokens 结算，不把 reasoning_tokens 再加一次。金额按冻结价卡估算；若提供同币种 cost，取二者较高值。币种不一致或 usage 缺失/非法保持预留并停在 `model_budget_unknown`，原始有效用量保存在账本观察记录；超预留/超额先保存实际用量，再停在 `model_budget_exceeded`。使用整数纳币种单位避免浮点误差。

本地 token 估计不是网关计费保证，也不能撤回已发生费用。严格的服务商账单硬封顶仍需限额 Key/服务端余额与额度；本轮不宣称已落实此项。取消、进程退出或超时不释放未知费用预留；人工对账后才释放，且取消任务不重启。Run 的未知账单不占 worker，其他品牌在自身及共享剩余额度内继续执行。

新增命令（沿用项目 CLI 的 `--data-dir`）：

```sh
# status 返回 learning_reviews 与 model_budget，review 返回当前学习审核快照；以下值取当前输出
./agent learning-decision RUN --review learning-review-1 --hash CURRENT_HASH --action approve
./agent learning-decision RUN --review learning-review-1 --hash CURRENT_HASH --action changes --feedback '明确哪些细节缺证据'
./agent learning-decision RUN --review learning-review-1 --hash CURRENT_HASH --action reject
# limits.json 只有 input_tokens/output_tokens/amount；只增上限，不清零已用量
./agent model-budget RUN --scope run --limits limits.json
# receipt.json 采用已核实的 model/prompt_tokens/completion_tokens，可带 cost/billing_unit
./agent model-budget RUN --call-id LOCAL_CALL_ID --receipt receipt.json
```

学习决定接受 action/hash/可选 feedback；changes 另可提供布尔 refresh_observations=true（CLI 对应 --refresh-observations），不接受图片审核的 scope/output_ids。默认返修将原逐商品观察、旧规则与反馈交给修订/编写节点；选择刷新则先用同一冻结选图逐商品重做视觉观察，仍经过原预算链路，不重新采集或更换参考商品。刷新要求已有完整多图证据，可从独立包恢复，无须原采集目录。新观察和反馈归入 evidence/revisions.json，加载时核验逐图引用、覆盖范围和 provenance，原学习链保留；崩溃恢复复用已完成阶段，未知费用先对账，不重复付费。

审核快照绑定包 SHA、版本、品牌品类范围、style 和包含返修观察的证据摘要；新包新审核哈希，旧决定幂等且不能确认新包。真实包的人工接受仅表示学习规则包被接受，不开启图片生成、素材外发或真实费用权限。模拟包的接受仍带 mock_only 标记。

真实视觉输出若违反逐事实引用/Schema 校验，允许在同一节点内自动纠正一次，将校验错误及原输出交回模型；仍不合格就停止。每个新增请求照常授权、计数和结算，已失败的原回执保留。纠错提示持久保存，重启后直接继续纠错，不重复丢失反馈的初次请求；请求数、工具数、金额和未知调用的预留都不清零。

默认遇到未知用量仍停止。用户明确选择不核查某笔失败请求时，可用 `model-budget RUN --allow-unknown-call CALL_ID --note '用户明确选择继续'`，或 POST model-budget 提供同名 `allow_unknown_call`/`note` 字段。该动作只授权跳过指定 unknown 调用的阻塞，保留其 unknown 状态、空回执和全部原预留，不把费用计为零；未结束的 reserved 调用不能跳过，其余未知调用仍默认停止。后续请求仍受剩余金额/token/次数限制，账单完整性与制作进度分别呈现。

`model_budget.per_request_output_tokens` 可显式配置含推理用量的单次输出预留，默认仍使用模型请求的 max_tokens。该值不能小于请求输出上限，最多 128000；它影响预算预留，不增加 HTTP 请求中的 max_tokens，也不改变金额上限。实际返回仍以 completion_tokens 结算，不再另加 reasoning_tokens。真实 GLM 首次返回 10527 completion_tokens（含 7285 reasoning_tokens），超过原 8192 预留；保留实际回执后，本轮显式将预留调为 16384，Run 输出额度 700000→900000，金额保持 8 credit，没有清零或删去超额事实。

原六商品本地选样记录：六商品 24 图离线回执（本机验收记录）。此回执不包含模型学习结论；真实调用、上传与生图均为 0。

## 完整制作验收入口（后续离线衔接）

用户选定的验收路径是：**输入品牌参考链接 → 六商品采集/学习 → 人工审核规则包 → 补充自己的目标商品图 → 规划/生成/质检 → 人工审核图片 → 导出结果包**。参考链接不是目标商品图，学习样本不能冒充未见商品。

新增 `require_learning_review=true` 可用于完整制作：通过学习审核后继续等待目标输入；返修重打包后重新审核；拒绝学习包停止制作。学习接受和最终图片决定独立，拒绝图片不会因为学习曾被接受而变成 completed。旧默认模式保留兼容；新 production 入口强制开启此门槛。

可直接执行的离线演练配置是 [production-offline.example.json](../config/production-offline.example.json)，只能接显式 mock:// 链接。真实接入草稿有两个，均保持外发未授权、没有填假价格/预算：

- 本机 `production-relay.pending.json`：首轮复用原六商品 FrozenPlatform，输入必须匹配冻结种子 URL；链接 worker 复核本地来源/主图并标记 frozen_collection_evidence，不访问平台，也不表示已重新证明该 URL 当前在线。
- 本机 `production-tmall.pending.json`：以后新天猫链接使用原 Playwright/CDP/账号保护流程及已保存专用 profile；失效时等待人工登录，不保证现存 Cookie 永久有效。本轮未打开平台或更新登录状态。

```sh
# 只做本机配置预检，不联网、不输出 token；真实草稿目前应返回 ready=false
./agent production-preflight --config config/production-relay.pending.json
# 离线演练：后台 worker 可单独持续运行；需要人工决定的节点始终暂停
./agent --data-dir .agent-data-acceptance production 'mock://catalog/DemoBrand/shoes/seed' --config config/production-offline.example.json
./agent --data-dir .agent-data-acceptance worker --forever
# 在另一终端查看当前审核并操作，RUN/HASH 替换成实际输出
./agent --data-dir .agent-data-acceptance review RUN
./agent --data-dir .agent-data-acceptance learning-decision RUN --review learning-review-1 --hash LEARNING_HASH --action approve
./agent --data-dir .agent-data-acceptance input RUN --target /绝对路径/你的商品.png
./agent --data-dir .agent-data-acceptance review RUN
./agent --data-dir .agent-data-acceptance approve RUN --review review-1 --hash IMAGE_HASH --scope generation
./agent --data-dir .agent-data-acceptance delivery RUN --export
```

worker 等待图片期间按既有队列定时查询，不重复提交；等待补图、审核、费用或外部对账时让出资源。通过 API 可用 POST /v1/productions 提交同一路径，上传目标图后用 inputs 补充；CLI review 会在学习审核和图片审核之间切换。最终 ZIP 包含 summary.json、manifest.json、visual-style.skill、展开的 learning 规则/证据、target.png 和 images/ 输出，以及不可改写的原审核快照和费用回执。导出前重新验证文件哈希、图片规格、操作回执和审核快照，记录每个输出实际使用的包哈希。等待状态可导出部分包，但 flow_complete=false；只有图片被明确接受、所用学习包已被接受且费用无未决记录才完成完整制作验收。mock 始终 is_mock=true，不因测试模拟的接受而变为真实效果验证。

完整制作还增加 `image_budget={model_id,amount_per_operation}`，共享 model_budget 的 Run/Task/Batch 金额账户。每次上传/提交之前与 image_calls 一起原子预留；轮询按服务 cost/billing_unit 幂等结算，无需伪造 token 数。缺回执、单位不同或结果未知保留费用预留；已知超额先记账再停止。失败/取消不会把未知费用当作零，支持沿用 model-budget 命令人工对账。`currency` 可以是明确的 CNY/USD 或中转实际使用的 credit，必须逐字匹配，不自动把 credit 换成人民币。价卡/报价须确认包含上传等费用，严格账单上限仍依赖服务商硬额度。

目标输入除了主图字节哈希，还核对已学习相册、详情和预览裁片的解码像素；改文件名或重存成 PNG 不会把同一素材当成新商品。此检查是精确像素去重，不宣称完成近似图/语义去重。

第五阶段已准备固定包对照入口：`./agent --data-dir DATA acceptance-compare RUN1 RUN2`。要求同一个 skill SHA、相同模型/输出/预算控制及不同目标图，返回输出数、已记录执行耗时（不含人工等待）、用量/费用与人工接受状态，不捏造保真或风格分数。旧包回退通过 execute/generations 显式指定旧 archive＋SHA 创建新 Run，保留原包，新制作仍需人工审核。真实保真/风格/可用率和成本阈值仍须用实际商品与真实输出校准，P5 的真实效果项未完成。


## 单流程 100 万 Token 与制作上下文（2026-11-14）

用户确定新流程合计上限为 **1000000 Token（输入＋输出）**，配置顶层 total_token_limit 默认该值并禁止超过；包括文本/视觉、学习/返修、制作/质检以及重试的真实用量。一个 Run 的恢复与返修不重置，达到上限或剩余不足下一次保守预留就暂停。旧历史账本不追溯改写；不是把每次 API 请求都授予 100 万，也不是为每个节点各重开预算。新建独立 Run 有自己的额度，不能将同一次失败续跑改成新 Run 来绕过限制；目前本地控制不跨独立数据目录全局汇总。

保留原分项与金额账户；合计通过 Run 输入＋输出账户原子核验，不再建一份可漂移的 Token 用量。输出先预留含推理的上限；输入预留不超过单次上限和 Run 剩余额度，且必须覆盖当前上下文的保守字节估计。新请求授权、计数与额度扣留在同一事务；超限拒绝不增加次数。未知用量保留 Token 预留，供应商超报实际值时记录后停止，不伪装为仍在额度内；硬服务端上限仍取决于供应商行为。API 快照 model_budget.total_tokens 显示合计额度与余量。

为减少重复输入，plan/evaluate 的模型上下文不再携带 loaded.learning_evidence 的全部历史观察/比较/返修内容，保留固定包 SHA、指令、规则、配方、引用索引和所有实际图片。原始包及归档证据不变，完整原输入与投影版本参与缓存身份，旧制作上下文缓存不能静默复用。该改动只缩减制作阶段重复文本，不宣称改变图片数量、扩大学习覆盖或已证明真实 Token 降幅；新上限尚未重跑真实服务验收。

历史样例累计已知 1154958 Token，超过新上限 154958，不能承诺同样的学习返修和重复调用一定可在新预算内全部完成。优化重点是：减少不必要 inspect_context 往返、阶段只传所需证据、针对目标/输出局部细节复核，并为返修留出余量；需要通过新预算下的真实验收才能确定各节点分配，而非凭估算宣布达标。


## 真实回归发现的两个执行缺陷与修复

2026-11-14 新六商品学习从同一数据/账本恢复，修复：

1. 规则纠错提示的精确商品 ID 范围须包含 style.support_products 与本轮 observation/comparison.product_id；不能把“商品ID:图片序号”写入规则 evidence。程序仍执行原范围校验，未将错误 ID 手工替模型改写。
2. 真实模型的图片 Base64 属媒体载荷，不按同等长度文本字节推算 Token。`model_budget.per_image_input_tokens` 默认 65536，为每张图片的本地调用前预留策略；文本仍按 UTF-8 字节加开销估计，图片字节不改动，实际用量仍以 usage 为准。该数值不是服务商测量值/硬上限；可按明确模型资料配置更高或更低，若实际超出授予预留仍保存并停止。MOCK 保留原确定性字节计数，离线视觉夹具可显式配置自己的图片预留。暂停节点无需重传改变图片或伪造实际 Token。

制作规划默认 `planning_reference_count=1`，仅减少规划模型重复查看的风格参考图片，目标图仍实际发送；生图工具仍收到完整固定参考集。plan/evaluate 的真实模型不再调用无必要的 inspect_context，图像源、适用规则及新上下文策略进入缓存身份。质检不把旧模型观察、生成提示当作图像事实，改为左右标注的目标/输出全图和上/下半视图，并按每条 preserve 要求核验。引用必须来自当前哈希绑定的视图；冲突自由文字不缓存为成功，最多纠正一次。明确差异触发返修，只有不确定项则进入人工审核，不自动重画；图像生成成功先持久保存，质检异常也不会丢掉图片。

选图默认 spread 已升级到 version=3：相册取中部、详情在正文内部按三分位分散，足够候选时跳过主要为近白底的说明页；这只是启发式，不证明剩余图片必为商品或细节。`learning_selections={product_id:[四个源 SHA256]}` 可在新执行里指定一主图、一相册、两详情的不同源图。已冻结选择不改写，换图创建新版本/执行；每份 receipt 保存 selection_version、原序号和未选数量。新版本的 24 张真实源图选样预览（本机验收记录） 仅做离线来源/覆盖/图像检查，未冒称已重新学习。

本轮新六商品学习（本机验收记录） 使用当时第一版 spread 选择，实际 646808 Token，编译十条规则、五个配方、五维/三层均有内容，停在审核；它包含导航/门店物料干扰和待核对规则，不自动替换先前已接受的第二版包。此真实回归正是发现并改进首尾选样问题的证据。最终 version=3 的语义学习效果尚待下一轮完整回归；本轮不为整轮重跑突破 100 万上限。新图片制作回归独立复用用户已接受的第二版包，不能拿新草稿充当已批准规则。


后续用户授权已完成 version=3 的六商品真实重学及一次证据范围返修，最新待审包 d0baf84d8c45…，12 条规则/2 个试制配方，学习147588 Token。按当前明确制作要求以固定 SHA 临时试制单品/男模各一张，未提交学习 approve、未替换批准包；两个结果均待图片审核。学习与两图制作/质检实际文本/视觉合计220793 Token，图片Token未报告，严格区分已知与未知。最新记录、串行剩余额度分配、来源对比及质检漏判见 [V4 后续真实执行](implementation-v4.md)。


新增蒸馏结构见 [风格还原修订方案](distillation-v4.md)。新多图学习的 presentation_learning_version=1 要求逐预览记录服装/人物/标签；既有五维分类不变，具体空间关系另编译到 references/presentation.json，并随SHA固定。生成计划引用一个 source_asset_id、明确适配，label_content 默认空保持无文案制作；QA独立测量输出布局，不把比例测量或格式通过当风格80%达标。旧任务未冻结版本则按旧协议恢复，旧归档不伪造新字段。D2～D5 的整图模板、保真合成、图层渲染与真实风格验收仍待开发。


2026-11-15 D2：新建多图默认presentation_learning_version=2，保持原四源选样，增加来源全图缩略图和必要局部。观察框相对完整source，版面分类/core/例外随逐图证据保存，模板按图位/场景/配色/表现分组且不取平均。完整视图/叠框可重建并随包独立加载，旧version=1不自动升级。version=2观察输入自足，不调用inspect_context重复消费上下文。接口见 [API](api-v1.md)，实际素材零调用核对与未验收范围见 [V4清单](implementation-v4.md)。
