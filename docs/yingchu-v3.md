# 映初 V3 网关接入记录

## Seedream 图片业务接口：真实验收（2026-11-14）

本节是最新图片接入状态；下文 GLM V3 离线方案及旧 Key 的 401 是历史记录，文本/视觉服务仍走 Relay Station。用户授权从 echoaigc-v2 的本地环境文件读取业务凭据，实际变量名是 MODEL_GATEWAY_SK，已私密映射为本项目 VSA_YINGCHU_IMAGE_SK，权限 0600；源项目未改动。OpenCLI 仅阅读测试站文档和现有配置，未创建 Client、发布模型、切换 TEST 或注册/修改回调。

- 固定已验 HTTPS 地址为 https://test.v3.model.yingchukeji.com；业务 SK 的 contract 与 pricing-contract 只读请求均 HTTP 200。模型 doubao-seedream-5-0-pro、能力 image.generate，契约 revision 为 sha256:28964ab4c9ebdcb2f6dc879ddad3fab8e9c29d66cc9b4b1c35bb9adcdba6da58。不是将旧 Relay 的 /v1 图片适配器直接换域名。
- 本地工厂 `visual_style_agent.yingchu_images:YingchuImages`，image_options 包括 tenant_id（正整数，本次 1）、asset_urls（冻结图片 SHA-256→已有公开 HTTPS 素材 URL）、model_id、poll_interval_seconds（至少 3）、pending_timeout_seconds、allow_remote_assets（由顶层授权注入）。目前只支持一张 1024×1024 PNG，不静默裁切或改尺寸；参考图最多十张。本轮重用原七份上传素材，没有实现/宣称 V3 原生上传接口。
- 请求在 PiRuntime → Node → Python 图片工具的授权/费用链路内提交：POST /v3/invocations，body 为 tenantId/model/capability/input/metadata；提交前持久保存精确 body、稳定 Idempotency-Key，HTTP 200 受理后先保存完整回执，再提取 jobId。元数据 client_request_id 绑定本地 operation_id；没有将业务 SK 写入请求记录。
- GET /v3/jobs/{jobId} 只查原任务，queued/running 让出执行名额，队列重启不再创建任务。回调可选，本次没有注册回调，轮询足以取得最终结果。dryRun 或缺少上游提交确认不能作为真实图片成功；未知提交保留原预留，不自动重提。当前尚无自动恢复“无 jobId 但提交可能已受理”的重放入口，只保存幂等材料供后续明确对账。
- **真实回执差异**：output 返回 images 单元素数组及 image_url/url 别名；billing 有 cost/billing_unit，但没有 priced=true。已支持这个实际结构并拒绝相互冲突的图片 URL。不能把整个回执误当旧 Relay 的 id/data。原回执在校验前已保存，本次解析修复只查询同一个 Job，没有再次付费提交。
- 下载沿用无凭据媒体传输与路径/哈希/格式/尺寸校验。首次真实验证中，dryRun=false/upstreamSubmitted=true，实际下载 PNG 1024×1024。
- 参考价卡 0.051 USD（1K 基价 0.0366＋六份附加素材 0.0144）不是实际扣费，也不换算为 credit。实际生图 billing.cost 为 **0.04960000 credit**，没有图片 token 回执；未伪填 0 token。新 Run 从旧 8 credit 本地额度扣除已用和未知预留后获得 5.499343410 credit 上限；本张提交以 1 credit 风险预留保护，实际回执同币种结算后释放差额。这不是服务商硬额度保证。
- 新 Run 共九次文本/视觉请求（含一次补充质检节点的两次模型请求），实际 209413 输入＋1157 输出＝210570 token、0.139916 credit；加生图本次 **0.18951600 credit**。旧任务两笔 Relay 图片及一笔用户要求只记录的视觉未知费用继续保留，未被结算为零。

**效果未验收**：首轮自动质检 passed=false，但 issues 都是正面描述；加强细节对照提示后的一次复核又误报输出中可见的领纹和胸标消失，不能将其当作可靠质检事实。人工对照确认背景/去衣架/无促销文案成立，领口闭合与门襟呈现有变化；原图领口遮挡导致总纽扣数不确定，不断言新增纽扣。已保留原质检和复核，任务停在 needs_revision，没有自动接受图片或再次生图。优先解决目标细节证据和质检可靠性，再由用户决定是否返修。

