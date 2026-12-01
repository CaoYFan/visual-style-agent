# V4 第三阶段：本地 API 与节点契约

这是面向后续前端的单用户本地后端，使用 Python 标准库 HTTP 服务。只绑定 `127.0.0.1`，尚未提供前端页面或多用户部署能力。生产 worker 与服务独立；服务启动时自动运行链接校验 worker。

## 启动

在项目根目录分别保持两个进程运行，数据目录必须相同：

```sh
./agent --data-dir .agent-data-batch serve --port 8765 --origin http://localhost:5173
./agent --data-dir .agent-data-batch worker --forever
```

服务输出 URL 和 token 文件位置；token 保存在数据目录的 `api-token`，权限为 0600。通用 API 和 `/operator` 使用 `Authorization: Bearer <文件内容>`。业务首页通过同源浏览器请求 `POST /v1/workbench/session` 建立作用域受限的本机会话，使用 HttpOnly、SameSite=Strict cookie。浏览器跨源须显式指定完整 Origin，并使用 Bearer 认证。素材接口校验目录边界及归档哈希。

CLI 同样可查询：`snapshot`、`tasks`、`nodes <run_id>`、`pending`、`events --after 0 --limit 100`、`batch-status <batch_id>`。API 与这些入口复用应用查询服务。旧 create/demo 独立任务在 `standalone_jobs` 展示，继续用原 CLI 操作。

## 输入与尽快反馈

`POST /v1/batches` 接受与 CLI 相同的 BatchSubmission 对象；HTTP 图片字段使用已上传的资产 ID。例：

```json
{
  "items": [
    {"kind":"url","value":"https://example.com/product/123","brand":{"namespace":"user","name":"品牌 A"},"category":"shoes"},
    "mock://catalog/B/bags/one"
  ]
}
```

链接输入字段应显式使用 `kind=url`。收到请求后先持久保存 Item 和校验记录，返回 202，Item 为 `validating`，不等待网络读取。独立校验 worker 最多并行四条，不占生产执行名额。通用校验有 6 秒进程时限（包括 DNS），天猫专用校验为 70 秒（含 Playwright/Chromium 启动、页面就绪与身份读取），排队等待时间另计；不承诺网络结果瞬时到达。SSE 与批次查询立即呈现状态变化，不需要等学习/生成结束。

| 校验结果 | 后续行为 |
| --- | --- |
| valid | 继续品牌/品类身份门槛；足够才归组并创建/合并生产 Run |
| invalid | 格式、禁止地址、404/410 或重定向异常；可更换链接或重试 |
| needs_input | 登录、验证码、访问限制或身份冲突；等待人工处理 |
| error | 网络错误、超时或服务器异常；保留原因并允许显式重试 |

HTTP 200 仅证明基础可访问，不证明平台商品真实或身份正确。可从页面 JSON-LD Product 读取品牌/品类/SKU，缺字段时等待补充；不从域名猜测品牌。自动身份按最终站点命名空间隔离，跨站同品牌需要显式身份或别名。用户声明与页面身份冲突先待处理。通用探测不执行页面 JavaScript；第四阶段新增天猫专用 Chrome 读取入口，但仅做了离线测试，未登录或采集真实账号。校验禁止私网/本机地址、凭据和非 web 端口，重定向重新检查 DNS，连接固定已检查的 IP 并保留 TLS 主机验证。

未经有效校验的链接不能通过 identify 绕过；replace-link 会作废旧结果重新校验。目标图片与简报等待同范围有效参考，避免先建空生产任务。已归组输入冻结，修改需新批次。旧第二阶段数据保留，不追溯重写历史执行。

第四阶段离线准备增加天猫详情链接特例：按 id 清理广告及 skuId 参数，保留原始输入来源；未取得同商品 ID 的结构化身份时返回 needs_input/tmall_session_verification_required。URL 参数只是未验证线索，HTTP 200 的空壳页和登录跳转不允许进入生产队列。指定 platform_adapter=visual_style_agent.tmall:TmallPlatform 后，校验和采集共用专用证据策略；支持本地 capture_manifest、公开 HTML 与受开关保护的 Playwright/Chromium/CDP 读取。真实页面通过受支持响应和商品参数 DOM 识别，相册/详情按来源保存，不再要求有 JSON-LD。缺匹配商品/品牌/品类/原图证据返回 needs_evidence，登录/验证码返回 login 并暂停对应账号；不使用 URL 参数或用户品牌声明绕过校验。详见 [采集契约](adapters.md)。

## 查询接口

以下路径均以 `/v1` 开头；返回 JSON，资产接口除外。

