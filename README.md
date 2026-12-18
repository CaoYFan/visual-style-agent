# Visual Style Agent

从一个天猫商品出发，学习这家店的视觉风格，产出可以复用的 Skill，并用它给新商品出主图。

本文件只写现状：流程现在怎么走、怎么用。各阶段的演进记录见 [历史 README](docs/history/README-v4-log.md)，全部文档的现行/历史标注见 [文档索引](docs/README.md)。

## 流程：三个 Worker

三个 Worker 互不调用，只通过冻结的交接文件（带 sha256）衔接，由调度器在一个 Worker 完成时排入下一个。

| Worker | 做什么 | 交出什么 |
| --- | --- | --- |
| 采集 | 打开种子商品页，从店铺入口进店，在目录里**纯随机**挑同店另外 5 款，归档主图、详情图和 SKU/SKC 图片 | `collection-handoff.json` |
| 蒸馏 | 读采集结果，观察图片、归纳规则，写出 Skill | `distill-handoff.json` |
| 验收 | 文本验收：格式、完整性、隔离加载、两臂盲评和边界题（作答用文本模型 GLM，盲评打分用视觉模型 Qwen3.5-Omni，不让作答模型自评）；通过即发布 Skill。随后做效果验收：用一件非种子商品真实出图、自动检查、人工打分 | `acceptance-report.json`、`effect-report.json`、`effect-verdict.json` |

- 文本验收不通过时自动重新蒸馏，最多 2 次（`redistill-request.json` 带上需要返修的图位）。
- 效果验收不通过不会自动重蒸，由人在工作台决定是否「重新蒸馏」。
- 品类不限：同店随机挑款，不看销量、榜单和品类。种子页没写品类时，提交链接时可以填写。

## 环境与启动

需要 Python 3.12+、Node.js 22.19+、uv、npm，以及本机安装的 Chrome。

```sh
./scripts/setup.sh
./agent doctor
VSA_TMALL_LIVE_ENABLED=1 ./agent --data-dir .agent-data serve --with-worker --port 8765
```

打开 http://127.0.0.1:8765 进入工作台。采集使用本机专用的浏览器 profile，账号和 profile 用 `VSA_TMALL_ACCOUNT`、`VSA_TMALL_PROFILE` 指定；首次使用先登录：

```sh
VSA_TMALL_LIVE_ENABLED=1 ./agent platform-login --account "$TMALL_ACCOUNT" --profile "$TMALL_PROFILE" --url "$TMALL_ITEM_URL"
./agent platform-session --account "$TMALL_ACCOUNT" --profile "$TMALL_PROFILE"
```

不加 `VSA_TMALL_LIVE_ENABLED=1` 时不会访问天猫；默认的模型和出图后端都是 mock。

## 模型与预算：auto-distill.json

蒸馏、验收和效果验收出图用的模型、额度都读数据目录下的 `auto-distill.json`（或 `VSA_AUTO_DISTILL_CONFIG` 指向的文件）。常用字段：

- 模型与额度：`limits`、`model_budget`、`total_token_limit` 等，含义见 [接口说明](docs/api-v1.md) 与 [Relay Station](docs/relay-station.md)；
- `acceptance_render`：效果验收出图张数，不写时 3 张，写 `0` 不出图，范围 0～12；
- 出图模型为 `disabled` 时跳过效果验收出图。

采集完成时如果这个文件还不存在，任务停在「采集完整」，补上后在工作台点「开始蒸馏」继续。

## 工作台日常操作

- **新建采集任务**：粘贴天猫商品详情页链接；种子页没写品类时在「品类」里填，例如「打底衫」（只在页面没给品类时生效）。同一链接采集进行中再提交算重复，换了品类会提示冲突；采集结束后可以重新提交。
- **任务总览 / 流水线进度**：按采集、蒸馏、验收显示状态和用量。
  - 「开始蒸馏」：采集完整但当时缺配置的任务。
  - 「重新蒸馏」：蒸馏失败、自动重蒸 2 次后仍未通过、效果验收未通过时出现。每次只跑一次，再被拒不会自动重试。
