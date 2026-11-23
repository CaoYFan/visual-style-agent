# 商品链接采集与视觉风格萃取生成技术方案

方案版本：V3。日期：2026 年 11 月 12 日。适用对象：独立本地 Agent 开发与技术评审。已明确产品流程、状态出口和交付条件；模型效果与数值验收门槛在正式测试时确定。

历史设计稿，已被 V4 取代；当前采集节奏以[生产学习](production-learning.md)为准。

采用 Python＋LangChain＋LangGraph 构建本地独立、单任务运行的 Agent。LangGraph 管理业务流程；所有调用模型的节点统一进入 Node.js pi 执行服务，由 pi loop 管理模型请求、工具交互、预算和结束条件。采集、存储、skill 加载、生成与审核能力按独立项目接口实现。

默认执行完整闭环，并保留阶段产物以便恢复和复用：

- 一个种子商品 → 自主发现五个同系列或同品牌同品类参考商品 → 五轮观察、比较与修正 → 风格包与候选 skill。

- 加载刚生成的完整 skill → 根据任务模式检查目标商品图或设计简报 → 实际出图 → 自动检查与有限返工 → 整理成图、记录和数据 → 通知用户并等待明确确认。

核心资产为品牌通用视觉规则、品类规则、任务配方、精选参考及其证据。skill 必须经过实际加载与调用；未经用户确认的产物保留为候选版本。LoRA 预留为可选增强，不作为首版闭环的前置条件。

# 需求与产品边界

默认从用户提供的一个种子商品链接开始，并自主补充五个不同参考商品，依次完成五轮学习；不因种子信息看似充分就跳过默认轮次。参考可在相关系列、店铺和品牌内发现，扩展来源无需逐链接批准，但受品类、页面和预算配置约束。同款变体、重复 URL 和推荐位的其他品牌不能凑入独立参考数。

| 使用模式 | 输入与范围 | 交付和完成条件 |
| --- | --- | --- |
| 默认学习与执行 | 种子链接、自动补充的五个参考商品、目标任务 | 学习、完整 skill、实际执行、记录、通知和用户确认 |
| 商品美工 | 未参与学习的目标商品图、展示要求、尺寸比例与输出数量 | 保留商品结构颜色，调整背景光线与版式，提交真实成图确认 |
| 详情页 | 目标商品图、模块范围、经确认的文案参数 | 真实模块图、排版成图与可编辑模板数据；缺少必需参数则等待补充或明确省略对应模块 |
| 新款概念 | 品类、设计简报、允许改变与必须遵守的设计条件 | 不强制提供现有商品图；按简报生成概念图与说明，提交确认 |
| 复用已有 skill | 固定 skill 版本、上述一种目标任务 | 跳过学习，从包实际加载、执行并确认 |
| 风格包导出检查点 | 学习已完成 | 可交付候选包；未执行和确认时不标记完整任务完成 |

商品美工首版保留目标商品的结构、颜色、纹样和标识，调整背景、光线、阴影、构图及排版；新视角、姿势变换和精确模特穿着后续独立扩展。穿搭、造型和商品设计语言仍需提炼进风格包，提炼覆盖范围与生成能力范围分别声明。新款设计保留独立模式，不与商品美工的保留约束混用。

规则采用三层结构：品牌通用视觉规则＋品类专属规则＋任务制作配方。当前先验证种子商品所在品类；跨品类共性保存为候选规则，只有补充相应样本并验证后才能声明支持跨品类。六个商品的规律只代表本次样本范围，不能直接宣称覆盖整个品牌。

首版覆盖自主参考发现、受保护采集、五轮学习、全维度风格提炼、完整 skill 生成与加载、商品美工与新款概念的执行接口、详情页模板、通知和人工确认。先搭本地单任务框架，再确定正式测试素材和模型。经营报表、商品发布、完整 SKU 库存、无限全站采集、生产制版、精确虚拟试衣及自动训练所有品牌 LoRA 不进入首版交付范围。

# 系统能力与模块职责

系统围绕独立浏览器采集与视觉知识萃取构建。以下均为本项目需要实现并验收的模块能力，平台支持情况由适配器能力清单和实测结果决定。

## CDP 采集能力

| 模块 | 责任 | 项目输出 |
| --- | --- | --- |
| 浏览器控制 | 标签页、观察、点击、滚动、截图和人工接管 | 受保护浏览器工具 |
| 平台适配 | 商品与品牌身份、相册、详情模块、可见属性 | 平台能力声明与标准商品数据 |
| 参考发现 | 系列、店铺和品牌内枚举、去重与相关性判断 | 候选清单、入选与排除理由 |
| 采集任务 | 保存进度、身份核对、临时标签管理、暂停恢复 | CollectionRun 与 AssetBundle |
| 账号保护 | 账号锁、操作预算、风险识别与人工恢复 | 独立持久保护状态 |
| 媒体管理 | 原图下载、顺序、角色、来源、校验与去重 | 可追溯资产清单 |
| 多平台能力 | 每个平台分别声明页面、字段和缺失项 | 经过测试的适配器与支持范围 |

公开商品信息区分“可见规格选项”与“完整 SKU 组合、价格和库存”。本项目以风格学习所需的图片、模块、商品身份与可见属性为核心，不要求完整 SKU 采集。未采到的字段保留 unknown 或 missing，不把未知值写成零；能力声明不能代替真实页面验收。

采集服务与视觉服务通过版本化数据契约连接。平台选择器、响应解析和图片规则集中在各自适配器，账号保护和保存恢复放在通用层。订单、经营报表、商品发布与上下架不进入当前主链。

## 视觉萃取能力

| 提炼模块 | 实际工作 | 标准产物 |
| --- | --- | --- |
| 素材预处理 | 去重、分类、长图分段、顺序和来源保留 | AssetBundle |
| 单图观察 | 商品、摄影、美工、版式、详情组织与穿搭 | ObservationSet |
| 五轮增量学习 | 每个参考商品分别比较支持、冲突与例外 | LearningRoundRecord |
| 风格归纳与制作配方 | 按通用、品类和任务分层，形成操作方法 | StyleSpec 与 RecipeSet |
| skill 编译与加载 | 模型生成内容，代码打包、校验、加载固定版本 | SkillPackage 与 SkillLoadReceipt |
| 实际执行与确认 | 调用 skill 出图、检查、通知、接收用户决定 | GenerationRun 与 ReviewRequest |

首版“蒸馏”指视觉知识提取与规则归纳。真正的模型蒸馏、LoRA 微调和图像参考引导属于不同机制，需要分别设计。

# 总体架构

部署形态为同一台机器上的 Python 主进程与受控 Node.js pi 子进程，浏览器使用独立持久 profile。只运行一个活动制作任务，等待用户或登录处理时保存状态并释放执行资源。Node 子进程由 Python 管理启动、健康检查、取消与退出；首版不需要分布式队列。

```mermaid
flowchart TD
    A["输入种子链接与任务配置"] --> Z["启动检查并冻结有效配置"]
    Z --> B["采集种子并通过 pi 观察"]
    B --> C["自主发现一个相关参考"]
    C --> D["采集后通过 pi 观察 比较 修订"]
    D --> E{"达到约定参考数 默认五个"}
    E -- "否" --> C
    E -- "是" --> F["pi 汇总三层风格与制作配方"]
    F --> G["生成并封装完整候选 skill"]
    G --> H["校验依赖并实际加载固定包"]
    H --> I{"本次模式的任务输入齐备"}
    I -- "否" --> J["通知并等待所缺素材或简报"]
    J --> I
    I -- "是" --> K["通过 pi 调用工具真实出图"]
    K --> L["检查与有限返工"]
    L --> M["冻结审核快照并通知"]
    M --> N["等待当前快照的用户决定"]
    N -- "接受图片" --> O["登记任务接受并交付"]
    N -- "修改" --> P{"包内内容是否改变"}
    P -- "是" --> G
    P -- "否" --> H
    N -- "拒绝" --> R["保存记录并取消任务"]
```

LangGraph 是业务状态的唯一所有者，管理五个参考商品的学习进度、阶段路由、返工、通知与等待确认。pi 是所有模型节点的统一执行入口，管理每个局部模型任务的循环。采集、文件操作、Schema 校验和排版等无模型步骤由确定性 Python 工具执行。两类循环分别计数与限额。