| 路径 | 内容 |
| --- | --- |
| GET /health、/schema、/workflow | 服务状态、JSON Schema、可展示的初始节点/边与动态转移 |
| GET /snapshot | 一致性快照：cursor、tasks、runs、batches、pending、standalone_jobs |
| GET /tasks、/tasks/{id} | 品牌任务、身份/别名、范围及执行历史 |
| GET /batches、/batches/{id}、/items/{id} | 输入归组、validation 结果/耗时/尝试、处理完成与全部接受分别统计 |
| GET /runs、/runs/{id}、/jobs | Run 状态、原因、进度、节点、审核、产物；jobs 还包含旧独立任务 |
| GET /runs/{id}/nodes | 节点当前状态与尝试历史、实际完成参考轮数 |
| GET /runs/{id}/reviews/{review_id} | 当前审核快照、哈希及通知状态 |
| GET /runs/{id}/stages/{stage_id} | 模型阶段结果 |
| GET /pending | 等待识别/校验、输入、预算、登录、对账、审核与通知失败的待办和动作 |
| GET /resources、/budgets/{scope}/{id} | 资源暂停/租约、预算及版本；scope 为 task 或 batch |
| GET /runs/{id}/artifacts/{sha256}、/assets/{sha256} | 注册且哈希未变化的图片/skill 下载 |
| GET /events、/runs/{id}/events | 持久事件分页；after、limit（1～1000） |
| GET /workbench、/workbench/runs/{id} | 本机业务工作台的队列和节点投影，以及任务采集进度、图片和 Skill；`images=1` 读取已登记的采集图片目录 |
| GET /workbench/skills、/workbench/skills/{id}/{sha256} | 已产出 Skill 版本目录与经归档哈希校验的 `SKILL.md` 预览 |
| GET /workbench/captures/{id}/{sha256} | 任务采集目录中的原有图片，绑定采集回执及文件哈希 |
| GET /workbench/images | 真实生成效果图和采集原图的相册目录 |
| POST /workbench/collections | 接收单个天猫商品详情页 `url`，沿用 `Idempotency-Key`。worker 按账号核验后留在原商品页采集，归档种子及同店同品牌参考的图片与 SKU/SKC 关联。传入 `pipeline_version: 4` 时，完整快照自动衔接蒸馏和验收 |
| POST /workbench/items/{item}/start-distill | 工作台「开始蒸馏」，空请求体，使用服务端模型及预算配置校验并复用已冻结图册。支持早期无流水线标记的采集任务。Bearer 接口 `/items/{item}/distill`（同一 `/workbench` 前缀）可显式提供蒸馏配置 |
| POST /workbench/items/{item}/redistill | 工作台「重新蒸馏」，空请求体。从失败、取消或验收退回后已结束的尝试重开，保留原记录。两个入口均进入共用蒸馏 Worker，由独立验收 Worker 对同一 Skill 执行四层检查 |
| GET /workbench/items/{id}/import-state | 获取补齐进度、商品清单及其哈希、上传记录和下次可复查时间 |
| POST /workbench/items/{id}/page-imports | 用 filename、relative_path、size、sha256 登记文件。返回 upload_id。单个文件最多 60 MiB，任务累计最多 1 GiB |
| POST /workbench/items/{id}/page-imports/{upload_id}/chunks | 发送 index 和 base64 编码的 data。按 4 MiB 原始字节分片，末片可较短，可重传同一分片 |
| POST /workbench/items/{id}/page-imports/{upload_id}/complete 或 /cancel | 校验整文件哈希并排队解析，或取消未完成的上传 |
| POST /workbench/collections | 传入 manual=true 可创建仅上传任务，shop_name 可选。未接入平台或空网址进入相同流程 |
| POST /workbench/items/{id}/page-imports/review | 按 product_id、list_hash 确认通用解析的品牌和图位。choices 可为空或按顺序列出每张图的 key、role |
| POST /workbench/items/{id}/page-imports/shop | 更新仅上传任务的可选店铺名称 shop_name |
| POST /workbench/items/{id}/page-imports/seed | 用 product_id 更换仅上传任务的种子商品 |
| POST /workbench/items/{id}/page-imports/confirm 或 /finish | 按 product_id 确认缺少店铺证据的商品，或按当前 list_hash 提前冻结达到最低数量的清单 |
| DELETE /workbench/items/{id}/page-imports/{product_id} | 在冻结前移除手动保存的商品 |
| POST /workbench/items/{id}/probe | 到建议时间后用原专用浏览器检查一次。两次检查至少相隔 2 小时 |
| POST /workbench/items/{id}/verify、/retry | 天猫明确要求登录或验证码时可打开专用浏览器。账号访问受限时后台停止请求，获得本机恢复回执后续跑原任务 |

节点 `kind` 为 graph/model/tool/check/compile，`status` 为 pending/running/retrying/succeeded/waiting_input/failed/skipped/cancelled。包含 node_key、parent、attempt、attempts、开始/结束/耗时、input_hash、outputs、reason/error、actions、metadata 和 version。Run 绑定 task_id；模型节点 metadata 包含 task/model_id，参考轮/商品信息在相应节点 metadata 中。每轮参考、每次返工和审核修订拥有独立 key。

用量为嵌套节点的包含式差值（`usage_scope=inclusive`），不能将父子节点相加算总成本；总量读 Run 的 usage。缓存重放仍可有新节点尝试，但模型/工具不会因此重复计费。旧账本可投影已完成节点，时间未知时返回 null，并标明 legacy 来源。流程可动态增加节点，不以节点数制造固定完成百分比；参考轮数和真实状态可直接展示。

第四阶段中转模型增加 provider_usage 回执列表（Run 与 standalone_jobs 均可查），包含实际返回的 token、cost、billing_unit 和阶段归属；相应用量变更通过持久 provider_usage 事件通知。缺字段代表未知，不等于零；不能将请求次数当实际 token/费用，也不能把 pi 未定价的兼容占位当免费。当前只通过离线 fixture 验证回执链路，未验证真实账单。