实际请求、用量与人工对照记录（本机验收记录）、完整当前状态（本机验收记录）、补充质检原结果（本机验收记录）、导出位置与哈希（本机验收记录）。

## GLM V3 离线方案与旧鉴权历史

最新地址已按用户要求切换回 Relay Station，模型目录只读鉴权 HTTP 200；本页 V3 接入及 401 保留为历史记录，不再代表当前地址配置。详见 [最新 Relay GLM 记录](relay-station.md)。

凭据仅存于本机 `.env`，租户标识保存在本机配置。历史只读 GLM contract 核验曾返回 **HTTP 401**；没有继续提交模型、图片或素材。该结果不能区分密钥失效、类型或环境不匹配；需核对 V3 业务 Client 的 SK。生产模型 transport 仍未启用。

2026-11-13。用户已选择 GLM 5.3，并明确只做离线改造，不授权真实调用。使用 opencli-usage/opencli-browser 读取 [模型列表](https://v3.model.yingchukeji.com/pricing) 和页面提供的 [对外 API 文档](https://v3.model.yingchukeji.com/v3/ops/docs/api)。仅查看列表/参数和文档，没有创建 SK、修改/发布参数、切换 TEST、提交模型请求、注册回调或查看密钥值；浏览器会话已释放。

## 接入事实

- 目录中 `glm-5.3` 已启用，能力为 `text.generate`；不要误选停用的 `baidu-qianfan-glm-5.3`。
- 此服务是独立 V3 网关，不是旧 Relay Station 的 `/v1`。公开业务鉴权为 `Authorization: Bearer <业务 SK>`，文档前缀示例 `sk-mg-...`。不能拿浏览器运维登录 accessToken、账号密码或上游厂商 Key 代替。
- 拟使用页面同源 HTTPS 入口 `https://v3.model.yingchukeji.com/v3/chat/completions`，文档规定该接口仅 SSE、`stream=true`，有 `tenantId` 或 `X-Tenant-Id` 的正整数租户标识；projectId/userId 按业务需要提供。文档基础地址另写内部 `http://{host}:16002` 模板，公网反向代理和该模型实际 stream 能力仍要在业务契约中核验。
- 先只读获取 `GET /v3/models`、`/v3/models/{model}/contract` 与 `pricing-contract`，绑定实际 `revision`、inputSchema 和 invocationModes。模型需绑定支持该接口的 openai-compatible provider，不能只凭目录显示“启用”就认为 SSE 可用。
- 异步接口是 `POST /v3/invocations`，返回 jobId 后查询 `/v3/jobs/{jobId}`。仅该提交接口支持 Idempotency-Key；不能给 SSE 凭空承诺幂等重试。若实际只支持 async，要另补文本任务持久化/对账，不能复用生图授权或盲重提。
- 参数画布显示 tools、tool_choice、messages、temperature、max_tokens、reasoning_effort、stream；max_tokens 为 1～131072，messages 为 1～64 项。所见消息子字段只有 role/content：tool_calls、tool_call_id、reasoning_content 等完整续接字段是否在已发布契约中放行，尚待业务 SK 只读核验。没有修改后台参数来“让测试通过”；必要时由网关管理方补充并发布契约。
- 画布说明文本/音频按上游实际用量结算，无固定标价节点。公开定价/报价只是参考，不是最终扣费凭据。本轮没有获取或批准人民币预算，之前 30 元提议不生效；没有据此编造单价、Token 折算或硬费用封顶。

## 本轮已实现

1. AgentConfig 增加成对 text_model/vision_model 配置；PiRuntime 按节点路由，文本节点不发图片，视觉节点仍独立使用原 Qwen 服务。节点记录实际 model_id，模型/参数/职责进入缓存身份；同一已提交 stage 换配置会明确拒绝，需新 stage/Run，不静默复用旧结果。未配置双模型时保留旧模式；mock 不允许加载真实角色 provider。
2. `yingchu-chat.mjs` 实现 GLM 请求构建和内存传输注入的 SSE/用量解析，保留完整工具续接消息。严格限制模型、租户、选项、工具和文本输入；不自动注入契约未确认的 stream_options，不把 dry-run 或错误模型结果当成学习证据，401/403/429 不自动重试。真实 HTTP transport **尚未实现且未接通**：运行时不传测试 transport，任何环境变量或密钥都不能激活真实请求。14 项 Node 协议子测试只用内存响应。
3. learning_only 要求 image_calls=0；custom 模式 image_adapter=disabled。图片后端不构造，Python 工具执行边界拒绝生图，Node 再拒绝学习请求进入 generate；包编译和独立重载后停在 learning_review，重复执行/任意输入也不会进入制作。API 待办展示 inspect_learning_package/cancel；独立学习包接受/返修动作仍待后续实现，不混用图片审核。
4. FrozenPlatform 读取原六商品 reference-set.json 与已验主图，复核路径/哈希及集合变更，不打开天猫或浏览器。学习待审核会释放队列资源，其他品牌仍可继续。

本轮没有完成多图证据和 token/金额预留：observe 仍只发送主图，不能宣称全量商品图已经进入学习。六商品真实学习尚未运行。相关未完成项保留在 [V4 清单](implementation-v4.md)，完整设计见 [学习方案](model-learning-v4.md)。

## 配置与密钥准备

[离线配置草稿](../config/glm-learning-offline.example.json) 可按 AgentConfig 解析，包含 GLM 文本/Qwen 视觉、`learning_only=true`、`image_calls=0`、`allow_remote_assets=false`。使用前将示例复制到本机私有配置，并设置 `platform_options.reference_manifest` 指向自己的本机清单。此文件不授权外发，也不会自动加载 `.env`。

后续请准备：

| 材料 | 用途/存放方式 |
| --- | --- |
| 当前 Client 的业务 SK | 只存本机，建议未来凭据变量 VSA_YINGCHU_TEXT_SK；现阶段适配器不读取任何真实 Key。不要贴到聊天或 JSON |
| 正整数 tenantId | 必需；projectId/userId 仅在业务需要时提供，不能照抄文档的 42/7 等示例 |
| 已发布 GLM contract/pricing-contract | 核对 revision、stream 能力、工具 Schema、消息及思考字段，确认可完整续接；参数画布可能与发布版本不同 |
| 上游结算口径/限额 | 输入、输出、缓存、思考 token 口径、币种与可用硬额度。没有可靠信息不能承诺金额硬封顶 |
| 视觉服务 | 暂保留旧 Relay Station 的 qwen3.5-omni-plus；本轮没有擅自迁移到新网关。若要迁移，需另验图片协议/权限 |

建议变量名是未来生产凭据接口，不代表已经实现真实鉴权。提供密钥也不会自动授权付费测试；只有完成剩余改造并另行确认预算、素材外发与真实测试范围后才可启用。此前不需要图片生成 Key。

下一步依序补齐：已发布契约核对与真实 transport/请求对账 → 多图选样、图片证据及包内归档 → token/金额预算与独立授权 → 分关真实验收。没有工具续接契约时不将 GLM Agent 标为可用；没有批准时始终只运行离线 fixture。


## 本轮恢复与新目标接入补齐（2026-11-14）

- 新 operation 在 POST 前保存 request_sha256、原 Idempotency-Key 与域隔离的凭据指纹。不能记录 SHA256(raw SK) 当普通指纹，因为该值本身是网关的回调签名密钥。已知 Job 只查原任务；无 Job 可通过明确恢复入口重放同一 body/key，保留同一费用/次数预留，换凭据/租户/模型或 body 校验失败禁止重放。取消后不恢复未知提交。
- `allow_uploads=true` 时，V3 缺少 asset_urls 的新目标/参考素材可借用既有 Relay Station `/v1/media/uploads` 托管，再将 URL 传给 V3。需要原素材外发授权及 VSA_RELAY_API_KEY；V3 业务调用仍用 VSA_YINGCHU_IMAGE_SK，不混用鉴权。它不是 V3 原生上传接口。默认 allow_uploads=false 保留旧行为；上传之前持久账本已预留图片操作，上传中断且尚无请求材料时可明确恢复原操作，不另开生图额度。
- 回执、PNG/规格/哈希与原生费用照旧验证，模型身份和别名 URL 不一致会暂停。真实回归已取回一张真实 1024×1024 PNG，制作/质检 87601 Token；模型将遮挡纽扣和不可读小标识列为 uncertainty，停在图片人工审核，无自动接受或自动追加生图。回归状态与用量（本机验收记录）。
- 本机 V3 生产配置草稿 保持 allow_remote_assets=false、缺省模型金额/价卡/生图预留，必须先准备完整授权配置；不会因填了 Key 自动付费。当前常驻本机工作台仅展示已有记录，没有启动真实执行器。
