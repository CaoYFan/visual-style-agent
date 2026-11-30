# Visual Style Agent 本地编码入口

本项目处于 POC/MVP 阶段。先读 [开发流程](.codex-local/AGENTS.md) 和 [编码规范](.codex-local/AI编码规范.md)，同一会话中已读且未变的内容不重复全文读取；[代码索引](.codex-local/代码索引.md)、[验证指南](.codex-local/验证指南.md) 按任务需要查阅。

本地入口同时遵守用户要求及适用的共享、上层和目录规则；未来存在共享 AGENTS.md 时也要读取。

项目内浏览器验收使用原有的 Playwright 和 Google Chrome（`channel="chrome"`），采集沿用现有的 Chrome/CDP 入口。

蒸馏规则、条件分支、案例卡和品类推断必须由蒸馏流程生成。自动修正耗尽时报告失败，交由用户决定；禁止 Agent 手写、修改这些产物或补造生成回执。
汇报或验收报告的执行依据使用“用户已确认”时，必须同时引用本人消息的原文和时间。缺少任一项时，仅报告可核验的执行事实。