第四阶段 Run 增加 external_operations：stage、operation_id、external_id、status、directory 与 external_state。后者仅暴露 adapter/model/state/progress/started_at/poll_after_seconds/wait_reason/usage/last_error，不暴露上传映射和带签名的素材 URL。供应商 progress 是该次出图任务的 0～100 进度，不代表整个品牌任务进度。

Seedream 等待时 Run 为 queued/image_pending，command 为持久 poll_image，next_run_at 为下次查询时间；业务 Job 保持 waiting_input/image_pending。资源租约已释放，其他品牌可继续。此时不是人工待办；超时、认证错误、失败或结果未知才在 /pending 中列出对账/配置/取消动作。查询及重启恢复只读同一外部任务；成功后继续生成结果绑定、评估和审核。image_progress、image_reconciled 及账本变更事件用于触发重新读取 Run，既有 SSE 协议不变。

天猫本地低频休息也会释放执行资源：Run 为 queued/platform_budget，next_run_at 为持久到期时间，业务 waiting 记录 retry_at。生产 worker 到期自动续跑，不消耗失败重试次数，也不绕过任何账号暂停；命令尚未应用时保留原输入命令。链接校验阶段遇相同休息则 LinkCheck 保持 pending、Item 保持 validating，通过结果 retry_at 延迟重验，期间其他链接可继续；本地账号锁占用延迟 5 秒重验。登录/验证码/访问限制仍是人工待处理，即使异常携带时间也不自动恢复。SSE 继续使用已有状态/结果变更事件。

## SSE 与恢复

1. GET `/snapshot`，同时取得一致性数据和 cursor。
2. 用带认证的 fetch 请求 `/events?after=<cursor>`，加 `Accept: text/event-stream`；原生 EventSource 不能设置 Bearer header，前端应使用 fetch 流读取。
3. 每个帧有 `id`、`event`、JSON `data`；事件持久保存于 SQLite，与状态变更同事务提交。事件主要用于通知失效，按 entity/run ID 重新读取对应数据。
4. 断线后传最后处理的 `Last-Event-ID` 或 after。也可先用 JSON 分页补取，逐页保存 `next_cursor`，直到 `has_more=false`。消费者按事件 id 去重。

SSE 支持 `run_id` 过滤；游标始终是全局游标，JSON 页可能没有匹配事件但游标已推进。SSE 每 0.2 秒检查变化并发送心跳注释。断开前端不会取消生产 worker；重启服务后游标和事件仍在。事件暂无清理策略，长期运行容量治理留待后续。

## 写接口

所有 POST 使用 `Content-Type: application/json` 和唯一 `Idempotency-Key`（不超过 128 字符）。相同 key/路径/body 返回原响应；换 body 返回 409。幂等回执和业务写入同事务提交，失败不保留成功回执。重放返回最初结果，最新状态通过 GET 查询。

修改既有 Run/Item/Task、预算或资源时，还须提供最近 GET 的 `If-Match: <version>`，或 JSON 的 `expected_version`。缺版本返回 428，过期返回 409；重新读取后用新 key 提交。心跳续租不改变 Run 的业务版本。审核还绑定 review_id 与快照 hash，不能批准已经替换的审核。

| POST 路径（前缀 /v1） | 主要请求字段 |
| --- | --- |
| /batches | BatchSubmission，见 /schema |
| /assets | data：base64 图片，原始数据最多 5MB；返回冻结 PNG 的 id |
| /items/{id}/identify | brand、category、product_id、series、substyle |
| /items/{id}/retry-validation | 空对象 |
| /items/{id}/replace-link | value 及可选身份字段 |
| /runs/{id}/inputs | target_asset、brief、feedback，按等待原因提供 |
| /runs/{id}/resume、cancel | 空对象 |
| /runs/{id}/priority | priority |
| /runs/{id}/references | candidates、retry_unavailable，沿用 CLI 候选契约 |
| /runs/{id}/budget | model_requests、tool_calls、image_calls、stage_requests、stage_tools、timeout_seconds；只增限额 |
| /runs/{id}/reconcile | stage、manual、note、retry_failed，沿用对账契约 |
| /runs/{id}/reviews/{review_id}/decision | action=approve/changes/reject、hash，以及 scope/feedback/change_scope/output_ids |
| /runs/{id}/notifications/{review_id}/retry | 空对象，只重试通知 |
| /tasks/{id}/aliases | alias、namespace |
| /budgets/{scope}/{id} | limits，增加 task/batch 累计限额 |
| /resources/unblock | resource；处理登录原因后再明确 resume |
| /generations | source_run_id、skill_hash、可选 target_asset/mode/brief/config/budget；固定注册包建立新 Run，跳过学习 |

生产动作通常返回 202，表示命令已经持久入队，后续由生产 worker 消费。资产创建返回 201；别名/累计预算/解锁资源返回 200。错误响应为 `{ "error": "原因" }`；401 未认证、403 Origin/Host 不允许、404 未找到、409 冲突、413 请求过大、415 格式错误，其余无效输入通常为 400。

本阶段测试使用隔离目录、离线页面 fixture 与真实本机 HTTP/SSE 通信，不调用付费模型或真实平台账号；测试通过不等于真实品牌效果验收。


