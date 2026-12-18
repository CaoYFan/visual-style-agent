# 验收 Worker：出图效果验收（2026-12-18）

Skill 通过文本验收（格式、完整度、加载测试、双臂盲评、边界题）之后，验收 Worker 继续做「出图效果验收」：
真实出图 → 自动检查 → 人工打分 → 写入结论。出图归验收 Worker 所有，不再单独算一个 Worker。

## 开启方式

在 `auto-distill.json`（或 `VSA_AUTO_DISTILL_CONFIG` 指向的配置）里设置：

```json
{"acceptance_render": 3}
```

- 数值是本次效果验收要出的主图张数，范围 0～12；不写时默认 3 张（主图位不足 3 个时按实际数量）。
- 写 0 表示不出图、不产生任何图片费用。
- 配置的出图模型为 `disabled` 时跳过效果验收出图，并在运行记录里写明原因。
- 出图走现有 `render_batch`，预算授权的归属是 `acceptance` 阶段（`ALLOWED['acceptance']` 已包含 `render`），图片额度仍受 `limits.image_calls` 与预算台账约束。

## 流程

1. 验收运行得出 `skill_accepted` 后，`finish()` 调用 `queue_effect()` 排一个新的验收运行（`snapshot.phase = "effect"`）。
2. 目标商品取自采集结果：优先非种子、且与种子不同品类的商品，用它的第一张主图（`effect_target()`）。
   这件商品属于参考集，所以这一步验证的是「规则能否稳定复现」，换全新商品的泛化验证仍需在工作台用「生成主图」手动做。
3. 出图完成后 `build_report()` 冻结 `effect-report.json`（带 sha256），状态 `awaiting_scores`，运行状态 `effect_review`。
4. 自动检查（逐张）：
   - `generated`：该图位是否出图（缺规则的图位会记录原因）；
   - `file`：文件存在且 sha256 与回执一致；
   - `size`：尺寸与配置一致；
   - `not_blank`：不是纯色空白图（灰度标准差 > 3）；
   - `product_color`：目标商品主色与生成图调色板的最小色差 ΔE（CIE76）≤ 20。
5. 人工打分（工作台「效果验收」卡片，或 `POST /v1/workbench/pipeline/{运行 id}/effect-score`）：

   ```json
   {"hash": "<effect-report 的 sha256>", "scorer": "打分人",
    "scores": [{"position": 1, "颜色": 4, "结构": 4, "纹理": 4, "标识": 4,
                "构图": 4, "光影": 4, "人物": 4, "版式": 4, "note": "可选"}]}
   ```

   - 每张已出图的图位必须各打一次分，每个维度 1～5 的整数；
   - 保真维度：颜色、结构、纹理、标识；风格维度：构图、光影、人物、版式。
6. 结论（`effect-verdict.json`，写入后不可改）：自动检查全部通过，且 8 个维度平均分 ≥ 3.5，且每张图的每个保真维度 ≥ 3，才算通过。
   运行状态变为 `effect_passed` 或 `effect_failed`。

## 边界

- 效果验收不触发自动重蒸馏，Skill 发布规则保持不变（文本验收通过即发布，失败最多自动重蒸 2 次）。效果不通过时由人决定是否下线版本或重新蒸馏。
- 打分只能针对当前报告的 sha256；报告变化后旧页面提交会被拒绝（409/400）。
