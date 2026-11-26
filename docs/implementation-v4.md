# V4 实施清单

本页记录可分发的实施状态。历史实跑、账号、素材、用量及授权回执保存在本机，不纳入 Git。能力与未验收范围见 [当前实现范围](implementation-status.md)。

- 已实现工作流闭环、批量归组、持久队列、独立链接校验 worker 和 [HTTP/SSE](api-v1.md)。
- 已实现天猫同店发现和断点续采、参考图审核、视觉与文本模型分工、学习包独立审核及导出。接入真实服务仍需要本机配置和独立授权，见 [真实接入方案](integration-v4.md)。
- 已实现规则包复用、目标商品输入、图片生成与独立图像审核。人工效果验收、更多平台和长期运行仍待验证。

## 第四轮三 Worker 与标准 Skill

新流水线通过 `collection-handoff.json`、`distill-handoff.json` 和 `acceptance-report.json` 衔接三个独立运行。验收通过后按版本发布 Skill。用户出图、分批继续和补做的入口见 [工作台接口](api-v1.md)。功能回归使用模拟模型和图片供应商，第三方服务和异机加载单独验收。

## 技术方案 v2 增量实施

新任务可显式启用 `production_workflow_version: 2`。该入口覆盖预检、确认启动、学习包或套图交付、人工选图位返修；既有任务保留其冻结配置。详见 [工作流程](workflow-product-image-set.md) 和 [技术方案](design-product-image-set.md)。

## M2 M10 M12 三项整改

工作台支持查看链接校验和阶段状态；运行后的制作质检结果需要操作者审核。`scripts/verify_e2e.py --help` 列出隔离试跑参数；默认离线，真实试跑需要显式 `--live` 及已授权的本机配置。

M2 独立检查共享会话、换页间隔、点击和限流证据；六款采集目标与既有验收门槛见[生产学习](production-learning.md)。