第四阶段采集新增 platform_budget（有本地 retry_at 的休息到期自动恢复，无时间的操作预算等待显式 resume）、platform_timeout/platform_connection（有限退避后可 resume）、platform_configuration（配置平台并建立新 Run）。登录失效继续使用 login，先在本机 platform-login 修复，再显式解除资源暂停。Cookie/LocalStorage 仅保存在本机私有 profile，不进入 HTTP 查询或 SSE；当前会话管理使用 CLI，未新增传输 Cookie 的 HTTP 接口。

平台限制新增platform_restricted，不能按platform_budget到期续跑，也不自动重试。Pending的受限Item actions为空；受限Run提供inspect_platform_restriction/cancel，同账号排队任务隐藏直接解锁提示。/resources/unblock对该原因要求本机原商品访问核验回执（status=active、access_verified=true），否则报错并保留暂停。先用platform-login核验原商品完整参数与详情，再显式解除资源暂停，最后通过CLI/API重试原链接或resume；没有通过HTTP上传/复制Cookie的恢复接口。

## 学习审核与模型费用（V4 离线实现）

`GET /v1/runs/{id}` 新增 learning_reviews、accepted_learning 和 model_budget。费用账户区分 used/reserved/ceiling/currency，amount 为整数纳币种单位（10^9 为一单位），不与原请求数预算混用；calls 显示持久 call_id、冻结预留、实际回执与 reserved/unknown/settled/overrun。原 provider_usage 保留服务单位，不冒充人民币。`GET /v1/runs/{id}/learning-reviews/{review_id}` 返回独立审核快照。

写接口仍须 Bearer、Idempotency-Key 和当前 Run 的 If-Match/expected_version；托管动作先进持久命令，由 worker 执行，不在 HTTP 请求内调用模型。

| POST 路径 | 请求体与边界 |
| --- | --- |
| /v1/runs/{id}/learning-reviews/{review_id}/decision | action=approve/changes/reject、hash；changes 必须 feedback，可选布尔 refresh_observations=true，使用冻结选图重新观察后返修。刷新仅适用于有多图证据的包，仍需预算授权；决定只绑定当前学习包，旧哈希 409；不使用图片审核的 scope/output_ids |
| /v1/runs/{id}/model-budget | 二选一：scope=run/task/batch＋limits={input_tokens,output_tokens,amount}；或 call_id＋receipt。上限只增、用量不清零，重复回执幂等、冲突拒绝；取消任务仅允许账单对账，不重启模型 |

`learning_review` 的待办为 inspect_learning_package/approve_learning/request_learning_changes/reject_learning/cancel；`model_budget_unknown` 为 reconcile_model_usage/cancel；`model_budget_exceeded` 为 increase_model_budget/cancel。学习返修创建新版本/新审核快照，保留旧包与决定。接受完成学习 Run，拒绝取消；二者均不进入图片节点。

model-budget 另支持明确的 `allow_unknown_call` 与必填 `note`：仅跳过指定 unknown 用量的阻塞，原状态与费用预留保留，不是零费结算，不适用于仍 reserved 的请求。默认行为仍为未知费用停止；后续新请求照常受预算授权。

图片 `reconcile` 可显式提供 `retry_unknown=原 operation_id` 和 `note`，授权无任务 ID 的原操作追加一次新尝试。该决定必须绑定当前原操作 ID，不能用于已有任务 ID、已取消任务、陈旧操作或与 manual/retry_failed 混用；旧结果未知状态、费用预留与操作历史保留，新尝试仍需图片次数和金额授权。CLI 对应 `reconcile RUN --stage STAGE --retry-unknown OPERATION_ID --note '明确授权说明'`。普通查询与恢复默认不会重复提交。

SSE 沿用 /v1/events 的游标恢复，新增 learning_reviews.changed、learning_decisions.changed、accepted_learning.changed、visual_inputs.changed、model_budget.changed 和 model_call.changed。费用变更同时携带账户 scope/id；Task/Batch 汇总事件不冒充某个 Run。模型 token 流式输出与前端页面不在本轮范围。

## 单链接完整制作与结果包

- POST /v1/productions：url、完整 config、可选 brief/target_asset。只接受商品美工路径；强制 require_learning_review，学习专用配置不可冒充制作配置。真实配置缺价格、金额/生图预留、外发许可或执行环境时在提交前拒绝，不启动平台或服务。mock 配置只能使用显式 mock:// 链接。已有 SK 从私有环境读取，配置/API 不接受直接嵌入 token。返回批次，继续由链接 worker 校验再归组/入队；幂等规则同 batches。
- require_learning_review 的完整 Run 在学习接受后继续 target_input；补目标图后生成并停在独立图片审核。任一包级返修必须先接受新的学习审核快照，旧决定不批准新包。
- GET /v1/runs/{id}/delivery：已启动 Run 的完整制作快照，包含规则适用范围/缺失维度、学习包、生成结果、两个审核状态、操作证明和费用；real_effects_validated 始终不以机器通过或 mock 接受冒充真实泛化验收。
- POST /v1/runs/{id}/delivery：空 body，须当前 Run If-Match 和 Idempotency-Key，导出不可变 production-result.zip 并登记产物。等待中可导出部分包；flow_complete 仍为 false。GET /v1/runs/{id}/artifacts/{sha256} 下载 ZIP，原路径/哈希校验继续有效，SSE 新增 delivery.created。