风格包是跨任务的长期资产；LangGraph checkpoint 是单个任务的恢复状态。两者分别存储和版本管理。LangGraph 官方也将 thread 范围的检查点与跨 thread 的长期存储分开定义。[LangGraph Persistence](https://docs.langchain.com/oss/python/langgraph/persistence)

# 第一版技术栈

| 层次 | 首版选择 | 职责与约束 |
| --- | --- | --- |
| 主程序与接口 | Python、FastAPI、Pydantic | 本地命令行和最小本地确认页，数据契约与任务服务 |
| 业务流程 | LangGraph | 种子观察、五轮参考学习、skill 执行、通知和等待状态 |
| 统一模型运行时 | Node.js pi Agent Core | 所有模型节点经过 pi loop；Python 调用自建阶段协议 |
| LangChain | 工具与检索适配，按需保留提示词设施 | 不另建模型循环；模型适配如使用，须受 pi 阶段控制 |
| 浏览器 | Playwright Python＋Chromium，按需底层 CDP | 独立实现身份校验、账号保护、素材读取与恢复 |
| 视觉理解候选 | Qwen3-VL 或同类多模态服务 | 由 pi 调用，正式测试时确定版本 |
| 图片生成候选 | Seedream 或兼容多图编辑服务 | 作为 pi 受控生成工具；后端能力实际验收 |
| 自部署增强 | Qwen-Image 与兼容推理实现 | 后续按数据、效果和部署条件启用 |
| 图片与排版 | Pillow、HTML 或 SVG 模板及渲染器 | 裁切、合成、尺寸和准确文字排版；模型型辅助也纳入 pi 预算 |
| 状态与文件 | SQLite、内容寻址本地目录 | 任务、工具账本、通知 outbox、审核、不可变 skill 与图片 |
| 通知与确认 | 本地入口，飞书 CLI 可选适配 | 通知与确认分别建状态，不以消息送达代替用户通过 |
| 扩展 | PostgreSQL、对象存储、检索索引 | 多人或大量案例阶段再接入 |

Qwen3-VL 可作为视觉分析候选，Qwen-Image 提供图像生成与编辑路线。Seedream 官方接口支持单图、多图输入及编辑，不同版本的组图能力和参数范围存在差异；网关必须做能力校验，不能只换模型名。[Qwen3-VL](https://github.com/QwenLM/Qwen3-VL)、[Qwen-Image](https://github.com/QwenLM/Qwen-Image)、[Seedream 图像生成教程](https://docs.volcengine.com/docs/ark/image-generation-tutorial?lang=zh)

模型名单为候选，不作为已验证效果结论。本地运行 Agent 不等于所有模型必须本地推理：框架提供云端与本地适配，云端素材传输、实际模型 ID、调用费用和数据配置在正式接入前明确。首版不以本地 GPU 训练为依赖。

# CDP 工具与平台适配设计

## 工具与 skill 的职责

采集工具负责真实执行：页面访问、数据读取、图片下载、保存进度、账号保护和错误返回。采集 skill 负责告诉 Agent 何时调用工具、怎样设置采集范围、怎样理解 partial 和需要人工处理的结果。

推荐提供 commerce-collector 通用 skill，底层调用 collection.collect。稳定批量流程由程序执行；Agent 通过受限工具处理异常诊断，提出适配器候选修复。自动产生的页面脚本须离线验证和审阅后进入版本库，不能直接成为线上采集规则。

## 采集策略

采集按页面条件选择路径：授权 API 或导出 → 公开结构化数据与页面内嵌数据 → 浏览器正常加载的响应 → DOM 图片和模块读取。截图用于保留版式与证据，不能代替原图下载。

| 输入或页面 | 处理方式 |
| --- | --- |
| 种子商品链接 | 核对品牌与品类，读取相册、详情模块和可见商品信息 |
| 同系列或同店铺 | 优先发现同品牌同品类的独立商品，记录入选和排除原因 |
| 品牌站点 | 系列或店铺不足时扩大候选发现范围，在预算内选择参考，保持品类边界 |
| 列表或系列页 | 枚举和去重候选链接，不因发现更多链接就全部采集 |
| 未适配网站 | 返回能力与缺失项；预算内尝试通用解析，仍不足则通知处理 |
| 登录或验证页面 | 保存五轮进度与现场，暂停账号操作，等待用户处理 |

采集动作可以触发多次网络请求，操作预算不能被解释成 HTTP 请求限额。

## 平台适配契约

每个平台适配器实现 identify、capabilities、normalize_url、read_product、read_gallery、read_modules、check_risk；参考发现补充 discover_related 与 list_candidates，分页时再实现 next_page。capabilities 明确支持的页面、商品身份、品牌与系列识别、图片角色和字段完整度。模型辅助的相关性判断由独立 pi 节点执行，不藏在采集适配器内部。

商品主键使用 platform＋entity_type＋source_id；无法可靠提取 source_id 时使用规范 URL 哈希，并记录身份识别方式。采集前后核对最终 URL、商品 ID 和页面主体，避免混入推荐商品或导航到另一款商品。

图片记录 source_url、页面 URL、商品与变体 ID、角色、DOM 或响应来源、页面序号、尺寸、内容哈希、抓取时间、适配器版本、缺失项。长图切片额外保留 parent_asset_id 与裁切坐标。下载后验证文件类型与尺寸，分别执行精确去重和近似去重；相似图保留来源关联，避免删掉真实的变体差异。

## 浏览器后端取舍

浏览器后端使用 Playwright Python 控制 Chromium，按需通过底层 CDP 读取页面与网络事件。账号采用独立持久 profile，所有浏览器入口先经过统一保护。平台适配器在本项目中独立实现和测试；每个平台明确支持的页面类型与字段，不以一套选择器覆盖所有站点。

Playwright 可以通过 connect_over_cdp 接入 Chromium，但官方明确说明该方式相较原生 Playwright 协议连接的保真度较低。自行启动的浏览器优先使用原生控制；附着现有浏览器时单独验收会话、下载与事件能力。[Playwright BrowserType](https://playwright.dev/python/docs/api/class-browsertype)

# 账号保护与采集恢复

账号保护位于工具执行边界，适用于任务入口、平台适配器和浏览器底层操作；Agent 与生成的 skill 均无权清除熔断或扩大执行预算。

建议初始保护配置为：受保护操作启动间隔至少 5 秒、列表单次最多 3 页、浏览器批次最多 60 次操作和 10 分钟、每小时最多 120 次受保护操作。它们是待调试的本地预算，不是平台公布的安全阈值。一次操作按工具入口计数，导航、点击、翻页、脚本读取都分别记账；站点触发的网络请求另行观测，媒体下载另设流量限制。学习轮次、pi 模型轮次与浏览器操作次数分别计数，切换商品不清空账号预算。

| 控制 | 设计 |
| --- | --- |
| 登录态 | 每个平台与账号使用独立的持久 profile，Cookie 留在浏览器服务 |
| 任务互斥 | 同一平台账号共享租约；多 worker 时使用数据库租约和 fencing token |
| 跨任务预算 | 所有入口先检查预算，重试与继续同样计数 |
| 风险检测 | 登录失效、验证码、访问频繁、账号异常及相关站点请求 403/429 |
| 熔断 | 立即暂停该账号全部采集，保留已完成的商品和图片 |
| 恢复 | 人工处理后复核页面、冷却时间和租约，再显式恢复任务 |
| 缓存 | 优先复用已采素材；更新时保留新旧快照与来源 |
| 失败保护 | 无法确认页面安全状态时暂停，不能默认正常 |

普通网络失败可以有限重试；风控、登录与验证错误不会进入自动刷新重试。图片 CDN 单项失败记录为媒体缺失，不能一律等同于账号异常。主文档和业务数据请求需要与 CDN 请求分类。

实现中只允许一个持有租约的执行者操作目标账号。任务崩溃时旧执行者即使恢复，也必须凭最新租约令牌通过保护检查，防止两个进程同时继续。账号锁以已登记的平台账号引用为键，profile 只是运行载体；同一账号若存在多个 profile，仍须共享同一个锁与预算。未知登录身份先核对再运行。账号标识与 profile 的映射由浏览器服务保存，不进入模型上下文。模型分析与等待用户期间释放浏览器执行租约，下一次操作重新检查账号状态；同一任务仍受跨轮共享预算限制。

# 一个种子商品加五个参考商品的学习循环

## 学习单位与参考选择

用户提供的商品是 seed，reference_count 默认 5，max_learning_products 默认 6。先完成种子采集与观察并建立 S0，再串行处理 R1 至 R5，形成 S1 至 S5。参考必须是不同商品，不按图片张数、同款颜色或重复 URL 凑数。有效学习商品数、候选尝试数、发现页数、网络重试和模型请求分别计数与限制。

参考优先级是同系列同品类 → 同店铺同品牌同品类 → 品牌其他系列的同品类。Agent 可以自主扩大品牌内的候选发现范围，不逐链接要求用户批准。品牌或品类不明、推荐位混入其他品牌、商品重复、图片不足等情况，记录排除原因并在预算内替换；无法找到五个合格商品时保留已完成结果，进入 needs_evidence，通知用户，不伪造完整度。

reference_count 决定需要提交的参考轮数，max_learning_products 是含种子在内的有效商品上限，启动时要求上限至少为 reference_count＋1。只提高上限不会自动多采或改变完成条件；额外补样需在配置中明确目标轮数或补样阶段，并继续受累计预算控制。扩大品牌范围指扩大候选来源，不自动全品牌抓取或切换品类。同款、多角度、重复图片与拍摄组分别统计，但不增加独立商品支持数。

## 每一轮的固定步骤

| 步骤 | 执行者 | 结果 |
| --- | --- | --- |
| 发现与选择 | Python 枚举候选；需语义判断时进入 pi 节点 | 候选来源、品牌品类、入选理由与替换记录 |
| 受保护采集 | Python 浏览器工具 | 商品身份、原图、详情模块、页面顺序与缺失项 |
| 独立观察 | pi 视觉节点 | 先按图片描述事实，不预先灌入希望它验证的结论 |
| 与当前规则比较 | pi 比较节点 | 对已有规则逐条输出支持、冲突、无关或未知 |
| 修正规则 | pi 归纳节点 | 保留、收窄、拆分子风格、增加例外、撤回或新增 |
| 代码校验并保存 | Python | 证据引用、独立商品计数、完整 RoundRecord 与新规则快照 |

一轮从 observation 进入 comparison，再进入 revision，禁止把同一段“看起来一致”的回答直接当作三步完成。模型可以得出反例和规则撤回，系统不要求每一轮都更加一致。每个模型节点单独受 pi 预算控制；它的内部轮次数不改变参考商品编号。

## 循环状态与结束条件

每个 LearningRoundRecord 保存 round_index、reference_product_id、candidate_reason、asset_bundle_id、observation_set_id、input_style_snapshot、comparison_ref、output_style_snapshot、rule_diff、errors、usage 和 status。仅当观察、比较、修正及 Schema 校验全部保存成功，才提交该轮并将 completed_reference_count 加一。

恢复时从最后已提交轮次继续；采集失败可以替换参考商品，模型失败只重试该模型阶段。重复恢复不新增同一个商品的支持计数，不重新初始化 S0，也不从第一轮再次付费运行。

提交参考轮数达到 reference_count 后汇总。商品不足时产物完整度记为 coverage=partial，pi 阶段返回 status=needs_input、reason=needs_evidence；预算不足返回 budget_exceeded，协调器映射到 waiting_input 及相应 waiting_reason。风格冲突保留反例并优先收窄条件或拆分子风格；没有有效规则时等待补证据，不无限循环。轮次完成与规则质量分别判断。

汇总规则按品牌通用视觉、品类专属和任务配方三层组织，分别覆盖商品设计、摄影美工、版式、详情组织和穿搭。跨品类共性暂存 candidate，不因同一品牌就认定已经验证通用。

## 学习与迁移验证分开

商品美工与详情页的种子及五个参考都属于学习样本；冻结最终候选风格与 skill 后，在未参与学习的目标商品上实际执行，检查商品保真和视觉语言。新款概念依据未用于学习的设计简报验收，检查设计约束与概念差异，不强制要求已有目标商品图。两类结果分别记录为商品迁移验证和设计任务验证。

商品美工或详情页缺少目标图时，进入 waiting_input 并设置 waiting_reason=target_input；新款缺少品类或设计简报时设置 design_brief。保存候选 skill 并通知补充，不用学习样本冒充独立验证。若将测试目标的反馈纳入规则学习，则生成新候选版本，并标记该目标已参与修订。

```text
preflight(request, resolved_config)
S = pi_run("initialize_style", pi_run("observe_seed", protected_collect(seed)))
for round_index in 1..reference_count:  # 默认五轮
    product = choose_distinct_reference(scope, remaining_budget)
    observation = pi_run("observe_product", protected_collect(product))
    comparison = pi_run("compare_style", S, observation)
    next_S = pi_run("revise_style", S, comparison)
    commit_round_atomically(round_index, next_S)
    S = next_S
skill = package_and_freeze(pi_run("author_skill", summarize_style(S)))
loaded_skill = load_and_validate(skill)
wait_if_required_task_inputs_missing(mode)
outputs = execute_via_pi(loaded_skill, task_inputs)
review = freeze_review(outputs, execution_receipt)
enqueue_notification(review)
wait_for_user_decision(review)
```

以上是业务伪代码，默认 reference_count 为 5。summarize_style 如需模型，内部也调用 pi；选择参考时的语义判断同样经过 pi。preflight、参数校验、轮次提交、打包、文件加载、等待和通知等确定性步骤直接由 Python 执行。

# 视觉萃取工作流

## 素材整理

先按商品和页面模块整理，再按视觉用途分组。建议区分商品整体图、细节图、场景图、模特穿搭图、信息图、完整页面截图。整页截图用于分析顺序，单图用于分析视觉规律。背景、网页 UI 和商品设计分别记录。

保留原始图片与派生图片的关系。去重、裁切、OCR 均生成新资产记录，不能覆盖原图。无模型图片操作直接执行；大模型 OCR、语义分类或模型分割等辅助若启用，必须纳入 pi 控制的模型节点或受控模型工具，并记录模型、预算与产物。样本不足按参考发现范围补采，达到预算后明确暂停。

## 单图观察

由 pi 视觉观察节点逐图或按受控小批次调用多模态模型，输出结构化 Observation；不通过 LangChain 独立发起模型请求。模型分析覆盖以下维度：

- 商品设计：品类、轮廓、比例、可见结构、装饰、纹样。

- 视觉表现：主体位置、占比、视角、裁切、背景、色彩关系、光影和表面观感。

- 页面表达：文字层级、图文关系、信息密度、模块功能和阅读顺序。

- 穿搭造型：上下装关系、松量与长度、叠穿、配色呼应、鞋包配饰、穿着方式与姿态。

- 不确定项：图片无法确定的成分、工艺、实际尺寸、未展示结构。

模型描述必须关联 asset_id，必要时关联图片区域。观察事实、解释性判断和制作建议分别保存。看起来像皮革、哑光或某种布光，并不能据此确认材料成分或原作者的操作参数。

## 跨图归纳

按“同一视觉子风格＋任务类型”归纳，避免把白底图、运动场景与详情排版混成平均风格。pi 可调用查看参考、查询观察、统计支持商品、检查反例等工具，提出规则。

每条规则包含适用任务、前置条件、可迁移做法、支持证据、反例、覆盖商品与拍摄组数量、例外和验证状态。重复图片不能增加独立支持数量；十张同款图仍可能只有一个独立商品样本。

规则验证由 Python 检查 Schema、证据引用与商品计数，语义复核由 pi 评估节点执行，最终审美和商品保真交由用户确认。Pydantic 保证结构可解析，无法证明审美归纳正确。所有生成内容先通过 Pydantic 校验；修复失败时有限地回到同一个 pi 阶段，不再启动第二套模型循环。

## 制作配方与验证

规则须进一步转成操作：如何判断新商品 → 选择哪种画面类型 → 选择参考 → 设置保留项与可变项 → 形成生成参数 → 检查结果。

举例：“主体突出”可以编译为“先确认轮廓是否完整；结合目标商品颜色选背景对比；Logo 与纹样区域列入保留项；按画面比例设置主体占比；生成后检查是否裁掉关键部件”。具体比例来自样本或任务配置，不能凭空当作品牌规范。

完整链路为：启动检查 → 种子观察 → 五轮参考学习 → 分层风格与配方 → 候选 skill 冻结 → 从包实际加载 → 按模式准备任务输入 → 实际出图 → 检查与有限返工 → 通知 → 用户确认。导出文件、模型评分、通知送达或阶段退出都不能单独标记完整业务任务成功。

# 数据契约与风格包

所有跨模块结果以版本化 Schema 交换。图片文件留在文件或对象存储；Graph state 与 pi 上下文使用资产 ID、小型预览和必要字段。

| 对象 | 核心内容 |
| --- | --- |
| LearningRequest | 种子 URL、目标图可选、reference_count=5、范围、任务模式、预算与通知配置 |
| CandidateSet | 候选 URL、品牌品类、去重身份、选择理由、排除与替换记录 |
| AssetBundle | 商品身份、原图、页面模块、来源、顺序、下载状态和缺失项 |
| ObservationSet | 单图事实、区域、解释、未知项、pi 阶段及真实模型记录 |
| LearningRoundRecord | 参考序号、商品、输入规则、比较、修订差异、输出规则快照与预算 |
| StyleSpec 与 RecipeSet | 三层规则、五个风格维度、证据反例、适用范围、具体操作与检查项 |
| SkillPackage 与 SkillLoadReceipt | 不可变包、文件清单、哈希、工具依赖及实际加载结果 |
| GenerationRun | 实际加载包哈希、目标图、参考角色、真实模型与参数、费用和输出 |
| ReviewBundle 与 ReviewRequest | 可复核交付快照、关联版本、摘要、待确认事项与审核状态 |
| Notification 与 ReviewDecision | 通道、投递状态、outbox 幂等键；用户身份、决定、反馈与时间 |

建议的风格规则示例：

```json
{
  "schema_version": "2.0",
  "style_id": "style_demo",
  "candidate_version": "0.1.0",
  "scope": {"brand": "demo", "category": "footwear"},
  "learning": {
    "seed_product_id": "seed_01",
    "requested_reference_count": 5,
    "completed_reference_count": 5,
    "round_record_ids": ["round_1", "round_2", "round_3", "round_4", "round_5"]
  },
  "layers": ["brand_visual", "category", "task_recipe"],
  "rules": [{
    "id": "r01",
    "layer": "brand_visual",
    "dimension": "composition",
    "when": "展示单件商品整体轮廓",
    "instruction": "保留轮廓并按目标商品颜色选择背景对比",
    "evidence_asset_ids": ["asset_seed", "asset_r1"],
    "support_product_ids": ["seed_01", "ref_01"],
    "counterexample_asset_ids": ["asset_r3"],
    "exceptions": ["细节特写允许局部裁切"],
    "transfer_status": "unvalidated"
  }],
  "cross_category_status": "candidate"
}
```

上述为数据形式示例，不代表已从某个品牌获得该规则。规则 ID 与资产引用必须可解析；支持率只在明确的样本范围内计算，不能用模型自报 confidence 代替准确率。

本地业务表包含 jobs、stage_runs、learning_rounds、collection_items、assets、observations、style_snapshots、skill_artifacts、generation_runs、tool_ledger、review_bundles、review_requests、review_decisions、notification_outbox 和 notification_attempts。业务数据与 LangGraph checkpoint 分开管理。skill_artifacts 和 review_bundles 按内容哈希不可变存储，用户确认是独立记录；确认时不修改已执行包的内容和哈希。

# LangGraph 节点与 pi 执行边界

## 三层职责

| 层次 | 职责 | 执行边界 |
| --- | --- | --- |
| LangGraph | 全局业务状态、五个参考的串行循环、恢复、等待与用户决定路由 | 不直接创建另一套模型 Agent 循环 |
| pi | 所有模型节点的请求与工具循环、局部上下文、结束条件和预算入口 | 视觉、推理、skill 文案、生成、评估均经过统一执行器 |
| LangChain | 工具和检索适配、可复用提示词设施 | 模型适配如使用，必须由 pi 阶段驱动和统一计费，不能绕过执行器 |
| Python 工具 | 采集、下载、处理、校验、存储、渲染与通知 | 无模型直接执行；包含模型的工具仅接受有效 pi 阶段授权 |

pi 使用 Agent Core，在本地 Node.js 子进程内封装循环；Python 负责程序入口、LangGraph、SQLite、资产、skill loader 和审核。两进程使用本项目固定 JSONL 协议，只有一个阶段结果入口和一套预算账本；不同时维护多种执行模式。Agent Core 与 Python 间的模型、消息和工具数据均显式转换。[pi Agent Core](https://github.com/earendil-works/pi/tree/main/packages/agent)

所有模型请求，包括单图观察、参考选择的语义判断、规则比较与修订、配方与文案生成、目标分析、图片生成及质量评估，必须具备有效的 stage_run_id 和预算。对话与视觉理解通过 pi 的模型适配执行；图像生成或编辑等后端通过 pi 受控工具执行并计入同一账本。LangChain Python 模型对象不能直接传入 pi；如复用 Python 模型适配，必须显式注册为受控工具或提供协议转换，禁止在工具内部隐藏递归 Agent。上下文摘要、模型回退和重试产生的请求同样计数。

## 推荐节点

| 节点 | 执行方式 | 输出 |
| --- | --- | --- |
| validate_request 与 collect_seed | Python 校验及受保护采集 | 种子素材与任务配置 |
| observe_seed 与 initialize_style | 分别进入 pi 视觉与归纳 loop | 种子观察与初始规则快照 S0 |
| discover_reference | Python 枚举；语义选取通过 pi loop | 一个合格且未重复的参考商品 |
| collect_reference 与 prepare_assets | Python 确定性工具 | 本轮素材及来源 |
| observe_reference | pi 视觉 loop | 本轮独立观察 |
| compare_and_revise | pi loop，按比较和修订阶段分别提交 | 本轮支持、冲突、规则差异 |
| commit_round 与 route_next_reference | Python | 原子提交轮记录；不足五轮则继续 |
| synthesize_style 与 build_recipes | pi loop | 三层风格、任务配方与内容 |
| author_skill | pi loop | 受控模板下的 skill 文案与提示词 |
| package_skill 与 load_skill | Python | 不可变包、依赖检查与加载回执 |
| analyze_target 与 plan_generation | pi loop | 从已加载 skill 得到的执行计划 |
| generate_image | pi loop 调用受控生成或编辑工具 | 真实输出与外部执行记录 |
| render_layout 与 check_files | Python | 排版、文案与文件完整性结果 |
| evaluate_outputs 与 revise_content | pi loop | 语义评估、失败原因或返工方案 |
| build_review 与 notify_user | Python | 审核快照、通知 outbox 与投递结果 |
| wait_for_user 与 finalize | LangGraph 等待，Python 校验用户决定 | 通过、修改、拒绝或继续等待 |

默认完整任务必须经历学习、skill 封装、skill 实际加载、出图和用户确认。已有 skill 可跳过学习，但仍按固定版本实际执行并等待确认。纯导出模式只作为显式阶段性交付，不满足“skill 已实际使用”的完整要求。自动生成返工初始最多 2 轮、可配置；达到上限转待审核，不以无限重试追求评分。用户提出修改后创建新的有限预算执行，不重置已经发生的累计费用。

顶层图分为 learning、skill_build、generation 和 review 四个子流程。LangGraph 的参考商品循环默认五轮，每轮内部按观察、比较、修订调用独立 pi 阶段；单个 pi 阶段的模型轮数可以是一轮或多轮，不强制所有任务循环固定次数。模型节点、非模型工具、等待节点分别设恢复边界，失败只回到必要步骤。

## pi 节点协议

以下为需要自行实现的业务协议，不是 pi 原生 HTTP API：

```json
{
  "protocol_version": "1",
  "job_id": "job_001",
  "stage_run_id": "job_001_round_2_compare",
  "task": "compare_style",
  "reference_round": 2,
  "input_refs": ["style_snapshot_1", "observations_ref_2"],
  "loaded_skill_ref": null,
  "allowed_tools": ["assets.inspect", "observations.query", "rules.check_evidence"],
  "budget": {
    "max_turns": 8,
    "max_model_requests": 12,
    "max_tool_calls": 20,
    "timeout_seconds": 180
  },
  "job_budget_ref": "budget_job_001",
  "output_schema": "StyleComparison@2"
}
```

业务协议还支持 start、event、cancel、result 和 health 记录，均用请求 ID 与 stage_run_id 关联；stdout 只传协议，诊断写 stderr。result 返回 status、result_ref、usage、trace_ref、error_code 和 budget_remaining，状态包括 succeeded、needs_input、budget_exceeded、failed、cancelled。示例预算是执行器配置而非 pi 原生参数；实际任务必须配置输入输出 token 上限、费用或请求上限、单工具超时。未知单价时仍记录 token、图片张数和请求量，不能填成零成本。生成阶段必须提供 loaded_skill_ref 和加载回执哈希；尚未加载或哈希不匹配时拒绝进入生成工具。费用或请求上限从任务配置解析为实际执行预算，示例中未列出的字段不能被解释成无限额度。

## pi loop 的控制实现

```text
校验阶段输入和可用资源
→ 生成阶段额外核对已加载 skill 与包哈希
→ 检查任务剩余预算并分配阶段预算
→ pi 请求模型
→ 若要求工具则检查白名单 账号保护 幂等键和工具预算
→ 执行工具并写账本
→ 将结果返回 pi 决定继续或完成
→ 校验结构与产物并提交阶段结果
```

实现分别使用请求边界包装、工具前后钩子、轮次结束控制与取消信号。pi 源码提供 prepareRequest、beforeToolCall、afterToolCall、finishTurn 与 abort 等机制；请求数、时长、token、费用预留和跨阶段总预算需要在本项目中实现，不能只依赖模型遵守提示词。[pi Agent 源码](https://github.com/earendil-works/pi/blob/main/packages/agent/src/agent.ts)、[循环实现](https://github.com/earendil-works/pi/blob/main/packages/agent/src/agent-loop.ts)

模型调用前先原子预留额度，完成后结算实际用量；生成工具、摘要与重试也从同一任务账本扣减。错误、取消与超预算都停止新增模型和工具请求。外部任务已经提交时，取消不保证撤销远端执行或费用，须保存 operation_id 或 uncertain 状态。

结束条件是合法结构化结果与依赖产物已经校验，或明确的错误、超时、取消、超预算。结果格式错误可以在剩余预算内回到同一个 pi 阶段修复；不能因 Agent 声称完成或循环退出就登记业务成功。节点之间不递归创建 Agent，首版无并发模型制作任务。

Python 启动子进程后先校验 protocol_version、工具注册和模型能力，再提交阶段任务。stage_run_id 与请求 ID 关联 start、event、cancel 和唯一 result；部分文字、工具结束或模型循环结束只作为事件，只有经过结构与产物检查的 result 才能提交业务阶段。子进程异常退出先保存已知账本与外部任务状态，再按稳定阶段 ID 恢复，不直接重发付费生成。

# 状态持久化与幂等恢复

Graph state 保存 job_id、mode、seed_product_id、candidate_pool_ref、completed_reference_count、current_round、round_record_refs、current_style_snapshot、candidate_skill_id、loaded_skill_hash、target_asset_ids、generation_run_ids、review_bundle_id、review_request_id、notification_status、generation_acceptance_status、skill_acceptance_status、budget_remaining、resolved_config_ref、job_status、waiting_reason 和 needs_attention。完整模型消息与大文件放入阶段记录和资产存储，等待目标图与等待结果确认使用不同状态。

LangGraph 的 checkpoint 主要位于 super-step 边界；节点内部长时间运行的 pi 循环不会自动获得逐工具恢复。节点重试或中断恢复可能从函数开头执行，因此外部动作需要幂等设计。[LangGraph Graph API](https://docs.langchain.com/oss/python/langgraph/graph-api)

| 层次 | 恢复设计 |
| --- | --- |
| Graph | 持久 checkpointer 与稳定 thread_id，保存各阶段引用和等待原因 |
| 学习轮次 | 独立商品、规则前后快照和 RoundRecord 原子提交，提交后才增加轮计数 |
| pi 阶段 | 稳定 stage_run_id 关联输入哈希、局部记录、结果和用量 |
| 工具调用 | 账本记录幂等键、请求状态、外部 operation_id 与产物 |
| 文件与 skill | 临时写入、校验、原子提交；登记不可变文件或包哈希 |
| 审核快照 | 固定 skill、目标、生成结果、记录和摘要，提交后不可原地改变 |
| 通知 | outbox 与审核快照同事务创建；只重试未确认投递的通知 |
| 用户决定 | 按 review_request_id、快照哈希和用户身份原子登记，重复决定不重复执行 |

同一逻辑步骤的重试沿用稳定 stage_run_id；输入、模型或规则版本发生变化时创建新阶段。幂等键可由 job_id、阶段、输入哈希、版本、输出槽位和变体编号组成。用户主动要求新的候选时使用新变体编号，避免错误命中旧结果。

生图提交前登记 pending，收到响应后立即保存外部任务 ID。进程在远端已接收、但本地尚未保存任务 ID 时崩溃，可能产生不确定结果；供应商不支持幂等或按请求查询时，记录 uncertain 并复核，不能盲目重提造成重复费用。这套设计不承诺跨系统严格 exactly-once。

登录验证、缺任务素材、证据不足、预算耗尽和外部执行结果不明统一进入 waiting_input，以 waiting_reason 区分。用户处理后用同一 thread_id 和 Command 恢复；恢复前重新检查账号状态、缺失输入和预算。仅执行未完成阶段，不清空已有费用和计数。等待结果确认使用独立 waiting_confirmation，普通 resume 不能代替审核决定。[LangGraph Interrupts](https://docs.langchain.com/oss/python/langgraph/interrupts)

LangGraph 状态与数据库业务记录决定可运行阶段，pi 会话只作为局部执行记录。复用 pi 会话先核对 stage_run_id 和输入哈希；skill 实际加载验证使用新局部上下文，不能把萃取阶段的私有上下文隐式带入生成。等待期间进程退出后仍可恢复；终端断开或通知失败不会把 waiting_confirmation 改成 completed。

# 图片生成与详情页制作

## 从风格包形成生成计划

生成必须从 SkillLoadReceipt 开始。pi 目标分析节点读取新商品图，生成规划节点只使用已加载包中的规则、配方、参考与本次用户要求；不能用萃取上下文里未打包的规则补齐缺失能力。参考图片明确角色：目标商品用于保真，其余分别用于光影、背景、构图或版式。计划记录 applied_rule_ids、recipe_id、reference_asset_ids 及模型能力要求，校验比例、数量和参数后再提交。 存在多个子风格时按任务类型与种子对应的视觉子集选择，并记录 substyle_id；无法匹配时等待用户补充或选择，不把不同子风格平均混用。

检索起步采用品类、任务、子风格等结构化过滤；案例变多后再加入向量相似检索。用于检索的向量与 IP-Adapter 等生成条件特征分别保存，不能互相替代。IP-Adapter 的使用依赖兼容的管线与权重。[Diffusers IP-Adapter](https://huggingface.co/docs/diffusers/using-diffusers/ip_adapter)

## 两种主要生成策略

| 模式 | 首版执行 | 核心验收 |
| --- | --- | --- |
| 商品美工 | pi 调用受控工具保留原主体、生成或编辑背景和阴影，再排版 | 结构、颜色、纹样、标识保留；视觉语言符合所选配方 |
| 新款概念 | pi 按加载的设计规则与用户允许的变化生成 | 设计约束、风格延续和指定结构变化 |
| 详情页 | pi 规划模块与视觉素材，Python 模板渲染准确文案和顺序 | 商品正确、参数有来源、模块可编辑和文字可读 |
| 穿搭与造型知识 | 纳入规则与配方，基础搭配方案可由 pi 生成 | 规则有证据、适用条件清楚；精确换装与姿势变换留作后续能力 |

保留原主体的合成能降低重新生成商品细节的风险，但不能凭空生成新的背面、视角或真实褶皱；需要额外商品图、专用编辑或模型能力。新款概念图也不能直接替代可生产的版型与工艺文件。

详情页由 pi 根据实际加载的 skill 生成模块计划与必要文案，再由 pi 受控生成工具产出模块素材，Python 模板渲染标题、卖点、尺寸与规格。文字来源标记为用户提供、已确认商品信息或待确认；缺参数时明确留缺。模板、模块数据和最终图片一并保存，首版不承诺 PSD 或任意图层格式。

## 质量检查与有限返工

Python 检查格式、尺寸、文件完整性、模板溢出与文字数据；pi 评估节点检查风格、商品保真、人体、版式和任务遵循，使用独立评估上下文，引用实际输出与原商品。严重结构、颜色、纹样或标识错误属于硬失败。自动检查通过仅表示可提交审核，最终审美与商品可用性由用户确认。

失败按 task-input、reference-selection、generation-plan、image-slot、layout 或 skill-content 分类。任务输入、参考子集、输出提示词、局部构图或图片槽位调整只创建新 GenerationRun；包内规则、配方、提示词模板和资产发生变化才生成新 skill。自动返工达到上限后保留候选与问题清单，进入用户处理；没有有效图片时发送失败报告，不登记执行验证成功。模型评分不自动晋升正式规则或案例。

# 完整 skill 生成与实际执行

采用通用视觉执行框架管理多个风格包，每次默认完整任务输出一个可独立装载的风格 skill 包。pi 负责规则、配方、提示词和 SKILL.md 内容生成；Python 使用固定模板编译、校验引用、复制素材并打包。生成的 skill 在受控工具范围内先进行内部试运行，再提交用户确认，不要求用户在实际出图前额外审批一次。

```text
visual-style-skill/
├── SKILL.md
├── manifest.json
├── references/
│   ├── style-spec.json
│   ├── recipes.json
│   ├── prompt-templates.md
│   └── qa-rules.json
├── assets/
│   ├── reference-index.json
│   └── references/
├── evidence/
│   ├── learning-summary.json
│   └── round-record-index.json
└── examples/
    └── usage.json

job-artifacts/
├── execution/skill-load-receipt.json
├── execution/generation-runs.json
├── outputs/
├── review/review-bundle.json
└── review/decision.json
```

SKILL.md 包含触发条件、输入、规则与配方选择、工具调用、生成步骤、检查和失败处理。manifest 包含 schema_version、skill_version、style_snapshot、支持品类与任务、工具协议、模型能力、入口与素材路径、文件清单及文件哈希。归档包的 archive_sha256 在外部注册表登记，避免包哈希自引用。执行记录与用户确认放在包外，确保审核和试运行不会改变已经加载的包。LoRA 如启用，额外登记兼容基础模型和适配器引用。

本地包内附带实际参考素材与稳定的相对路径，loader 检查路径、文件类型、内容哈希及来源索引，再按模型接口上传或解析可访问地址。运行时必须真实传入图片内容或有效地址，仅在提示词中写文件名不算传图。短期签名地址在执行时生成，不固化为长期依赖；失效时更新解析结果，不修改不可变包。

skill loader 是框架明确实现的组件，明确实现包入口、规则、素材与工具依赖的解析。生成内容被装入固定信任模板，网页与 OCR 内容属于参考数据；候选 skill 不能扩大工具权限、修改账号预算、切换通知接收者或执行任意生成脚本。依赖工具由框架注册，加载校验不会从陌生包自动安装并执行代码。

## 从新生成的 skill 实际出图

| 步骤 | 实际动作 | 可核对证据 |
| --- | --- | --- |
| 冻结候选包 | 完成文件写入与打包，外部登记 skill_id、版本和 archive_sha256 | SkillArtifact |
| 重新加载 | Python loader 从该包读取入口、规则、配方与素材，校验依赖 | SkillLoadReceipt 与逐文件校验结果 |
| 建立执行上下文 | 使用新 pi 上下文，注入已加载内容与本次目标商品 | loaded_skill_hash 与上下文资源清单 |
| 规划和调用 | pi 依据加载内容选择规则和参考，通过受控工具真实调用模型 | applied_rule_ids、模型调用与工具账本 |
| 保存输出并检查 | 保存真实图片、参数、尺寸、哈希与模型响应 | GenerationRun 与 QA 结果 |
| 形成审核快照 | 固定包、目标、图像、记录与问题清单 | ReviewBundle |

仅写出 SKILL.md、生成提示词、通过 Schema、完成 dry-run 或直接使用萃取内存出图，都不能证明 skill 已使用。必须记录从包加载的回执、包哈希、至少一次真实模型调用及有效输出。mock 明确标识，真实执行前不设置 execution_validated。任务素材缺失按 mode 等待；商品迁移验证不得使用学习样本。

任务级提示词、包内参考资产的允许子集和某张输出的构图调整，可复用同一个不可变 skill 并创建新 GenerationRun；包内提示词模板、规则、配方或资产改变时创建新包，再加载、出图和审核。用户决定写入外部记录，不修改包内 manifest。单次图片接受与规则包验证分别登记；LoRA 推理适配作为后续可选模型工具。

# 通知与用户确认闭环

## 通知事件与通道

系统在可审核结果、缺少目标商品、缺少参考证据、登录验证、预算耗尽和执行失败时通知用户；日常逐工具进度写入本地任务页，不逐条发送飞书消息。默认具备本地待确认页与终端入口，系统通知作为本地增强；配置飞书 CLI 后可向当前用户的已登记接收身份发送摘要、预览及审核入口。收件人由用户配置和认证身份确定，不由模型推断。

飞书适配器负责检查 CLI 可用性与登录状态、发送消息及必要的预览附件，返回 provider_message_id 或明确错误。首版采用“通知后回本地确认”的方式即可；飞书消息回复或卡片按钮作为后续回调适配，不能假设已有原生确认能力。手机不能访问电脑 localhost 时，消息包含可查看的附件与任务标识，并明确需回电脑确认；不为此默认暴露本地服务到公网。

通知从结构化 ReviewBundle 使用确定性模板生成，不需要额外模型调用。若启用模型摘要，该节点必须经过 pi，并受预算限制；即使摘要失败，也能回退到包含原始事实、问题和审核入口的固定通知模板。

## 先冻结审核内容再投递

生成与检查完成后，先创建不可变 ReviewBundle，至少固定 skill_id、skill_version、archive_sha256、目标图、生成记录、输出图片哈希、五轮学习摘要、问题清单和费用用量；再创建 ReviewRequest，并在同一数据库事务中写入 notification_outbox。事务提交后才能发送通知，确保用户看到的内容有对应的可确认快照。 审核请求同时声明可接受的 scope（generation 或 skill）及其验证范围，默认只请求本次图片的接受；长期包接受是同一表单中的可选决定。

ReviewRequest 状态为 pending、approved、changes_requested、rejected、superseded 或 cancelled；通知状态独立为 pending、sent、failed 或 uncertain。任务在 waiting_confirmation 等待用户。消息送达、模型评分通过、用户打开预览、等待超时和进程重启都不会自动产生 approved。

通知适配器的业务接口为 notify.send(event_type, review_request_id, review_bundle_hash, recipient_ref, preview_refs, review_url)。这些是待实现的项目接口，不是飞书 CLI 的现成命令名称。飞书鉴权和 token 保留在本地配置或 CLI 凭据存储，模型只接触接收者引用。

## 用户如何确认

首版通过本地审核页按钮或受控 CLI 输入提交 approve、request_changes 或 reject。请求携带 review_request_id、review_bundle_hash、用户身份、scope 与所选 output_ids；修改请求还包含 feedback。服务端校验本地认证、当前待审核版本和快照，再以事务写入 ReviewDecision。模型或生成内容无权调用批准接口；普通 resume 只能恢复任务，不能代替审核决定。 scope 默认为 generation；scope=skill 只登记该固定包及其已声明范围的接受，不能扩大验证品类或来源覆盖。

| 用户决定 | 系统行为 |
| --- | --- |
| 通过全部或所选图片 | 记录接受的输出、执行快照与固定 skill 哈希；仅确认本次任务结果 |
| 同时明确接受当前 skill | 以同一次审核表单中的 scope=skill 记录包接受状态，可设为后续默认版本，不另增必需确认步骤 |
| 修改任务或图片，不改包内内容 | 复用 skill，创建新 GenerationRun 和审核快照 |
| 修改包内规则或模板 | 创建新 skill 版本，重新加载、实际执行并审核 |
| 拒绝 | 审核记 rejected，制作任务以 user_rejected 原因取消；保留记录 |
| 暂未回复 | 保留 waiting_confirmation，不追加模型调用，不重置预算 |

决定默认 scope=generation，明确选择接受 skill 时才写入包接受记录与默认版本指针。图像已接受不等于品牌泛化能力已验证，规则验证范围仍由样本与测试记录决定。同一审核重复提交按幂等处理；新审核取代旧审核，旧回复只留审计，不能确认新结果。已知质量问题即使被用户接受也保留原检查结论与接受说明，不改写成检测通过。

```mermaid
flowchart TD
    A["真实出图与检查完成"] --> B["冻结 ReviewBundle"]
    B --> C["事务创建审核请求与通知 outbox"]
    C --> D["发送通知"]
    D --> E["等待确认并释放 worker"]
    E -- "当前版本通过" --> F["登记确认和交付"]
    E -- "修改意见" --> G{"规则或素材是否改变"}
    G -- "否" --> H["同一 skill 生成新候选"]
    G -- "是" --> I["编译新 skill 再实际加载"]
    H --> A
    I --> A
    E -- "拒绝" --> J["记录原因并停止"]
    D -- "失败或结果不明" --> K["本地保留待审核和投递记录"]
    K --> E
```

## 投递失败与重启恢复

outbox 使用事件类型、review_request_id 和通道组成稳定幂等键，并记录每次发送。发送失败只重试通知，不重跑采集、学习或生图。结果不明时先按 provider_message_id 或可用查询能力核对；服务不支持查询或幂等时保留 uncertain，不能保证外部消息严格只发送一次，但重复消息仍指向同一审核。

通知失败不删除审核请求，用户可从本地待办入口确认。未配置飞书时明确记录 channel_not_configured，并使用本地通道；需要外部通知的运行配置必须先完成通道连通测试。通知与模型调用分别计算重试次数，通知不能触发模型预算重置，也不自动创建定时催办。

# 交付物与完成判定

| 交付物 | 必需内容 |
| --- | --- |
| 完整 skill 包 | SKILL.md、manifest、三层风格规则、配方、提示词、检查规则、实际参考素材与证据索引 |
| 学习数据 | 一个种子及五个独立参考的身份、来源、五轮比较、例外、规则变化和覆盖范围 |
| 成图与排版数据 | 真实生成图片、必要的模块数据、模板引用及可用预览 |
| 执行记录 | 实际加载回执、包哈希、目标图、所用规则、模型、参数、工具、用量、错误和返工 |
| 确认记录 | 当前审核快照、通知投递状态、用户决定、选中输出、反馈和时间 |

默认完整任务 completed 要求：约定学习轮次和范围已登记；完整 skill 已冻结并实际加载；存在当前模式的有效真实生成结果与执行记录；当前审核快照被用户明确接受。scope=generation 足以完成当前制作任务，不强制批准该包的长期通用能力。参考不足时可由用户明确接受较小范围，但必须另记 effective_reference_count、scope_exception 和原因，不能冒充标准五参考学习已完成。

候选 skill 先内部试运行再提交用户确认。包接受状态与本次图片接受状态分别存储；后续默认包指针仅指向用户明确接受的包。通过固定哈希、依赖版本和执行记录可重放方法，但远端模型更新或随机生成可能使图片不完全一致，不能承诺像素级复现。

# 闭环检查与运行边界

当前方案在设计层面覆盖输入、学习、skill 封装、实际执行、交付、用户反馈与版本修订。框架搭建验证流程与恢复，真实平台和模型测试验证效果；两种完成状态分别记录，不能互相替代。

## 启动前检查与输入契约

每个真实任务先冻结 ResolvedConfig 并通过 preflight。框架可先用 fixture 与 mock 运行；未配置真实服务时明确停在模拟或待配置状态，不能把空结果当作真实成功。

| 配置或输入 | 必须明确的内容 | 缺少时的行为 |
| --- | --- | --- |
| 学习范围 | 种子 URL、品牌品类识别方法、reference_count 默认 5、商品和候选页上限 | 配置错误直接返回；品牌品类未知时等待补充或受控识别 |
| 目标任务 | product_art、detail_page 或 concept_design，当前品类与子风格选择 | 缺模式不进入付费生成；无匹配子风格等待选择 |
| 模式输入 | 商品美工需要目标图；详情页还需模块和参数；概念设计需要品类和设计简报 | waiting_input 并标明缺少的具体字段 |
| 输出规格 | 有限的图片数量、比例、尺寸、格式，详情页模块与模板 | 从可见配置解析，不由模型无限扩张 |
| 模型能力 | 真实 provider、model_id、版本或可获得的模型标识、视觉或生成能力与参数范围 | 不支持则停止该阶段并报告，不偷偷切模型 |
| 数据路径 | cloud 或 local，允许传输的素材范围、资产读写目录、模型端实际可读的图片方式 | 未明确远端素材使用策略时，不开始上传 |
| 预算 | 有限的模型请求、工具调用、生成张数、token、时长、采集操作和自动返工上限 | 无有效上限拒绝启动真实任务；缺价格时仍有请求和张数硬上限 |
| 通知与审核 | 通道、接收身份、审核入口与有效认证；本地待办入口始终可用 | 飞书未配置走本地通道，必需外部通道不可用则标记待配置 |
| 项目环境 | 浏览器 profile、pi 子进程、工具协议、数据库、目录权限与剩余空间 | preflight 给出可处理错误，不启动半配置任务 |

凭据只由受控适配器读取。上述配置值可以在正式测试前确定，但字段、校验、缺失状态与错误出口应在框架阶段实现。

## 状态和恢复出口

Job.status 仅表示全局生命周期，取 created、running、waiting_input、waiting_confirmation、completed、failed 或 cancelled。模型阶段结果、通知状态、规则验证状态与审核决定分别存储，不混用同一状态字段。partial、needs_evidence、budget_exceeded 是阶段结果或等待原因，不能被解释为任务自动成功。

| 条件 | 全局状态与原因 | 恢复或结束动作 |
| --- | --- | --- |
| 缺目标素材、设计简报或参考证据 | waiting_input，reason=target_input、design_brief 或 needs_evidence | 用户补充后仅续跑缺失阶段 |
| 登录或账号风险 | waiting_input，reason=login | 用户处理后复核账号保护，普通继续不清除熔断 |
| 预算不足 | waiting_input，reason=budget_exceeded | 显式增加总额度或缩小剩余范围后恢复；已用额度不归零 |
| 模型或工具暂时错误 | 有限重试，耗尽后 waiting_input，reason=execution_error | 用户选择重试或取消；配置和输入无变化沿用逻辑阶段身份 |
| 外部付费请求结果不明 | waiting_input，reason=uncertain_external | 先查询或人工核对，不盲目再次提交 |
| 无可用图片或自动返工耗尽 | waiting_input，reason=needs_revision | 提供失败报告，用户决定修改范围或停止 |
| 形成有效候选和审核快照 | waiting_confirmation | 只能由用户对当前快照作出决定 |
| 通知发送失败或结果不明 | 保留原业务状态与待办，通知状态单独更新 | 重试投递或本地审核，不重跑模型 |
| 用户接受当前结果 | completed，generation acceptance 已记录 | 输出固定交付快照；是否接受包按 scope 另记 |
| 用户拒绝或取消 | cancelled，带 user_rejected 或 user_cancelled | 保留记录并停止新增调用 |
| 产物损坏、无法恢复等致命错误 | failed，带具体错误 | 保留诊断和已有产物，创建修复任务时不伪装原任务完成 |

运行与等待状态必须有可追踪 reason、缺失项及下一步动作。等待期间不自动消费新的模型预算，也不自动重置次数。

## 交付验证与包验证的区别

generation_acceptance 仅说明用户接受本次所选图片。skill_acceptance 说明用户接受某固定包及已声明的适用范围，不等于已经证明整品牌或跨品类通用。规则级 evidence_status、商品迁移测试和跨品类测试分别保留，不被点击接受覆盖。

生成可重放依赖固定包、素材、模型标识、参数和执行记录；模型服务的随机性与版本变化使像素级一致无法作为默认保证。模板数据与输出记录用于复核制作方法和后续修改。

## 正式测试时仍需落定的事项

首个平台与页面类型、具体模型和素材传输配置、输出规格、实际预算及通知接收配置，属于启动参数。商品保真容差、风格正反例、人工评审量表、可用图率、耗时成本门槛以及跨品类适用范围，属于效果验证项。

这些事项不阻止先搭框架，但未确定或未测试时必须保持对应能力为待配置或未验证，不能承诺“任意平台、任意商品、自动达到品牌效果”。当前无需重复确认已确定的六商品学习、统一 pi 入口、实际 skill 执行和人工确认要求。

# 对外接口与工程结构

本地 API 仅监听回环地址，配合 CLI 与最小审核页，采用本地认证、写请求保护和幂等键。所有接口属于本项目，字段由 Pydantic 契约定义。/inputs 补交素材与明确的配置修订，/resume 校验条件后恢复，/decision 只由用户提交审核决定。

| 接口 | 用途 |
| --- | --- |
| POST /v1/jobs | 以种子、默认五个参考、任务模式与预算创建完整任务 |
| GET /v1/jobs/{job_id} | 读取参考轮次、阶段、缺失项、用量和等待原因 |
| GET /v1/jobs/{job_id}/events | SSE 订阅本地进度与工具事件 |
| POST /v1/jobs/{job_id}/inputs | 按模式提交素材、简报或显式配置修订，校验后恢复 |
| POST /v1/jobs/{job_id}/resume | 经复核恢复登录或可重试阶段，不代表审核通过 |
| POST /v1/jobs/{job_id}/cancel | 取消新增操作并传播到 pi 和工具 |
| GET /v1/skills/{skill_id}/versions/{version} | 获取不可变 skill 与依赖信息 |
| POST /v1/generations | 复用指定 skill 在新目标上真实执行 |
| GET /v1/reviews/{review_request_id} | 获取当前审核快照、预览与问题 |
| POST /v1/reviews/{review_request_id}/decision | 按 scope、用户和快照记录接受、修改或拒绝 |
| POST /v1/notifications/{notification_id}/retry | 仅重试通知，不触发生成任务 |

工具层提供 collection.discover、collection.collect、assets.prepare、rules.validate、skill.package、skill.load、image.submit、image.status、layout.render、qa.check_files 和 notify.send。pi 阶段封装 vision.observe、style.compare、style.revise、style.synthesize、recipe.author、skill.author、target.analyze、generation.plan 和 qa.evaluate 等模型任务；image.submit 等模型工具只有在有效 pi 阶段授权下执行。所有适配器复用同一业务服务；用户确认接口不注册为模型工具。

事件至少记录 job_id、stage_run_id、reference_round、product_id、tool_call_id、event_type、timestamp、status、asset_refs、skill_hash、review_request_id 和 usage。日志可以追踪某张图来自哪一轮学习和哪个实际 skill。Cookie、密钥、Authorization、确认凭据和敏感 URL 参数不进入模型或普通日志。

```text
project/
├── app/cli/
├── app/api/
├── app/workflows/
│   ├── learning.py
│   ├── skill_build.py
│   ├── generation.py
│   └── review.py
├── app/domain/
├── app/services/
│   ├── collection/
│   ├── style_extraction/
│   ├── skill_compiler/
│   ├── skill_loader/
│   ├── generation/
│   └── review/
├── app/adapters/
│   ├── browser/
│   ├── platforms/
│   ├── pi_protocol/
│   └── notifications/
├── app/storage/
├── app/tools/
├── services/pi-runner/
├── skills/commerce-collector/
├── skills/visual-style/
└── tests/fixtures/
```

对外 URL 校验协议、重定向、地址与文件大小，避免访问内网或本地路径；浏览器工具和参考发现使用同一保护层。默认一个活动任务、串行参考学习和模型阶段，本地锁防止从多个入口同时制作。等待状态存盘后允许程序退出和重启恢复；后续多人版再增加 PostgreSQL 租约、对象存储和独立任务队列。

# 增强方案与技术取舍

| 技术 | 当前决策 | 后续进入条件 |
| --- | --- | --- |
| pi loop | 所有模型节点强制经过统一执行器 | 先验证协议、预算、取消、结构输出和受控模型工具 |
| LangChain | 保留工具、检索与适配位置，不单独拥有模型循环 | 按实际集成收益使用，不能绕开 pi |
| REA | 不作为主依赖 | 适配器开发存在明确逆向需求时独立评估 |
| Ontology | 字段词典、三层规则、Schema 和引用校验 | 大量品牌与工艺关系查询确有需要时加入 |
| RAG | 先用任务、品类和子风格过滤 | 案例规模使固定索引选择失效时增加 |
| LoRA 与视觉适配器 | 保留可选模型工具接口 | 在相同任务和基础条件下证实效果收益后启用 |
| 多 Agent 与分布式队列 | 首版不引入 | 单任务架构无法满足已验证的规模需求时再评估 |

LoRA 在基础模型上训练少量适配参数，需要真实训练数据与兼容推理环境；它不能由一份规则报告直接转换得到。[Diffusers LoRA](https://huggingface.co/docs/diffusers/training/lora)

只有成品图时，先研究摄影或视觉风格适配。若目标是学习“原商品图 → 美工成品图”的操作，需要配对编辑数据和对应训练方法。训练集与验证集按商品或拍摄组分离，近似图不能跨集合泄漏。

LoRA 的评估与规则萃取分开立项。保持相同基础模型、目标商品与生成设置，对比加入 LoRA 前后的风格、商品错误、返工和单张可用图成本；训练成功不等于获得业务收益。

# 验收方案与成本口径

## 框架验证与正式效果测试

当前先搭框架，测试分为 mock 流程验证与真实模型效果验证。框架阶段使用脱敏页面 fixture、可控模型替身和失败注入，验证一个种子加五个参考的路由、预算、持久化、包加载及通知确认，不把模拟输出计为真实效果。正式测试再确定首个平台、品类、模型 ID、素材、预算和审美评审样例。

页面结构、请求响应和风险提示先用脱敏 fixture 离线测试；真实采集在有人值守和账号保护已启用的条件下进行。

## 功能验收与效果验收

功能完成条件现在明确；风格相似度、商品保真、可用图率、耗时和费用的数值阈值，在真实样例测试时由用户校准。先前示例性百分比和评分不作为当前承诺。

| 维度 | 当前可验证的条件 |
| --- | --- |
| 六商品学习 | 一个种子加五个不同参考，逐轮观察、比较、修订与提交；失败项不凑数 |
| 参考范围 | 同系列优先，记录品牌、品类、范围扩大及候选排除原因 |
| 证据与规则 | 支持、反例和例外可追溯，品类与品牌通用规则不混淆 |
| pi 统一入口 | 所有模型请求与模型工具关联有效阶段和预算，无旁路模型循环 |
| 预算与取消 | 单阶段、任务总额及重试计数生效，摘要和模型回退也计入 |
| skill 实际使用 | 从已封装包重新加载，在新上下文真实生成，包哈希与输出一致 |
| 商品美工范围 | 保留结构颜色纹样标识，调整背景光线排版；效果由用户样例验收 |
| 账号与断点 | 风控停止、已提交轮次恢复、无重复商品计数，外部不确定提交可追踪 |
| 通知与确认 | 投递状态独立，失败可本地审核；没有明确当前版本通过就不完成 |
| 版本一致性 | 旧回复不确认新快照；包内容变化才更新包，任务级变化产生新执行记录 |
| 效果指标 | 正式测试定义正反例、评分尺度、候选可用率、成本与耗时门槛 |
| 接受范围 | 图片接受与 skill 接受分别记录，不能从一张图通过推出品牌泛化能力 |

框架恢复测试重点包括：第 3 轮崩溃后继续、第 5 个参考采集失败并替换、相同商品变体不重复计数、pi 超预算阻止下一次请求、图像任务已提交后进程退出、包内文件缺失或哈希不符、通知发送结果不明、无用户回复、旧审核回复到达和程序重启后的待确认恢复。测试模型节点入口和账本，防止后来新增节点绕过 pi。 另测试模式输入分支、无有效规则、预算补充后恢复、通知摘要回退、仅接受部分输出、scope=generation 不更新默认包，以及包模板与任务提示词修改的不同路径。

## 消融与对照

真实效果测试先冻结学习所得 skill，再用未参与学习的目标商品执行；六个学习商品的回放只能说明样本内一致性。确定模型后再比较通用任务、仅文字规则、仅参考图、规则＋参考＋配方四组，固定目标、生成数量和预算，随机顺序交由用户评审。所有对照调用仍经 pi 执行器，只有输入条件不同。是否引入 LoRA 由效果和可用图成本对照决定。

## 成本计算

一次学习成本包含种子与五个参考的发现采集、预处理、逐图观察、五轮比较修订、汇总配方与 skill 文案；一次执行成本包含实际包加载、目标分析、计划、所有候选生成、返工、排版和评估。pi 的工具循环、模型重试和上下文摘要均计入模型用量；通知失败只增加通知尝试记录，不重新产生学习和出图成本。

每张可用图成本＝全部模型、计算、存储及人工成本 ÷ 人工确认的可用图数。单次风格萃取成本可按该版本累计可用图数量摊销。模型价格与 GPU 资源在确定服务和账号后填入，不预设缺乏依据的金额。

# 实施顺序与发布计划

实施分为框架搭建与正式测试两个阶段，当前先交付本地单任务骨架。平台、模型与效果阈值确定后再估算真实测试排期。Python 主程序、本地 Node pi 子进程、Chromium、SQLite、本地资产目录与审核入口构成独立交付，初始化时检查各组件状态。

| 阶段 | 主要工作 | 交付与验收 |
| --- | --- | --- |
| 数据契约与进程骨架 | Python 入口、SQLite、pi JSONL、预算与取消 | 所有模型任务只有一个受控入口 |
| 六商品学习子图 | 种子、候选选择、五轮观察比较修订、提交恢复 | fixture 下成功、失败替换和第 3 轮恢复 |
| skill 编译与实际加载 | 固定模板、文件引用、归档哈希、loader | 从包重新构建执行上下文，缺依赖时报错 |
| 生成与审核子图 | 受控生成工具、排版、记录、审核快照 | 真实输出证据字段完备；mock 明确标识 |
| 通知与确认 | 本地入口、outbox、飞书 CLI 适配、用户决定 | 失败恢复、版本绑定和未回复持续等待 |
| 正式平台与模型接入 | 选定真实链接与模型，逐项启用工具 | 实际六商品学习、加载 skill 和未见商品出图 |
| 效果校准与小范围使用 | 用户样例、消融对照、返工和成本评估 | 确认可用范围与数值门槛，再安排增强 |

框架阶段先用 fixture 验证状态与恢复，同时准备独立浏览器适配；真实端到端阶段必须从支持链接采集，经六商品学习形成包，再实际加载该包生成有效图片并取得用户确认。没有真实模型调用和用户决定时，框架可标记已搭建，完整业务验证仍为待完成。

本地试用先限制品类、平台、单任务与预算。模型工具白名单、账号策略和通知接收者均由配置提供，候选 skill 无权修改。重点监测有效参考数量、证据缺失、模型旁路、预算耗尽、重复外部提交、通知失败和长期待确认；日常进度在本地展示，外部通知仅用于需要用户关注的事件。

平台适配器、pi 协议、工具、提示词、风格快照和 skill 分别版本化。任务固定依赖版本与包哈希；新规则产生新包，新审核取代旧审核。回退只调整外部正式版本指针，历史包、图片、用户决定和费用记录保留。数据库采用增量兼容迁移，通过版本指针回退，不覆盖已归档 skill。

| 风险 | 处理方式 |
| --- | --- |
| 平台适配能力不完整 | 独立实现并逐页测试，未验收的页面不标记支持 |
| 找不到五个合格参考 | 预算内扩展来源并替换；不足则报告证据缺口，不伪造完成 |
| 五轮自我确认或风格混合 | 独立观察、记录反例、收窄规则、拆分子风格，用新商品验证 |
| 新增模型节点绕过 pi | 统一入口与凭据边界，测试阶段及模型账本覆盖 |
| skill 未实际使用 | 强制 loader 回执、固定包哈希、新上下文与真实生成记录 |
| 商品细节被改变 | 保留主体与受限编辑，硬失败项提交用户复核 |
| 重复提交造成费用 | 阶段幂等、工具账本、operation_id 与 uncertain 恢复 |
| 通知失败或确认版本错位 | outbox、独立审核快照、当前版本校验和本地入口 |
| 本地框架被误认为已验证效果 | mock 与真实执行分开标记，效果在正式样例中确认 |

首批工单按依赖执行：定义 LearningRequest、RoundRecord、SkillArtifact、GenerationRun 和 ReviewRequest；搭建 Python 管理的 pi 执行器；实现一个种子加五个参考的恢复循环；实现候选 skill 封装与真实加载；接通出图、通知和用户确认。先验证框架，再接真实平台与模型完成闭环，随后根据具体效果差距增加跨品类、LoRA 或其他生成能力。