- **效果验收**：对每张图按颜色、结构、纹理、标识（保真）和构图、光影、人物、版式（风格）打 1～5 分。自动检查全过、平均分 ≥ 3.5、每张图的保真维度都 ≥ 3 才算通过，结论写入后不可改。说明见 [效果验收](docs/effect-acceptance.md)。
- **全部 Skill**：查看 `FIDELITY.md`、下载 `.skill`；流水线发布的版本在流水线区「生成主图」（首批按主图位数，「继续」每批最多 6 张）或「下线版本」。
- **出图只走流水线**：旧流程的出图入口（「用此 Skill 生成」、采集项「生成效果图」、`/v1/generations`、带目标图的 `/v1/productions` 等）已停用，返回 410；历史结果照常查看和下载。确需临时恢复时设 `VSA_LEGACY_GENERATION=1`。

## 采集与账号保护

- 采集走 Playwright 控制的独立 Chrome（CDP），同账号按节奏访问：页面间隔 45～60 秒随机、每 10 分钟和每小时有上限；遇到登录、验证码、访问受限立即暂停该账号，需要人工处理后再恢复。细节见 [采集与会话契约](docs/adapters.md)。
- 每个账号每天最多打开 150 个页面，北京时间 0:00～7:00 不打开页面（`pacing.navigation_per_day`、`pacing.quiet_end_hour`，只能调得更保守）。到了限制任务自动暂停，到点（当天或次日 7:00）自动续跑，不需要人工处理。
- 图片从 CDN 下载，不带 Cookie。
- **风控时人工兜底：导入保存件**。账号被风控时，手动把种子商品和同店另外 5 款的详情页各保存一份（`.mhtml` 或 `.html`），放进同一个文件夹，在工作台「新建采集任务」下的「导入手动保存的商品页」填文件夹路径和种子链接，或运行 `./agent saved-import 文件夹 --seed 种子链接 [--category 品类]`。导入时逐个离线检查，不合格整批退回并说明原因；导入后不用采集账号、不受每日页数限制，图片按 CDN 原地址无 Cookie 下载原图，采集完成后照常交给蒸馏。
- 离线保存件检查：用 Chrome 另存的商品页（`.mhtml` 或 `.html`）可以用 `./agent saved-page 文件` 离线核对标题、品牌、图片和 SKU，全程不连天猫。配套的「保存给 Agent」Chrome 扩展在 `extensions/save-for-agent/`。说明见 [保存件解析](docs/collection-saved-pages.md)。

## 费用对账

`./agent model-reconcile --list` 查看待对账的模型调用；拿到供应商回执后用 `./agent model-reconcile JOB --call CALL --receipt receipt.json --note "依据"` 登记。命令只登记账单，不重新调用模型。

## 测试

```sh
.venv/bin/python -B .codex-local/tools/check.py      # 文档、环境、全部离线测试（约 10 分钟）
node --test services/pi-runner/*test.mjs              # pi-runner
```

`check.py` 给全量 pytest 留 30 分钟（`VSA_CHECK_TEST_TIMEOUT` 可调），其他命令 5 分钟。GitHub Actions「Offline regression」在每次推送时运行同样的检查。离线测试通过不代表真实采集、模型或出图效果通过；真实效果以工作台的效果验收为准。

最近两轮修复的验收标准和测试用例见 [P0 修复](docs/p0-fixes-acceptance.md)、[第二轮修复](docs/p1-fixes-acceptance.md)。

## 目录

| 路径 | 内容 |
| --- | --- |
| `src/visual_style_agent/` | Python 编排：调度、三 Worker（`pipeline_workers.py`）、采集（`tmall*.py`、`browser_session.py`）、蒸馏（`visual_distill.py`）、验收（`skill_acceptance.py`、`effect_acceptance.py`）、工作台（`workbench/`、`pipeline_workbench.py`） |
| `services/pi-runner/` | Node 端模型调用（pi-agent-core），由 Python 授权预算 |
| `extensions/save-for-agent/` | 「保存给 Agent」Chrome 扩展 |
| `config/` | 配置示例（不含真实凭据） |
| `docs/` | 文档，见 [文档索引](docs/README.md) |
| `tests/` | 离线测试 |