image_budget 给每次图片操作配置 model_id 和 amount_per_operation，使用 model_budget.currency；同一金额账户累计文本、视觉与图片费用。模型费仍按 token 回执结算，图片费必须有明确 cost/billing_unit；人工对账 image call_id 时 receipt 可为 model/cost/billing_unit，无需虚构 prompt/completion tokens。operation_view 新增 cost_call_id，未知费用不释放预留，已知超额保持 model_budget_exceeded。


### 单次流程合计 Token 上限（2026-11-14）

新配置 `AgentConfig.total_token_limit` 默认 1000000，允许更低，最大 1000000；一个 Run 从学习、包返修到制作/质检的全部模型请求累计输入＋输出，不因重启、返修或恢复清零。它与 model_budget 的输入/输出分项、金额、请求次数限制同时生效；达到或无法预留下一请求时等待 model_budget_exceeded，释放队列执行资源。仅增输入/输出或金额上限不能绕过这项冻结合计限制。

`model_budget.total_tokens` 投影返回 ceiling/used/reserved/remaining/overrun；used/reserved 为 Run 的输入输出账户之和，推理 token 已包含在输出时不重复计数，缓存输入仍计入。既有记录没有 total_token_limit 时 ceiling/remaining 为 null，保留其原冻结策略与历史用量，不追溯改写。新请求提交前必须有足够的保守上下文与输出预留；临近上限可收紧单次输入预留，当前上下文估计仍必须装得下。未知回执保留预留，显式跳过未知请求也不清空它。

生产入口使用 model_budget 做持久 Token 授权；仅有 total_token_limit 而缺失 model_budget 的真实配置仍不能通过生产预检。纯采集不会产生模型 Token；图片服务只按实际回执展示用量，未报告 Token 时不能冒称 0。若供应商实际返回超出已授权预留的用量，先保存实际值并停止；本地限制不能撤回这笔已发生的上游用量，不承诺供应商违反上限时仍绝不超报。


### 本地工作台、选图预览和 V3 提交恢复（2026-11-14）

`./agent --data-dir DATA serve --with-worker --port 8765` 在原 API 同源提供工作台。`--with-worker` 可选，明确开启一个生产执行器；不传则仍由独立 worker 推进。只监听 127.0.0.1，真实采集通过 `VSA_TMALL_LIVE_ENABLED=1` 启用。Host、Origin 校验和 CSP 生效。业务首页会话可读取工作台数据和素材，并提交服务端允许的按钮操作。「开始蒸馏」和「重新蒸馏」沿用服务端模型及预算配置。操作工作台继续使用内存中的 Bearer，CLI 显示 token 文件位置。

工作台支持批量链接提交、品牌/状态筛选、节点尝试、Token 额度、待处理事项、学习包审核、上传自己的商品图、独立图片审核/返修/拒绝、取消、原任务查询和明确的 V3 幂等恢复。POST /v1/productions 的 url 可为一个字符串或 1～100 个链接的数组，多链接仍同品牌同范围归组；多链接不能同时指定一个含糊的 target_asset，学习后逐 Run 补图。界面不会将真实链接作为 MOCK 素材运行。所有操作沿用版本/幂等/审核哈希，页面不自动提交接受决定。

GET /v1/standalone/{id} 只读显示原独立 CLI 任务的进度、待办、审核、Token 和产物；历史独立任务在工作台不转成队列任务，也不伪造历史预算归属，写决定仍用原 CLI。GET /v1/runs/{id}/learning-inputs 返回产品选图、原相册序号、裁片、源/预览哈希、selection_policy/selection_version 和 coverage；whole_album_analyzed 始终 false。预览图片须经带 Bearer 的产物接口读取。已成功图片操作即使质检或预算暂停也可预览，不伪装成已通过质量验收。

POST /v1/runs/{id}/reconcile 增加 `recover_submission=原 operation_id` 与非空 note；也可用 `./agent reconcile RUN --stage STAGE --recover-submission OPERATION_ID --note '恢复原提交'`。只针对无 external_id 的 running V3 操作，拒绝与 manual/retry_failed/retry_unknown 混用，取消后禁止恢复。保留原图片费用/次数预留，使用冻结 body/校验和/原 Idempotency-Key 和凭据绑定，不创建新请求身份；若已有受理回执含 Job ID，直接提取，不再 POST；取得 Job ID 后只 GET 查询。实际幂等仍依赖网关契约，不宣称跨系统 exactly-once。请求、租户/模型、凭据变更或缺失校验材料时停止，不能改 key 或换 Client 来“恢复”。


### 整图视图与布局模板（D2）

GET /v1/runs/{id}/learning-inputs 在新view_version=2回执的每张图增加source_size、full_preview_sha256和full_preview_url；原preview_url仍为细节裁片。旧回执不伪造这些字段。四个来源不等于仅有四个传输视图，实际长图会附加局部，仍是四份源图证据。

GET /v1/runs/{id}/presentation 返回available、skill_hash、is_mock、version、groups、templates、whole_album_analyzed=false、effectiveness_validated=false。templates记录坐标系、服装/人物/标签、分类理由/core/例外及overlay_url；groups以图位/场景/配色/表现组合分组，independent_products按独立商品统计。无已编译模板时available=false；旧D1模板没有分组/整图信息时不补造。所有资源URL继续走原Bearer认证、文件边界与SHA校验。读取不会触发模型、补图或生成。

