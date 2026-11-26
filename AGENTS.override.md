# Visual Style Agent 本地编码入口

本项目处于 POC/MVP 阶段。先读 [开发流程](.codex-local/AGENTS.md) 和 [编码规范](.codex-local/AI编码规范.md)，同一会话中已读且未变的内容不重复全文读取；[代码索引](.codex-local/代码索引.md)、[验证指南](.codex-local/验证指南.md) 按任务需要查阅。

本地入口同时遵守用户要求及适用的共享、上层和目录规则；未来存在共享 AGENTS.md 时也要读取。

项目内浏览器验收使用原有的 Playwright 和 Google Chrome（`channel="chrome"`），采集沿用现有的 Chrome/CDP 入口。
