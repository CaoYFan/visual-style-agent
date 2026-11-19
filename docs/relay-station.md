# Relay Station 模型协议接入

2026-11-12。用户提供 Base URL `https://relay-station.czyfwpla.cn/v1` 和 [创建对话补全文档](https://www.yuque.com/moxinqian/relay-station/fbeb25e6177c3ec4d68e19f982de5f97)。现已实现模型协议和 Seedream 异步图片后端，使用离线 transport fixture 验证；初版仅完成离线验证；2026-11-13 已执行真实模型学习、素材上传与两次生图创建请求，目前未取得有效图片任务 ID 或输出，真实进度见 [V4 清单](implementation-v4.md)。

## 已实现的模型适配

入口：[relay-chat.mjs](../services/pi-runner/providers/relay-chat.mjs)。通过现有 Node pi 的 createStream 接口加载；网络请求只发生在获准的 StreamFn 中，每次调用最多发送一个 POST，不在模块加载、工具或错误恢复中隐藏模型重试。

- `POST /v1/chat/completions`，JSON 请求，Bearer token 仅从 `VSA_RELAY_API_KEY` 读取。
- 转换文本、实际 Base64 图片、工具定义、assistant/tool 消息；工具参数 JSON 解析后交给 pi 现有允许列表、工具预算与执行链路。
- 保留服务返回的完整 assistant 续接消息，包括 reasoning/signature 等字段及 tool_call_id；没有丢掉工具轮次的上下文。
- 支持普通 JSON 和 SSE。SSE 拼接分块 UTF-8、文本/工具参数及尾部 usage，必须收到 DONE 和正常结束原因；流中错误、截断、拒绝、缺终态、非法参数或超大响应不会视为成功。
- GLM 5.3 可显式配置 reasoning_effort=low/high/max、thinking={type:enabled} 和 response_format={type:json_object}；对其他型号拒绝这些 GLM 专属参数，不附加通用 temperature。依据 [GLM 官方参数](https://docs.bigmodel.cn/cn/guide/models/text/glm-5.3) 做离线契约适配，中转是否透传仍待真实核验。最终 JSON 由 Python Schema 和业务证据校验，JSON 模式不保证事实正确；生成结果仍要求工具回执。
- 传播取消和超时；不跟随 HTTP 重定向，不向其他未验证域名发送 token；HTTP/网络错误返回稳定代码，不回显凭据或服务原始错误体。

provider_options 支持 base_url、max_tokens、stream、timeout_ms；GLM 5.3 另支持上述三个专属参数。当前 endpoint 固定为用户确认的 Relay Station 地址；不是可向任意服务转发密钥的通用代理。默认 max_tokens=4096、stream=false、timeout_ms=30000；所选 qwen3.5-omni-plus 按文档限制 max_tokens≤65536，超限在发送前拒绝。stage 自身的时限/请求与工具授权继续生效。SSE 传输会在消息完整后交付 pi 终态；当前未把每个 token 的增量接入前端。

配置片段如下（不是完整 AgentConfig；完整运行还需平台/图片适配配置、素材及预算授权）：

```json
{
  "model_id": "qwen3.5-omni-plus",
  "provider_module": "/absolute/path/to/visual-style-agent/services/pi-runner/providers/relay-chat.mjs",
  "provider_options": {
    "base_url": "https://relay-station.czyfwpla.cn/v1",
    "max_tokens": 4096,
    "stream": false,
    "timeout_ms": 30000
  }
}
```

provider_options 参与阶段输入哈希；配置改变不能命中旧阶段结果。空 options 保留旧输入哈希行为，既有 provider 模块不需要接受额外参数即可继续运行。

## 真实调用保持关闭

内置适配器默认拒绝联网。未来真实联调需要同时具备：明确的 model_budget（两模型价卡、币种、单请求输入预留、Run/Task/Batch token/金额上限）、本机 `VSA_RELAY_API_KEY`、显式环境开关 `VSA_RELAY_LIVE_ENABLED=1`、已确认的预算及模型、相应素材外发授权。环境开关是额外执行门槛，不替代用户对费用/素材的确认。

发送图片还必须由运行配置显式允许远端素材；即使有人把远端 provider 标成本地模式，适配器也会检查实际消息中的图片并要求 allow_remote_assets=true。当前未配置/开启这些真实调用条件。新 token 不写入 provider_options、数据库、skill 或审核快照；配置只保存公开地址和环境变量引用。

## 模型与能力核对

用户要求更换视觉理解模型后，继续通过 OpenCLI 在 Chrome 打开 [模型目录](https://www.yuque.com/moxinqian/relay-station/models-overview-0d4bcbafb29e)，实际读取 [Qwen 3.5 Omni Plus 文档](https://www.yuque.com/moxinqian/relay-station/44de43beb1bcdc92d1de8b85c8303c8e)。现将先前 Claude 配置替换为网关 ID `qwen3.5-omni-plus`：该页明确列出 image_url 公网 URL/Base64 图片、tools/tool_choice、JSON/SSE 及 max_tokens 上限。准备草稿与真实 pi 子进程的离线 fixture 已使用此 ID；model_id 仍可配置。Chrome 会话已释放。

[豆包页面](https://www.yuque.com/moxinqian/relay-station/doubao-seed-2-1-pro-chat-completions) 给出的 ID 是 `doubao-seed-2-1-pro`，该页只说明文本请求。这里只将其网关图片/工具能力记为未确认，不推断模型本身不支持视觉。Seedream 是图片生成模型，不能替代观察/比较/评估所需的理解与结构化文本输出。当前理解用 Qwen，出图按用户要求用 `doubao-seedream-5-0-pro`；沿用既有 OpenAI 兼容 Chat Completions 调用链路，没有实测质量或价格排名。

实际 API Key 能用哪些模型，后续以经过授权的只读 [GET /v1/models 文档](https://www.yuque.com/moxinqian/relay-station/gc02znggm4p7gngy) 和实际响应为准；模型列表本身也不能证明余额、视觉/工具能力或效果。本轮未调用该接口。

## 用量与展示

每个收到的 assistant 终态可附带脱敏用量回执，Python 再校验字段与范围后持久保存到 provider_usage，并发布持久事件。CLI snapshot、独立任务 status、Run API 和旧独立任务快照均可读取回执。记录实际返回的请求 ID、模型、prompt/completion/total/cached/reasoning tokens、原样十进制 cost 与 billing_unit；缺字段保留未知，不填造账单。

usage 仍表示现有请求/工具/图片的累计授权计数；provider_usage 是供应商用量回执，两者不能相加。pi 兼容 usage.cost 的零值是未定价占位，展示费用必须读取 provider_usage 的 cost 与单位，不能把占位值当免费。未知费用、断线/取消导致未收到的账单需后续通过服务方查询；没有实现跨供应商金额精确封顶。

## Seedream 异步图片后端

同知识库确认的调用方式与官方直连不同：

| 能力 | 网关约定 |
| --- | --- |
| 上传原图/参考图 | POST /v1/media/uploads，multipart files，返回 URL；外发前须核对授权 |
| 提交任务 | POST /v1/images/generations，image_urls，不是官方 image 字段；受理返回 202 和任务 ID |
| 查询结果 | GET /v1/images/generations/{task_id}；queued/in_progress/storing/completed/failed |
| Seedream 首选（已实现） | doubao-seedream-5-0-pro；参考输入上限 10，n=1 |
| Qwen 候选 | qwen-image-3.0-pro；参考输入上限 3，size 为比例，resolution 为档位；不能假定返回任意指定像素尺寸 |

依据：[Seedream 提交](https://www.yuque.com/moxinqian/relay-station/384e3768e9ff3db7feeb666305097ce7)、[任务查询](https://www.yuque.com/moxinqian/relay-station/1de850617e06f862c9dd090ecce83c4a)、[参考图上传](https://www.yuque.com/moxinqian/relay-station/033c37be48f94e795b6e9dab27683d2e)、[Qwen 提交](https://www.yuque.com/moxinqian/relay-station/a92599f9d254a0b318b6d045f99dbad3)。

入口为 [RelayImages](../src/visual_style_agent/relay_images.py)。已实现上传映射、任务 ID 和状态持久化；提交只发生一次，受理即返回 image_pending。Scheduler 释放执行租约，持久保存下次 poll_image 命令，其他品牌可以继续；每次领取只查询一次同一任务。查询不增加模型/图片提交计数；成功恢复后的模型阶段仍正常计数。Run API 暴露脱敏进度与图片 usage 回执，上传 URL 映射仅留在私有操作账本。

已知 ID 的异常退出可恢复只读查询；无 ID 的丢响应停在 uncertain_external，公开文档未证明服务级幂等，不盲重提。429/5xx 有界退避；超时、认证、错误结果及格式/尺寸不符停止自动查询，允许人工对账。明确失败且显式 retry_failed 才建立新尝试。取消仅停止本地调度，未实现供应商撤销；取消后可取回结果对账但不继续制作。下载不携带 API token，不缩放伪造符合尺寸的输出；还需实际平台/服务/品牌效果验收。Qwen-Image 仍为备选，没有实现该图片后端。

2026-11-13 真实创建测试：首次连接中断；经用户确认，只追加一次同计划重试，第二次返回未通过任务 ID 校验。旧适配器未在校验前保存原始响应，故不能本地判断是字段/格式差异或服务错误；现已修复为先持久保存完整 JSON 回执再解析，回执仅留操作账本，API/SSE 脱敏视图不暴露。创建请求超时调整为 180 秒，1024×1024 请求显式带 1K、1:1、watermark=false。

无 ID 额外重试必须显式绑定当前 operation_id，并保留原未知费用与预留、记录原操作历史；陈旧授权不能作用于新尝试，已知 ID 只能查询。媒体 CDN `static.yingchukeji.com` 已由实际上传返回确认，使用固定来源、正常证书校验、无 API Key/Cookie 的 TLS 下载；其他 URL 仍执行公共 IP 与逐次重定向校验。真实已上传目标素材回读哈希匹配；这不是生成输出验证。两次创建目前均无可恢复 ID/输出，等待中转提供任务 ID、结果 URL 或原始响应，不自动提交第三次。

## 离线验证

`tests/test_relay.py` 驱动 17 项 Node 协议测试，并通过真实 pi 子进程＋fixture transport 验证预算握手、实际图片字节、工具续接、回执落库与 CLI/API 展示、缓存不重复计数、参数变化拒绝旧缓存、默认禁止联网。协议测试还覆盖认证/限流/服务端错误、取消、错误脱敏、SSE 分块及尾部用量、缺终态、非法参数及 Qwen token 边界。`tests/test_async_images.py` 验证真正队列/worker 的等待让出、另品牌执行、重启查询、ID 保存后异常、取消、丢响应、失败、限流及精确 PNG 输出；天猫与 HTTP 素材传输另有离线测试。本轮没有使用真实 API Key。


## GLM 5.3 地址切换与只读鉴权（2026-11-13）

用户要求把地址由映初 V3 改为本页 Relay Station。使用已保存的 SK 只读请求 GET https://relay-station.czyfwpla.cn/v1/models，返回 HTTP 200；目录包含 57 个模型，包括 glm-5.3 与 qwen3.5-omni-plus。此前原 V3 入口的 401 不代表该 SK 在此服务失效。

安全配置已切换 text_model 的模块/地址为现有 Relay Chat Completions 适配器及本页 Base URL，GLM 型号不变；删除该请求配置中的 V3 tenant_id 和当前适配器不支持的 reasoning_effort，未假称 high 档已生效。原 tenantId=1 约定仅保留供旧 V3 使用，不套用到此 OpenAI 兼容请求。密钥在私有 .env 中改由 VSA_RELAY_API_KEY 保存，VSA_RELAY_LIVE_ENABLED=0，权限 0600，不自动读取 .env；learning_only、零图片预算及禁止素材外发保持不变。

本次仅验证模型目录鉴权，未提交 chat/completions、视觉或生成请求。GLM 实际推理、思考参数、工具完整续接、费用与素材授权仍待验证；真实调用不因地址或密钥就绪自动放开。配置定向校验 1 passed，9 deselected；核心代码未变，未重复完整回归。脱敏只读回执（本机验收记录）。