叠框仅是已归档观察的可视化，不能当作真实分割、字体识别或80%风格还原证明。框相对source_normalized还是selected_preview_normalized必须按各模板标记理解；前端不得把局部坐标覆盖到整图。

### 冻结制作与独立验收（D3/D4）

新建任务配置可启用 `controlled_production=true`，要求 `learning_images=true`、`presentation_learning_version=2`、`require_learning_review=true`、明确的 `model_budget`、一张输出，`total_token_limit` 仍最多 1000000。旧任务默认沿用原链路，不追溯升级。需使用具有完整图模板的 D2 学习包；旧裁片模板不能充当完整图。

- `GET /v1/production-capabilities`：本项目已接入 reference_image、本机 composite 和确定性标签；masked_edit/try_on 为 false，表示本项目适配器没有已验证契约，并非断言供应商完全不支持。
- `GET /v1/runs/{id}/presentation`：模板增加 `full_preview_url`，配合原 `overlay_url` 选择主参考；仍要求 Bearer 认证。
- `POST /v1/runs/{id}/inputs`：在 production_selection 等等待状态提交 `production`，带原有版本和幂等键。例：`{"production":{"skill_hash":"当前包SHA","source_asset_id":"seed:1","strategy":"reference_image","labels":[]}}`。单模板的服装/人物框来自已核验归档，规划与图片后端使用同一张完整参考，不拼接不同子风格。
- `labels` 是显式替换列表，如 `[{"index":0,"text":"自有已核实文案"}]`；不自动复制来源品牌/价格/性能。删掉来源标签或人物需 `conditional_adaptation=true`，并标为受限适配。`include_model=false` 仅省略人物要求，不能当作已实现换装。
- composite 额外需要通过 `/v1/assets` 上传后的 `mask_asset`；可提供 `background_asset`，或为纯色棚拍明确选择 `background_color`。遮罩必须与目标原图同尺寸、灰度且非空。复杂场景需要干净背景，不直接把原参考中的衣服贴入结果。API 不接任意本机素材路径；CLI 允许用户自己的本机路径。
- 标签使用服务端新任务配置的绝对 `label_font` 路径，按 SHA 冻结；未知字重/层级、颜色、形状、字高或文案溢出暂停，不能悄悄猜测/裁断。字体家族匹配未验证；圆角按短边20%确定渲染并记入回执，不声称量得来源圆角。
- 图片原始回执保持不变；本机图层合成有单独 `composition_id`、输入/输出哈希、缩放/位置、字体与标签记录。实际等比适配框保存在 transform 中。计划/输出观察叠框分别标明用途，不把计划框冒充实测。认证 artifacts API 提供最终图与叠框。

完成后先分别执行商品像素核验和 `evaluate_style`；后者只报告各维度的参考观察、输出观察、match/mismatch/uncertain 和返修建议，不自报数值分数。人工接受接口沿用 `/reviews/{review}/decision`，但受控流程的 approve 必须附 `assessment`：

```json
{"action":"approve","hash":"当前审核SHA","assessment":{"ratings":{"composition":3,"background":3,"lighting":3,"detail":3},"product_verdict":"pass","note":"实际逐项观察说明","conditional_acceptance":true}}
```

实际 ratings 键必须精确等于该结果冻结 `style_card.weights`（有人物/标签则额外有 model/labels）；值为严格整数0～4。默认权重25/20/20/15/10/10，无适用项在制作前决定，剩余权重归一到100。≥80且每项≥3、无受限适配才记通过；≥70但未达到上述条件须显式选择 conditional_acceptance，记有条件接受；低于70、商品 fail/uncertain 均不能接受，记录明确商品 mismatch 也必须先返修。量表是待真实样本校准的验收口径，不等于模型测得的还原百分比。审核记录绑定原快照，学习包接受仍独立。

`changes` 后局部标签返修可提交 `strategy=label_repair` 与该 run 成功原始图片操作的 `base_stage`，仍用相同 skill/目标/主参考/服装与人物框；不再提交生图。composite 可按同一冻结背景/遮罩重新渲染标签；两者都使用新回执和新审核。`max_local_repairs` 默认2；超限暂停。换模板、换商品或改变图层范围需新制作任务，经 `/v1/generations` 从受控源任务派生时自动继承同一轮次预算，不能关闭受控模式。

同一 SQLite 中的受控轮次累计文本/视觉 Token、输入/输出/金额预留以及请求/生图次数。新子任务不重置上限，未知请求保留预留并暂停本轮后续请求；其他品牌/轮次独立。快照 `model_budget.total_tokens.round_id` 和 `round.members/unresolved_calls` 可核查共同用量。跨独立数据目录不宣称全局封顶；供应商超报仍记录实际 overrun 并立即停止。

CLI 对应 `input JOB --production selection.json`、`approve JOB --review REVIEW --hash HASH --assessment assessment.json`；素材和配置仍留在本机，不把密钥写入这些文件。完整导出包包含图层回执、最终图/原始底图、选定参考、遮罩/背景/字体及布局预览；原审核快照哈希不改写。


### 自动编译与 Codex skill 导出

