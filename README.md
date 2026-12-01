# Visual Style Agent

V4 方案与进度：[技术方案](docs/design-v4.md)、[实施清单](docs/implementation-v4.md)。当前已完成前三阶段：闭环修复、批量归组与持久队列、节点状态及 HTTP/SSE。新增独立链接校验 worker；第四阶段天猫同店自动发现、六商品全量与跨日登录态/断点续采已通过真实测试，GLM/Qwen 六商品 24 选图学习及 V3 Seedream 首张真实生成/查询/下载已执行，第二版学习包经用户接受；结构化质检与不确定项转人工、本地工作台首版已补齐；商品效果人工审核、更多平台范围及长期运行仍待验收。

第四阶段已开始配置准备，需确认的 URL、模型与凭据清单见 [真实接入方案](docs/integration-v4.md)。填写 [准备模板](config/integration-preparation.example.json) 后，可用 `./agent integration-check --file /绝对路径/私有目录/integration-preparation.json` 离线检查；只读配置和环境变量是否存在，不联网、不扣费、不证明实际服务可用。

已按用户指定文档实现 [Relay Station 模型协议](docs/relay-station.md)，支持实际 Base64 图片、工具续接、SSE/JSON 和用量回执，保留 pi 授权；已完成离线协议和首轮真实调用，内置适配仍默认禁止真实调用。天猫使用 Playwright Python＋Chromium/CDP；Seedream 最新真实尝试走独立 [V3 业务接口](docs/yingchu-v3.md)。视觉理解采用 qwen3.5-omni-plus，出图采用 doubao-seedream-5-0-pro。等待出图时释放执行名额，后续查询不重新提交任务；完整服务范围与图片效果仍待验收。

新增 [仅学习模式与验收说明](docs/model-learning-v4.md)：文本 GLM 5.3 与视觉理解分工、多图/裁片证据、Run/Task/Batch token 与金额账本，以及独立学习包接受/返修/拒绝。`learning_only=true` 全程禁用生图；历史真实授权不自动延伸到新的付费调用。新流程 total_token_limit 默认最多 1000000，按输入＋输出累计，返修/重启不清零，额度不足暂停；新上限尚未重新跑真实验收。

新增完整制作入口：`./agent production LINK --config CONFIG`，先审核学习包，再补自己的目标图并生成、审核图片；`./agent delivery RUN --export` 导出带图片、规则/证据及审核回执的结果包。离线示例见 [production-offline](config/production-offline.example.json)，真实配置草稿保持未授权；[操作顺序与费用边界](docs/model-learning-v4.md)。