新建`custom + learning_only + learning_images + 成对模型`任务会冻结`learning_compilation_version=1`；历史配置缺字段时不自动升级。综合与作者节点采用精简但保留全量事实/引用/图位的上下文，低思考流式请求，空正文/非法JSON或语义引用错误最多补正一次；每次调用独立授权与记账，未知用量先暂停。作者配方绑定真实模板与已知规则，成功后自动生成自包含Codex skill ZIP。

Agent摘要及Run详情增加`codex_skill_exports`，每项含`name/directory/entry/archive/sha256/source_artifact_sha256/runtime_revision/selected_sources/rules/recipes`等信息。`artifacts`增加`kind=codex_skill`，沿用`GET /v1/runs/{run_id}/artifacts/{sha256}`下载；归档须处于对应任务目录内并匹配登记哈希，变更后返回409。导出和学习审核接受分别记录；生成skill不会自动接受学习包或授权生图。

## 标准 Skill 流水线

`GET /v1/workbench` 的 `pipeline` 列表返回各阶段的状态、原因、用量及已发布版本的验收报告。以下写操作沿用工作台的鉴权与幂等键。

| 路径 | 输入与结果 |
|---|---|
| POST /v1/workbench/pipeline/{验收运行}/generate | 提交 `version`、目标商品图片 `data` 和 `category`，返回首批的 `run_id` |
| POST /v1/workbench/pipeline/{出图运行}/continue 或 /redo | 提交当前批次 `hash`，分别继续最多六个位或仅补做待补位置。过期哈希返回 409 |
| POST /v1/workbench/pipeline/{验收运行}/reference | 提交 `version`、`position` 与布尔值 `pure_rules`，保存该版本的图位开关 |
| POST /v1/workbench/pipeline/{验收运行}/offline | 提交 `version` 后下线，历史包和已完成图仍可查看 |
| GET /v1/workbench/pipeline/{验收运行}/download | 下载包含运行规则、参考图和 FIDELITY.md 的包 |
| GET /v1/workbench/pipeline/{出图运行}/images/{图位} | 下载对应图位的最终图片 |

## 第五轮平台账号与采集

工作台提交商品沿用 POST /v1/workbench/collections。除 url、pipeline_version 外，可传 profile_id 指定当前平台已就绪的专用账号，并用 supplements 传入最多五条同品牌商品链接。返回任务按规范商品 ID 去重。新平台需要通过准入且开启对应环境开关。

平台账号页通过 GET /v1/workbench/platform-accounts 查看平台版本、准入缺项、账号状态与改版工单。POST /v1/workbench/platform-accounts/add 接受 platform 和 label；login、confirm 两个动作接受 platform 和 profile_id。登录在独立 Chrome 配置中由操作者完成。

新任务冻结 platform、platform_package_version 和 platform_package_sha256。改版候选使用本地命令 platform-repair-propose 生成；人工在工作台确认候选哈希后发布。recollect 以新版本创建任务，旧快照和旧版本任务保留。总开关 VSA_PLATFORM_REGISTRY_ENABLED=0 恢复原天猫入口。

内部试采通过命令执行。例：<code>./agent --data-dir .agent-data platform-pilot 商品链接 --profile-id 专用账号ID</code>。该命令核对已复查的天猫真实回归、当前包的人工定稿夹具、实页勘察与审核人，再将采集结果写入本地数据目录的 platform-pilots。公开开关仍要求三套真实采集以及真实 Skill 验收。

准入文件放在 platforms/admissions/平台ID/包SHA/review.json，reviewer 为审核人。survey、fixtures、captures、acceptance、tmall_regression 各列出证据文件的相对 file 和 sha256。证据 JSON 应给出 platform 和 is_mock。勘察按独立 product_id、store 和 category 计数，京东另核对 store_type。夹具含 reviewer、order_reviewed 和当前平台包哈希；采集记录含 store、complete、order_reviewed 和包哈希；真实验收含 run_id、passed 和包哈希；天猫回归还核对主图顺序人工确认。

### 唯品会内部验收

先运行 `./agent platform-tmall-offline-check`，再使用 `./agent platform-survey --platform vip --url 商品链接` 单页勘察。勘察使用专用账号和试采节奏，只保存商品 DOM 的脱敏片段与图位证据。类目优先取面包屑，其次匹配商品名称与 SKU 名称。无命中或类目冲突时，文本模型只接收商品名称、SKU 名称与品牌，回执记入数据目录中已有的模型账本。类目无法确定时保留样本待审。离线天猫回归只适用于唯品会内部试采，证据绑定当前 HEAD、天猫包和日志哈希。账号持有人恢复原商品后，在同一勘察命令加 `--recheck-original`，仅复查已绑定账号暂停记录中的原链接一次。商品证据、身份和冷却期复核通过后恢复。查看计数与缺项使用 `./agent platform-admission-status --platform vip`。

变更包后用 `./agent platform-survey-rebind --platform vip` 重放私有快照，快照和预期图位哈希须通过校验。该命令在本地 DOM 中运行目标包的选择器，仅使用已有的模型回执。有待判断项时，运行 `./agent platform-survey-infer --platform vip`，再重建一次。多个旧包同时存在时用 `--from-package 原包哈希` 指定来源。定稿冻结时会自动重建并绑定人工修改。

`./agent platform-admission-review --platform vip` 输出本地审核页。指定审核人 caoyifan 逐件核对主图顺序、类目和识别依据，可修改类目，填写姓名并导出决定。使用 `./agent platform-admission-review --platform vip --import decision.json` 导入。全部待定稿样本获准后，Agent 回放夹具并冻结包含这些夹具的新包。勘察与有效离线基线可追溯到旧包，采集与 Skill 验收重新按新包绑定。审核页采用本机文件及手工署名，身份凭据由本机操作者管理。

用 `./agent platform-pilot --url 商品链接` 分别试采每个档期，再导出审核页核对每件商品。唯品会种子推荐不足时，可在同一条命令后重复使用 `--candidate-url 商品链接` 补充同档期参考商品。Agent 从断点继续，保留种子原始推荐，按实页核对品牌与档期后才计入。完整且顺序已审核的三个不同档期计入正式准入。用 `./agent platform-pilot-accept --manifest 清单路径 --config 生产配置` 启动冻结蒸馏。经授权的流程测试可加 `--provider-token-limits`，让这一套试采使用中转模型支持的输出上限，并暂停累计 token 限额。费用、调用次数和人工审核继续按原配置执行。原任务因输出截断暂停时，可用同一清单和该参数续跑。任务和模型账本保存在数据目录的 `platform-pilot-runs/任务ID`，使用现有学习审核。运行 `./agent platform-admission-review --platform vip --job 任务ID` 导出 Skill 审核页并按前述方式导入。拒绝原因及批准结果绑定 Skill 哈希和任务编号。正式开放另需天猫真实回归、真实 Skill 验收及用户决定的开关。


在本地数据目录配置独立的 platform-repair.json 后，空闲 Worker 会从已有故障快照提出一次修复建议。修复模型需要单独授权的文本预算和零出图额度。回放失败会留下结果，回放通过的候选进入人工审核。


### 蒸馏产物目录

Python Agent 的新产物返回 `directory` 和 `entry`，分别指向本地 Skill 目录和其中的 `SKILL.md`。同级的 `references/` 保存规则与参考资料。套图或生产交付 ZIP 内直接包含该目录。

工作台通过 `GET /v1/workbench/skills/{run_id}/{sha256}?file=SKILL.md` 获取文件清单与正文，也可以按清单读取 `references/` 中的单个文件。工作台的 ZIP 下载保留最外层 Skill 目录。原始归档 `archive` 与 `sha256` 用于校验、执行和复用，历史审核快照继续按原归档哈希核验。


## 蒸馏候选审核

工作台打开 `/skill-review?run=任务ID`。读取 `GET /v1/workbench/items/{run_id}/skill-review` 可得到冻结文件、审核哈希、四层验收结果和允许的动作。指定 `?review=审核ID` 可读取历史快照。未完成的层显示为未执行。

视觉候选在工作台显示逐位出图单、参考图和场景适配表状态。每份出图单列出本位版式、参考图场景和替换场景。使用 Skill 时先取得逐位计划，回复“出”后按计划出图。缺少适配表或商品特征时，中性影棚和信息图保留本位场景，其他图位使用白底影棚。可填写意见并直接选择通过、二次蒸馏或重新蒸馏。重新蒸馏默认复用实测。遇到字段等待时，页面向 `POST /v1/workbench/items/{run_id}/skill-wait` 提交当前等待快照的 `hash` 和所选 `choice`，记录处理人和处理方式后重新入队。

在页面提交决定使用 `POST /v1/workbench/items/{run_id}/skill-review`，使用同源浏览器会话，携带 `Idempotency-Key`，请求体包含当前 `review_id`、`hash` 和 `action`。离线导入需要审核人填写姓名及本人确认，并在交互终端核对导出内容后输入 `yes`。

提交二次蒸馏时，任意非空意见都会进入模型规划。仅开启自查且没有可修改项时返回 400。模型无法将原话对应到候选内容时，视觉任务以 `plan_unresolved` 正常结束，学习任务回到原学习版本的审核节点。审核页显示原因并回填原话，可用新的审核哈希再次提交。提交前显示预计上限，计划冻结后按具体对象更新工作量。

| action | 参数与结果 |
| --- | --- |
| `approve` | 发布当前视觉候选。格式、完整性和加载测试均须通过。盲评对照仅供参考。 |
| `second` | 提供 `opinion` 或 `self_check: true`。意见和自查可合用。下一版显示冻结计划、来源与变更文件。 |
| `redistill` | 必填布尔值 `reuse_measurements`，可选 `redistill_reason`。复用同一采集，待新版本批准后切换发布。 |
| `discard` | 记录作废决定，保留审核历史。 |

同一决定重复提交返回原结果，过期哈希返回 409。模拟候选只允许重新蒸馏或作废。唯品会准入通过本地审核页导出决定，由 caoyifan 审核。审核目录只读复查命令为 `./agent skill-recheck 目录`。

若视觉蒸馏曾因已结算的自动修正补丁校验失败而终止，可执行 `./agent --data-dir 数据目录 queue-resume-autofix RUN`，再由 Worker 续跑。恢复入口核对原任务、供应商回执和成功阶段哈希。被拒补丁消耗原有修正轮次，剩余问题随候选交给自动验收。若已成功的写作回执仅因参考图短名而无法组装，可用同一命令绑定唯一匹配的图片路径，再从缓存组装。耗尽修正轮次时，候选中的来源卖点字段标记为“待补蒸馏”，原始回执保留，该问题继续阻止批准。