技术方案 v2 在配置中显式启用 `production_workflow_version: 2`。`production` 先让 worker 校验链接，预检通过后在工作台确认启动，也可运行 `./agent production-start RUN`。只给链接会在 Skill 质检后交付品牌 Skill 目录，可直接打开 `SKILL.md` 和 `references/`。用 `./agent skill-directory JOB` 可查本地目录，历史任务也可用此命令从原归档恢复目录。工作台支持逐文件预览，下载 ZIP 后解压即可得到同一目录结构。使用 `--target FILE --product-info INFO.json` 则进入套图流程，资料 JSON 包含 `category`、`colors`、`sizes`。P7 报告先生成，人工可挑选图位返修，最终通过后交付标注版和干净文件名版。详见 [v2 实施记录](docs/implementation-v4.md#技术方案-v2-增量实施)。

视觉蒸馏和引擎店铺 Skill 共用人工审核页。验收结束后，在工作台打开「Skill 审核」，或运行 `./agent skill-review --run RUN --export` 打开输出的本地 HTML。可选择批准、二次蒸馏、重新蒸馏或作废。本地导出时须填写审核人姓名并勾选本人确认，再由审核人在交互终端运行 `./agent skill-review --import decision.json`，核对动作与意见后输入 `yes`。旧格式决定不能导入。批准后才更新发布版本。已有候选可用 `./agent skill-review --adopt 蒸馏回执或候选目录` 纳入审核，历史 Skill 可用 `./agent skill-recheck Skill目录` 只读复查。复用旧测量时，可用 `./agent skill-recheck Skill目录 --measurement-map 数据目录/measurement-mappings` 导出绑定候选哈希的逐图归并表。人工核对 values、补齐未归并项并将 confirmed 改为 true 后，蒸馏读取该表。封存件保留原测量。


工作台从已完成采集启动蒸馏时，会校验冻结集合和其中的新版商品归档，按采集顺序学习同店同品牌商品，允许跨品类。GLM 文本阶段按已配置的 `model_budget.per_request_output_tokens` 预留输出额度，首次请求沿用阶段 `max_tokens`。供应商回执确认截断且还有重试额度时，下一次流式请求才使用已配置的单次上限。

新版图册包保留平台采到的 SKU、明确的 SKC 和图片绑定。仅由 SKU 或 SKC 补充的图位随证据归档，套图规划按页面展示图位计算。启用优化的新蒸馏按商品提交规则增量，单件参考的删除提议留给全局归纳。冻结蒸馏暂停后，可用 `./agent model-switch JOB --note "原因"` 提议由已计价的视觉模型接替未完成的文本阶段。工作台展示单价和单次费用估算，用户确认后继续。已完成阶段沿用原回执和输入。

新任务端到端验收入口为 `.venv/bin/python scripts/verify_e2e.py`。脚本分配独立目录、打开本地工作台并记录通过条件。真实运行使用 `--live` 和已授权的天猫配置，启动及质检仍由操作者在工作台完成。用法见 [三项整改记录](docs/implementation-v4.md#m2-m10-m12-三项整改)。

本地 Python Agent 框架，以串行 worker 推进多个品牌任务，实现 V3 的主链：一个种子商品＋五个独立参考 → 逐轮观察、比较、修订 → 生成完整 skill → 从归档包实际重新加载 → 通过 pi 工具出图 → 本地通知 → 等待用户确认。

当前默认运行 **mock 平台、mock 模型和 mock 图像后端**。流程编排使用真实 LangGraph，所有模型节点运行于真实 `pi-agent-core@0.80.10` 的循环。PNG 是带 MOCK 标识的确定性渲染样例，不是神经网络生图，不代表真实品牌风格、商品保真或平台采集效果。

## 环境与启动

需要 Python 3.12+、Node.js 22.19+、uv、npm。

```sh
cd /path/to/visual-style-agent
./scripts/setup.sh
./agent doctor
./agent demo --job-id demo
```

创建时未提供任务 ID 会自动生成。旧 create/demo 入口保留一个未结束独立任务的限制；批量入口允许多个品牌及执行共存。另做实验可传 `--data-dir /绝对路径/实验目录`。

运行结束应停在 `waiting_confirmation`，输出审核 ID、快照哈希、skill 地址和图片地址。V4 默认 mock 闭环执行 28 个 pi 阶段（含目标分析），产生 56 次获准的 mock 模型请求、28 次工具调用和 1 次图像工具调用。它们是测试计数，**不是实际付费或真实模型用量**。

本地通知保存在 `.agent-data/jobs/<任务>/notifications/`；审核预览是 `.agent-data/jobs/<任务>/reviews/review-1/index.html`。终端显示待确认状态；没有默认飞书发送或后台系统弹窗。

## 确认与修改

```sh
./agent status demo
./agent review demo
./agent approve demo --review review-1 --hash <当前快照哈希>
```

默认只接受本次图片，不自动把 skill 设为正式通用规则。明确接受该包可加 `--scope skill`；mock 包仍保持 mock 标识。

```sh
./agent changes demo --review review-1 --hash <当前快照哈希> --feedback '增加留白' --change-scope task
./agent changes demo --review review-2 --hash <新的快照哈希> --feedback '更新配方' --change-scope skill
./agent reject demo --review review-3 --hash <新的快照哈希>
```

任务级修改复用固定 skill，产生新的执行记录；包级修改创建新包、加载回执、图片及审核。旧审核不能批准新结果。通知送达、打开预览、重复 resume 或未回复都不会自动确认。

## 断点恢复

以下命令使用独立实验目录，在第三轮已提交而 LangGraph 尚未保存本轮 checkpoint 的位置退出，退出码为 75：

```sh
./agent --data-dir .agent-data-recovery demo --job-id recovery --crash-after-round 3
./agent --data-dir .agent-data-recovery status recovery
./agent --data-dir .agent-data-recovery resume recovery
```

添加 `--hard-crash` 会使用 `os._exit(86)` 直接结束 Python 进程，不执行 finally。该开关仅可用于 mock 的故障注入。重启后仍应是五个参考、六个商品、56 次模型请求，已完成阶段不会重复收费计数或重复提交。

SQLite 同时保存业务记录和 LangGraph checkpoint（不同文件）；轮记录在业务事务中原子提交。每个 pi 阶段有稳定键、输入哈希、结果缓存；图片工具有独立操作账本。两进程握手后，每次模型和工具调用先请求 Python 持久化授权，超预算时不会继续执行。

## 无目标图时的使用

```sh
./agent create --job-id my-job --seed 'https://example.invalid/product'
./agent run my-job
./agent input my-job --target /绝对路径/自己的商品.png
```

mock 不访问该 URL，只读合成目录；真实网页不会被采集。默认先完成五轮及打包，缺目标图时停在 `waiting_input/target_input`，不调用图像工具。

概念设计不需要目标图，但需要设计简报：

```sh
./agent --data-dir .agent-data-concept demo --mode concept_design --brief '同品类新款概念，保留简洁轮廓'
```

`detail_page` 目前共用 mock 图像流程，仅是任务模式接口，尚未实现真实详情页模块模板和参数审核。

## 配置和扩展

`config/mock.json` 包含参考数、数量、尺寸、全局/阶段请求上限、超时与通知配置。用 `--config` 创建新任务时冻结配置；后续修改文件不会暗改已创建任务。

```sh
./agent --data-dir .agent-data-config demo --config config/mock.json
./agent budget my-job --model-requests 240
./agent notify-retry my-job
./agent cancel my-job
```

预算增加修改总上限，已经发生的调用不清零。通知重试仅写本地投递结果，不重复采集、学习或生图。平台和模型接入契约见 [docs/adapters.md](docs/adapters.md)。默认使用 mock；新增天猫/中转模型/Seedream 适配器已做离线测试，天猫已通过 Playwright 六商品同店发现、相册/详情全量及跨日登录态/断点续采验证；GLM/Qwen 学习和 V3 Seedream 首样已真实调用，飞书 CLI 尚未接入。

## 项目结构

```text
src/visual_style_agent/
  domain.py       Pydantic 契约与配置
  engine.py       LangGraph 学习、执行、确认流程
  storage.py      SQLite、单任务锁、预算与阶段账本
  adapters.py     LangChain 工具、平台及图片接口
  pi_runtime.py   Node 子进程协议、授权、事件与结果校验
  skills.py       不可变包、校验与独立加载
  review.py       审核快照、本地 outbox 与用户决定
  cli.py          本地操作入口
  intake.py       批量解析、身份/别名、去重、范围与品牌任务归组
  scheduler.py    持久队列、原子领取、租约、恢复与分层预算
  worker.py       独立执行进程、心跳、命令消费与异常隔离
  links.py        输入校验 worker、链接与身份双门槛、快速反馈
  browser_session.py Playwright 原生/CDP、私有登录态、账号锁与操作预算
  tmall_browser.py 天猫响应/DOM、相册/详情与无 Cookie 的 CDN 下载
  tmall.py        天猫快照/采集、逐图断点、原始与规范图片、来源清单
  relay_images.py Seedream 上传、异步提交、只读查询及进度
  http_assets.py  公网 HTTPS、DNS/IP 固定、重定向和下载限额
  progress.py     节点定义、持久尝试、用量与旧账本投影
  service.py      CLI/API 共用查询、持久命令、幂等与版本校验
  api.py          本地 Bearer HTTP API、持久游标 SSE、注册产物访问
services/pi-runner/runner.mjs
  实际 pi Agent Core、mock StreamFn、工具及阶段循环
tests/test_workflow.py
  闭环、硬退出恢复、版本、预算、替换及篡改检测
tests/test_queue.py
  批量归组、并发领取、等待/失败隔离、预算与 worker 恢复
tests/test_links.py、test_progress.py、test_api.py
  校验门槛、节点历史、HTTP/SSE、版本/幂等及前端数据契约
```

## 已采集素材的设计风格筛选

`reference-review` 只读取已完成的采集清单与本地图像，不访问平台或模型。按构图、背景/配色、光影、人物、文字/图形和细节组织筛选；有设计价值的信息页可入选，原品牌、参数、价格和文案不作为目标商品事实迁移。图位与子风格分开登记，同商品多角度不增加独立商品支持数。

```sh
# 先生成全量候选页与待核对记录
./agent reference-review --manifest /absolute/path/reference-set.json --output /absolute/path/review-r1
# 在页面调整用途/分类/理由，下载记录后生成新版本
./agent reference-review --manifest /absolute/path/reference-set.json --review /absolute/path/reference-review.json --output /absolute/path/review-r2
```

数量与来源校验通过后生成 `selection.config.json`，用于合并到**新建**学习任务配置。`learning_selection=reviewed`、version=4 使用每商品4～8张实际审核选图，包含原主图，不再要求固定的主图/相册/两详情比例；完整图与必要局部、来源哈希、用途/子风格/维度/理由随证据归档。缺审核、素材变化、跨商品选图重复均停止，不降级为位置抽样。页面下载只保存筛选记录，需再经命令校验；不自动提交学习或接受任何 skill。真实任务沿用其 custom/FrozenPlatform 配置、既有授权和预算，旧 ordered/spread/version=3 任务不升级。

本批已采集六商品的筛选结果见 选图页（本机验收记录），这完成素材准备，尚未执行新版真实语义学习或验证跨商品做图效果。

## 全册设计蓝本

已采集的完整图册可通过已有独立学习任务继续分析，沿用其原预算和未知费用预留，不调用生图服务：

```sh
./agent --data-dir /绝对路径/原任务数据目录 collection-design 原任务ID \
  --manifest /绝对路径/reference-set.json --output /绝对路径/蓝本结果目录
```

输出逐商品 JSON、summary.json 和 report.md，区分文件数、展示次数、长图分区及交付张数；后两者没有对应证据或计划时保持未知。文件去重保留出现位置；历史采集可从已核验快照恢复保存顺序，但无法恢复采集前丢弃的 DOM 重复展示。视觉分析默认每批4张，各源图独立传入实际预览并绑定 asset_id；总览图只供查看，不再依靠模型读取缩略图标签猜图位。遗漏单独补看，模糊颜色和文字保留不确定。共用展示模块不等于证明所有颜色有相同商品属性。

自动结果需要校正时，使用与父蓝本、每张源图哈希绑定的复核文件，经 collection-review 导入；该动作不调用模型、不改变用量、不等于用户接受，也不覆盖原始模型响应：

```sh
./agent --data-dir /绝对路径/原任务数据目录 collection-review 原任务ID \
  --review /绝对路径/visual-review.json --output /绝对路径/复核蓝本目录
```

本次 六商品自动复验结果（本机验收记录） 已覆盖295个图册条目，完成数量、顺序、色卡／分色模特及集中详情的源图核对。原总览与 Codex 复核版作为历史保留；本次独立自动结果纠正为6／2／5／5／4／3色，未导入人工修正。通过四项核对后，以哈希绑定的 qualification 回执激活待审蓝本；普通恢复验证回执和源图后直接读取，真实服务关闭时新增调用为0。qualification 不代表用户接受或整套生图效果通过。

新学习任务默认冻结 `collection_design_version=2`，正式 workflow 自动执行：完整逐图观察 → 小批色卡复看及色名归并 → 模特图／详情图与实际色卡对照 → 混款和未确认关系复看 → 章节、分色文件／展示次数、集中详情蓝本。每批最多4张待看图，连同色卡及前后文最多8张源图，主图作为独立身份参考；不依赖 verification 脚本或其输出。任务 summary 提供 `collection_designs` 和 `collection_refinement_progress`，最终JSON写入任务目录的 `collection-design/<snapshot_sha>/blueprint.json`。

各批次冻结实际图像／任务输入并持久保存；预算不足或未知结果沿用原 PiRuntime／账本暂停，恢复复用已完成批次，源图／预览／回执变化则拒绝旧结果。没有可读色卡或不能匹配的照片保留未知，不强行补色、套固定张数或声明跨色材质相同。真实学习缺完整图册时等待补证；没有完整图册的旧 mock 示意素材不冒称已经全册分析。

颜色复看后另核对人物／商品角色：无人悬置或功能合成不按模特图处理；极窄源图片段清除无法支撑的颜色及特写结论，标记邻接关系待核。角色不明或疑似续片的文件保持在原序列中，不能直接增加独立成图数量。角色复看保存实际视觉回执，后续布局投影可复用完整已付费正文。

旧任务显式版本1或null保持原行为；早期缺少此字段的已冻结 Job／队列 Run 也不追溯启用。独立命令要求图册商品已经绑定到原任务，队列任务使用同一学习工作流。新任务默认仍为100万Token，不自动增加预算或清除旧预留。默认链路已在原六册295条目上真实运行；相近粉色无法唯一匹配的模特照片保留未知，不按每色固定配额补齐。

### 基于上一版继续蒸馏

新学习任务默认启用 `learning_refinement_version=1`。既可修订当前待审包，也可基于最新已接受包继续；调用时固定父包哈希、反馈及可选的新参考ID。只重新观察明确选择的素材，继承最新有效观察和未变规则；模型返回局部增删改，程序校验证据、合并并保存差异。

```sh
./agent --data-dir /绝对路径/原任务数据目录 learning-refine 原任务ID \
  --base-hash 父包SHA256 --feedback '调整多色展示和共享详情，保留其他规则'
# 需要时附加 --refresh-observations 或 --new-reference 新参考ID
```

API 为 `POST /v1/runs/{id}/refine-learning`，沿用认证、幂等及队列。修订在原任务版本链上执行，延续累计调用、Token、金额和未知预留，不新建任务清零。追加参考须属于既有采集器的同品牌／类目范围及冻结商品数量上限；暂不支持替换或删除旧参考。旧包及旧生产任务固定版本保持可用，候选新版须单独审核。

包含全册资料的 runtime 包使用 schema=4（旧版本仍可加载），Codex skill 同时携带完整蓝本、源图哈希、缩放整图预览和修订链。导出的 `scripts/select_collection.py --list` / `--id 商品ID` 按需读取一册；36张精选模板、配方数与全册交付数量分开。使用时先补齐需求、列完整清单再确认制作；此入口不等于 Python 整套生图编排或效果验收完成，后续见 [技术方案](docs/design-product-image-set.md)。

## 验证

```sh
.venv/bin/python -m pytest -q
```

测试中的用户接受是隔离目录里的模拟操作；保留的演示任务不会自动确认。所有 mock 产物带 `is_mock=true`，`execution_validated=false`。真实出图能力必须通过后续真实模型、平台和用户样例测试。

当前本地框架不提供跨系统 exactly-once 保证。真实图片请求中途退出而没有持久结果时，会停止在 `uncertain_external`，需要适配器查询/人工核对，不盲目再次提交。Token/金额持久预留与回执结算、单 Run 合计 100 万 Token 控制已实现；未知回执不当零，供应商超报不能撤回，先记录后停止。更多平台风险覆盖、可靠视觉评估、飞书通知、多用户及长期真实运行仍待完善；本地认证审核 API 与工作台已提供。

## V4 第一阶段入口

生成结果必须匹配图片工具账本；实际 PNG 的数量、尺寸、哈希、路径和单项 mock 标识必须符合计划。规划与评估接收实际图片预览、已加载规则和任务上下文；自动返工接收前次输出与结构化问题，硬失败不能被模型的 passed=true 覆盖。新包使用 schema_version=2，包含种子观察、逐轮证据和覆盖报告。

参考不足后，普通 resume 保持原计划；显式刷新发现或提供候选才能修订本轮计划：

```sh
./agent references JOB_ID
./agent references JOB_ID --candidates /绝对路径/candidates.json --retry-unavailable
```

候选文件为数组，每项含 `id`、`brand`、`category`、`series`，可含 `source_url`。适配器仍需能够按该商品身份采集；用户提供的品牌信息不免除采集后身份校验。刷新保留已提交轮次、历史计划和已用预算。

复用固定 V4 包，跳过学习，建立新的执行与审核：

```sh
./agent execute --job-id reuse --skill /绝对路径/visual-style.zip --hash ARCHIVE_SHA256 --target /绝对路径/新商品.png
```

缺目标图时仍等待输入；概念模式使用 `--mode concept_design --brief '设计简报'`。复用任务显示本次 rounds=0，审核中的 effective_reference_count 来自归档证据，learning_source=archive；不伪造本次学习调用。

真实请求结果不明时，status 输出 external_operations（含 stage、operation_id、external_id、directory）。先通过适配器查询；只有供应商已确认失败且显式指定 retry-failed，才允许新的图片提交：

```sh
./agent reconcile JOB_ID --stage generation-1-attempt-0-image
./agent reconcile JOB_ID --stage generation-1-attempt-0-image --retry-failed
./agent reconcile JOB_ID --stage generation-1-attempt-0-image --result /绝对路径/reconciled.json --note '已核对供应商结果'
```

人工结果文件形如 `{"operation_id":"当前操作ID","result":{"outputs":[{"path":"操作目录内的图片绝对路径","sha256":"文件哈希","is_mock":false}],"is_mock":false}}`，仍执行全部文件与规格校验。取消后允许对已提交请求对账，但不会恢复执行或再次出图。

`cancel` 直接写入取消请求，运行中的 pi 在读取/授权循环响应；图片适配器可通过 context 合作取消。不支持合作取消的同步外部调用完成后保存回执再停止后续节点，不能承诺立刻撤回远端请求。

V3 数据不原地改写：既有待审核快照可接受或拒绝；V3 中途 checkpoint 返回 workflow_upgrade_required，需要保留诊断并重建 V4 任务。旧 schema=1 包可检查，但缺完整种子证据时不能作为新的 V4 执行包。

## V4 第二阶段：批量品牌任务与队列

批量入口接受 JSON 数组或含 items 的对象，最多 200 项。下面的 mock URL 显式编码品牌、品类、商品身份，仅用于离线演示：

```json
{
  "items": [
    "mock://catalog/Alpha/footwear/shoe-1",
    "mock://catalog/Alpha/footwear/shoe-2",
    "mock://catalog/Beta/apparel/top-1",
    "https://example.invalid/product/unknown"
  ],
  "budget": {"model_requests": 2000, "tool_calls": 1000, "image_calls": 40}
}
```

```sh
./agent --data-dir .agent-data-batch batch --file /绝对路径/batch.json --key tonight
./agent --data-dir .agent-data-batch worker
./agent --data-dir .agent-data-batch batch-status tonight
./agent --data-dir .agent-data-batch tasks
./agent --data-dir .agent-data-batch queue-run RUN_ID
```

worker 默认处理当前到期的最多 100 次执行，然后退出；使用 `worker --forever` 持续轮询。提交进程与 worker 相互独立，提交命令不会自动启动 worker，也不注册系统开机服务；夜间运行需要保持独立 worker 进程运行。关闭或重启 worker 不丢失队列，租约到期后检查 kernel 锁、checkpoint 与外部账本再恢复。

链接先由独立 worker 做基础访问校验，再判断身份是否足够；失败/待补充项不进入生产队列，也不阻塞其他品牌。CLI 对 mock 立即校验，对真实链接自动启动一次后台校验；服务模式持续校验。普通链接不会根据域名猜品牌，可读取页面 JSON-LD 或提供显式元数据；用户信息记录为 user_declared，而非已验证平台事实：

```json
{
  "kind": "url",
  "value": "https://example.com/product/123?color=red",
  "brand": {"namespace": "shop", "id": "brand-42", "name": "Alpha"},
  "product_id": "123",
  "category": "footwear",
  "series": "winter",
  "substyle": "studio"
}
```

同 namespace 的规范 product_id 合并变体；无 ID 时用去掉 fragment、utm/gclid/fbclid 的规范 URL 作为回退，保留其他查询参数，不声称已识别所有变体。品牌用 namespace+ID、名称和已登记别名归组；身份冲突、品牌/品类未知分别待处理，不影响其他输入。不同品类、系列与子风格属于同品牌任务内的独立 LearningScope。

第四阶段离线准备新增天猫详情链接规则：`detail.tmall.com/item.htm?id=...` 按商品 id 归一化，广告及 skuId 参数不产生独立学习商品；URL 中的 id 只记录为未验证线索。天猫空壳页、登录跳转或结构化身份无法核对时先待验证，不因 HTTP 200 或用户补品牌而直接入队。目前已有 Playwright 真实采集与同店参考发现验收，具体范围见实施清单。该轮候选配置见 [天猫准备草稿](config/tmall-preparation.example.json)。

本地图使用 `kind=image`、value 绝对路径；学习图片还需要 product_id，避免将同商品多张图当作独立商品。图片归一化为内容寻址 PNG 并记录哈希，原文件变化不影响冻结输入，归档素材被改动会阻止执行。`role=target` 提供目标图，`kind=text` 默认作为 brief；一个执行多个目标图时等待明确选择。目标图与简报先等待同范围有效参考再归组；无学习素材的说明不会提前建立空生产执行，其他品牌继续处理。

```sh
./agent identify ITEM_ID --namespace shop --brand-id brand-42 --brand-name Alpha --category footwear --product-id 123
./agent brand-alias TASK_ID --namespace shop --alias 阿尔法
./agent queue-priority RUN_ID --priority 10
```

相同品牌跨批次共用 BrandTask。同批次、同范围/配置且尚未领取的输入合并；跨批次的新商品创建后续 Run，预算归属保持明确。相同商品及制作条件重复提交会关联原执行，不重复收费；已失败/取消的输入可以新建执行重试，品牌累计用量仍保留。执行开始后冻结输入，后续新增不改正在运行或审核的结果。已有品牌任务的预算不随新提交暗改；冲突的显式 task_budget 会使该输入报告错误，使用 queue-budget 明确增加。

队列默认 FIFO、单个执行名额；等待补图/审核/预算/对账或执行失败后释放名额。暂时模型错误有限退避重试，首次领取时固定重试策略。默认总预算为每批次和品牌各 10000 次模型请求、10000 次工具、200 次图片工具调用；Run 仍保留自身及阶段上限。预算授权在同一事务内扣减 Run/Task/Batch，用量不因恢复清零。复用其他批次的重复项显示原 budget owner，不将同一次调用重复计费。

```sh
./agent queue-budget --scope batch --id tonight --model-requests 3000
./agent queue-budget --scope task --id TASK_ID --model-requests 15000
./agent budget RUN_ID --model-requests 240
./agent resume RUN_ID
./agent queue-unblock account:PROFILE_ID
```

每次执行领取品牌、模型和可选 platform_options.account_id 的资源租约；登录风控仅暂停共享该账号的任务，其他账号仍可继续。处理登录后须明确 unblock，再 resume；普通 resume 不清除风控。缺输入使用 input，缺参考用 references，外部不确定用 reconcile。对于队列 Run，这些动作与审核决定先持久入队，再由 worker 消费，不在提交命令中直接运行模型。`cancel` 可取消未启动或运行中的执行；取消后的外部结果只能对账，不能触发新提交。

## V4 第三阶段：节点、HTTP API 与 SSE

完整接口、输入校验和前端订阅约定见 [API v1](docs/api-v1.md)。分别运行服务与生产 worker：

```sh
./agent --data-dir .agent-data-batch serve --port 8765 --origin http://localhost:5173
./agent --data-dir .agent-data-batch worker --forever
```

服务自动启动独立链接校验 worker。链接先返回 `validating`，通过基础访问与身份门槛后才进入生产队列；最终结论通过批次查询或 SSE 尽快反馈。通用探测单次有 6 秒时限，天猫专用校验含 Chromium 启动/页面就绪最多 70 秒，排队另计；登录、验证码、网络失败会给出原因和重试/换链接动作。需要独立运行校验时可用 `link-worker`，仅处理当前待校验项用 `link-worker --once`。

所有 HTTP 请求使用数据目录 `api-token` 文件中的 Bearer token；前端先读 `/v1/snapshot`，再携带其 cursor 用认证 fetch 订阅 `/v1/events`。支持断线补取、节点尝试历史、集中待办和注册产物下载。所有写请求带 `Idempotency-Key`，修改既有实体还需最新版本，审核必须绑定快照哈希。服务只监听本机，已提供同源本地工作台；多用户服务仍未实现。

```sh
./agent --data-dir .agent-data-batch snapshot
./agent --data-dir .agent-data-batch nodes RUN_ID
./agent --data-dir .agent-data-batch pending
./agent --data-dir .agent-data-batch events --after 0 --limit 100
```

`processing_settled` 表示本批次当前没有排队/运行任务，`all_accepted` 才表示全部关联执行被用户接受且没有未识别/无效输入。等待审核不算制作任务完成。未配置真实适配器时以上仍为 mock；天猫已验收采集范围见第四阶段记录，真实模型效果待第五阶段验证。


## 天猫真实采集与登录态（不运行模型）

本地工作台通过 `serve --with-worker` 运行。首页提交天猫商品链接后，worker 按账号在同一个商品页核验和采集，先归档种子的主图、详情图及页面提供明确关联的 SKU/SKC 图片，再从同店同品牌筛选五款参考。第四轮流水线优先选择与种子品类不同的商品，快照记录实际覆盖的品类和图片数。归档索引为 `reference-set.json`，每款的 `.source.json` 包含图片、规格关联、来源与缺项。图片下载沿用既有上限，断点续采优先复用已校验原图和已完成的商品。天猫受限时立即保存证据并停止自动访问。工作台显示已采集商品和缺口，可在「补齐商品」上传手动保存的商品页。采集阶段的图片生成额度为零。

需要已安装 Chrome，以及锁定的 Playwright Python 依赖（沿用 setup.sh 安装）。默认是独立持久 profile，CLI 与队列须使用相同的 account_id/profile_directory。Cookie 由浏览器和本机私有快照保存；正常访问后更新，过期/风控时暂停并提示重新登录，不能保证永不过期。完整边界见 [采集与会话契约](docs/adapters.md)。

运行前在本机设置 `TMALL_ACCOUNT`（账号别名）、`TMALL_PROFILE`（专用 profile 目录）和 `TMALL_ITEM_URL`（商品详情链接）。不要提交真实登录配置或采集结果。

```sh
VSA_TMALL_LIVE_ENABLED=1 ./agent platform-login --account "$TMALL_ACCOUNT" --profile "$TMALL_PROFILE" --url "$TMALL_ITEM_URL"
./agent platform-session --account "$TMALL_ACCOUNT" --profile "$TMALL_PROFILE"
VSA_TMALL_LIVE_ENABLED=1 ./agent platform-collect --account "$TMALL_ACCOUNT" --profile "$TMALL_PROFILE" --url "$TMALL_ITEM_URL" --output /绝对路径/私有采集目录 --max-images 60
```

首次在独立窗口完成登录；后续复用会话。platform-collect 只做采集，输出主图 Product、来源清单和脱敏登录状态，不创建学习/出图任务。相同输出目录可从逐图断点恢复并复核哈希；不要将生产采集限制误认为平台完整支持声明。目前已验证同店同品牌同品类六商品全量采集、富文本详情与跨日登录复用；更多模板及六商品真实模型学习仍需分别验收。

如连接已有独立调试浏览器，可使用 --cdp-url http://127.0.0.1:9222；仅允许本机端点，不会关闭该浏览器已有标签页。登录修复后，既有队列资源暂停通过 `queue-unblock "account:$TMALL_ACCOUNT"` 显式解除，再 retry-validation/resume；重新登录本身不自动启动模型。


## 同店铺自动补齐五个参考（仅采集）

```sh
VSA_TMALL_LIVE_ENABLED=1 ./agent platform-reference-collect --account "$TMALL_ACCOUNT" --profile "$TMALL_PROFILE" --url "$TMALL_ITEM_URL" --output /绝对路径/私有六商品目录 --count 5 --max-pages 3 --media-scope main --max-images 1
```

默认是低流量主图验收：从真实店铺入口获取候选，逐商品核对同店铺/品牌/品类，排除重复 ID、SKU 变体、货号和主图，产出 reference-set.json 与 .discovery 记录。该命令不启动模型或生成图片。重启复用已核实候选与双哈希验证后的图片；不再反复访问已完成的参考页。被排除候选的诊断图片会保留，正式六商品以 reference-set.json 为准，不按目录 PNG 数量计数。

同账号页面间隔为 30～90 秒，每 3 次导航休息 3～6 分钟；长休息在启动浏览器前即返回 platform_budget 并释放队列名额，队列/链接校验保存到期时间并自动续跑。间隔、批次次数与操作预算跨重启保存，正常链接点击限定在目标控件内部；登录/验证码/访问限制时账号级暂停，必须人工处理，不自动反复重试或更换身份。随机间隔不能保证账号绝不受平台限制。生产流程中的 discover 同样接入该实现，基于当前 Run 冻结发现结果；输入变化创建新 Run。

已有六商品主图集合可保持原商品升级为相册/详情全量采集，必须使用新的输出目录：

```sh
VSA_TMALL_LIVE_ENABLED=1 ./agent platform-reference-collect --account "$TMALL_ACCOUNT" --profile "$TMALL_PROFILE" --url "$TMALL_ITEM_URL" --references-from /原主图目录/reference-set.json --output /新的全量目录 --count 5 --media-scope full --max-images 60
```

逐商品进度保存到 reference-set-progress.json，全部完整才写最终 reference-set.json。正常休息返回 platform_budget 时，使用 platform-session 查看 next_navigation_at，到期后用相同命令续采；若为 login/验证码/访问限制，立即停止，由用户处理并显式恢复。完成商品不会重新访问页面，部分商品复核双哈希后逐图补齐；优先复用浏览器已加载图片，减少额外网络请求。主图、相册、详情存在缺失或截断时明确报告 partial。

登录态只保存在本机私有 profile/快照。正常访问及本地中断后保存服务端更新；超过 6 小时未验证时，platform-session 返回 verification_required=true，历史 authenticated 不能替代今天的真实验证。不在闲置时反复请求保活，不修改 Cookie 到期时间；服务端使会话失效时仍需重新登录。


## 本地任务工作台

```sh
VSA_TMALL_LIVE_ENABLED=1 ./agent --data-dir .agent-data serve --with-worker --port 8765
```

打开 http://127.0.0.1:8765 进入业务工作台。在「新建采集任务」粘贴天猫商品详情页链接。服务使用本机的 `tmall-main` 专用浏览器，账号和 profile 可通过 `VSA_TMALL_ACCOUNT` 与 `VSA_TMALL_PROFILE` 设定。后台按账号顺序复用浏览器会话，检查登录态与商品访问权限。天猫明确要求登录或验证码时，队列只在需操作的任务上给出入口。当前商品的身份、主图与详情核验通过后，采集 worker 在同一个浏览器窗口继续原任务。平台访问受限后，可在自己的浏览器打开同店商品页，滚到图文详情底部，用 Ctrl+S（macOS 用 ⌘S）保存。在任务页拖入 HTML 和配套资源文件夹、ZIP 或 MHTML。种子和同店参考达到任务目标后自动交接，已有 5 款且包含种子时可提前交接。配置了蒸馏模型和预算时，新提交的链接在归档后自动进入第四轮蒸馏和验收。独立采集模式只归档。

「全部 Skill」展示真实任务归档的 Skill。「全部生成的效果图」中可以查看历史生成结果和采集原图。本机历史素材索引保存在数据目录下的 `workbench-history/index.json`。

「任务总览」按采集、蒸馏、验收展示第四轮任务的状态与用量。三个阶段分别冻结交接文件。验收依次执行格式检查、完整性检查、隔离加载和两臂盲评。通过后可在「全部 Skill」查看 `FIDELITY.md`、下载或下线该版本。点击「生成主图」并提交目标商品后，首批按种子相册的主图位数生成，点击「继续」后每批最多六张。开关可将单个图位设为纯规则。缺规则的图位保留编号，补蒸馏通过后可点「补做」。模型账户和限额沿用本地 `auto-distill.json` 或 `VSA_AUTO_DISTILL_CONFIG` 指定的配置。

历史任务仍展示采集、蒸馏和 Skill 审核。在「全部 Skill」的已审核卡片点击「用此 Skill 生成」，上传商品原图并填写品类和颜色。尺码可选。任务为该版本选定一份参考相册，按采集页的主图顺序冻结图位。待补模板保留原位置。确认先制作可执行图位后可开始部分制作。用户提供或从目标原图识别到的卖点可用于本地叠加图层，也可先逐条核对。审核页逐位展示参考和输出，可指定已出图位返修。主图通过后可下载，存在待补位置时需明确接受部分交付。详情图作为独立流程。 [跨品类套图方案](docs/skill-cross-category-production-plan.md)

出图表单也可以选工作台数据目录 `workbench-samples` 中的固定样图，文件名为 `gray-polo.png` 和 `gray-green-wide-leg-pants.png`。选择后仍可填写或修正品类、颜色和尺码。主图任务独立记账，token 只记用量，仍按金额、调用次数及供应商回执处理。真实出图要求服务进程显式启用 Relay，并具备所选模型与图片服务的凭据。缺少启动条件时，表单会提示并阻止提交。

业务工作台通过同源会话自动连接，不需要输入访问凭据或 API token，提供采集任务的新建、列表、进度、重新检测与删除。桌面通知也指向业务工作台。采集详情也展示蒸馏尝试和独立的 Skill 审核。Skill 通过后可选择历史生成图或上传商品原图，确认商品资料和预算后生成参考效果图。详情页显示进度、费用、并排预览和历史版本，也可取消生成或单独审核效果图。通用批量制作、启动和补图仍可通过 CLI、通用 API 或 `/operator` 操作。有独立 worker 时可省略 `--with-worker`。启动命令只启用天猫采集，模型服务可通过单独的配置启用。

macOS 在桌面为每条采集任务维护一个 `VSA-采集任务名.html`，并在需要操作时发送系统通知。提醒文件可手动打开，自动刷新任务状态。设置 `VSA_DESKTOP_NOTIFY_ENABLED=0` 可关闭提醒，测试套件默认关闭。

用 `./agent model-reconcile --list` 查看所有待对账调用及其预留。取得供应商回执后，可运行 `./agent model-reconcile JOB --call CALL --receipt receipt.json --note "核实依据"`。回执包含 `prompt_tokens`、`completion_tokens`、`cost`、`billing_unit` 和可选的 `request_id`。供应商明确确认未计费时，用 `--no-charge` 替换 `--receipt`。供应商无法提供明细且已选择按预留计费时，可用 `--at-reserved` 登记估算，后续实际回执可替换该估算。命令只登记账单，不重新调用模型。

历史真实回归记录仅保存在本机。真实图片效果与新版选图策略仍需独立验收，见 [当前清单与限制](docs/implementation-v4.md)。

### 图册学习生产化策略

新增可选的版本化 `learning_optimization`：调用费用对账、单图观察缓存、纯文字集合推理、分维度编译、反馈字段补丁、阶段独立额度和质量/评测门槛。旧任务保留冻结策略，原待审 skill 不会自动批准。入口与边界见 [生产化调整](docs/production-learning.md)，配置见 [离线示例](config/production-learning-offline.example.json)。`production-report JOB` 查看调用与对账；`learning-stage-budget` 显式提高指定阶段额度；`learning-evaluate` 导入真实留出样本的评分。示例额度不是实测成本或付费授权；尚未通过小规模/全量真实验收。

生产化策略补齐：`model-maintenance JOB`（或 `--all`）执行TTL维护；worker轮询与任务恢复也自动执行。`learning-forecast JOB` 查看五阶段整体预测及预算拦截，已花费超过预测150%时暂停。`learning-eval-prepare JOB --base-hash SHA` 检查真实评测准备状态，等待商品、候选包和整链路Token上限，预检不发起付费调用。配置与本地分词/保守估算边界见[生产化调整](docs/production-learning.md)。

### 手动上传商品页

工作台首页可直接选择「上传商品页」。天猫、淘宝、京东和唯品会任务暂停时也可在任务卡补齐。手动导入只读 MHTML 内嵌图片或 HTML 配套资源文件夹，支持一起拖入或打成 ZIP。仅保存 HTML 时需要重新保存或补传文件夹。

没有采集器的店铺默认收集 5 个同店商品。第一个商品为种子，可在冻结前更换。通用解析显示主图和详情图的推荐分组，可确认品牌、切换图位用途并拖动排序。同店商品沿用已确认规则。达到目标后进入已有的蒸馏交接流程。
