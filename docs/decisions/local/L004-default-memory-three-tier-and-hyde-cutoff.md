# L004（原 0171）· Default Memory 默认关闭 HyDE 并确立三层正交记忆检索架构

- 状态：accepted
- 日期：2026-12-04
- 关联：[0052](../0052-compaction-and-markdown-memory-are-ordinary-plugins.md)、[0102](../0102-plugin-owned-services-and-public-contracts.md)、[0116](../0116-markdown-budget-pruning.md)、MEM-001～MEM-014、PLG-001

## 背景

Default Memory 在 `classic` 检索策略的 `intent="answer"` 路径上默认开启 HyDE（`hyde_enabled=True`），每次回答类回忆先并发调用一次聊天模型生成假设答案，再把假设文本嵌入并入向量检索。实际使用与 200 题 `LongMemEval-S` 分层抽样消融暴露出两件事：

1. HyDE 显著拉高检索尾延迟，却没有提升召回或最终答题准确率。
2. `markdown_memory`（L1 常驻档案）与 `default_memory`（L2 长期事实与偏好）对用户侧事实已有很高召回，但在回查助手历史上说过的具体内容（如 `single-session-assistant`）上存在结构性盲区，必须与只读原始历史检索工具（L3 `history_lookup`）正交组合。

## 决定

1. 将 `plugins/default_memory` 中 `Config.hyde_enabled` 与 `Runtime(..., hyde_enabled=...)` 的默认值由 `True` 改为 `False`；保留 `hyde_enabled` 与 `hyde_timeout` 配置开关，允许按需显式开启。
2. 保留 `classic` 检索中的时间衰减热度加权（默认 `hotness_alpha = 0.2`，`hotness_half_life_days = 14.0`），不移除也不上调默认权重。
3. 确立三层正交记忆分工：
   - **L1（`markdown_memory`）**：高频常驻档案与全局偏好；
   - **L2（`default_memory`）**：结构化长期事实、经历与程序性规则（RRF 混合检索 + 时间衰减）；
   - **L3（`history_lookup`）**：原始对话历史与助手历史回复的只读按需回查，通过现有 `ALL_TOOLS` 检测 `search_messages` / `fetch_messages` 松耦合联动，不将 L3 硬耦合进 L2。

## 理由

基于 `LongMemEval-S` 200 题全类别精确分层抽样（`40%` 数据集，`gemini-4-neon-low/medium` + `text-embedding-v4`，`0` 异常）及 168 题用户记忆子集离线检索对照：

- **默认关闭 HyDE**：
  - 168 题离线检索（`limit=8, semantic_threshold=0.35`）：关闭 HyDE 的 `Recall@8 = 88.71%`、`Hit@8 = 95.83%`、`P50 ≈ 90ms`；开启 HyDE 的 `Recall@8 = 87.99%`（`-0.72 pct`）、`Hit@8 = 94.64%`（`-1.19 pct`），`P50 = 12,034ms`、`P95 = 19,497ms`，配对 3 胜 4 负。
  - 200 题端到端全栈对照（L1+L2+L3）：关闭 HyDE 准确率为 `92.00%`（`184/200`，95% CI `[87.40%, 95.02%]`，vs 纯 L3 基线 `69.00%` 为 `+23.00 pct`，47 胜 1 负，McNemar `p = 3.48e-13`），优于开启 HyDE 的 `91.50%`（`183/200`）；同时端到端回答延迟 `P50/P95` 从 `39.91s / 101.38s` 降至 `35.02s / 80.80s`（`-12.3% / -20.3%`），工具调用次数降至 `5.21` 次/题，QA 输入 token 减少 `3.2%`。
- **保留时间衰减 `hotness_alpha = 0.2`**：
  - 168 题离线参数扫描（`alpha ∈ {0.0, 0.2, 0.4}`）呈清晰倒 U 形曲线，`alpha = 0.2` 全指标最优：`Recall@8` `87.25% → 88.71% → 86.86%`，`Hit@8` `94.64% → 95.83% → 94.05%`，`MRR` `0.7482 → 0.7553 → 0.7467`，`NDCG@8` `0.7441 → 0.7515 → 0.7444`；`knowledge-update` 最新事实 Top-1 命中率由 `41.4%` 提升至 `48.3%`（`Recall@8 +3.45 pct`），`temporal-reasoning` `Recall@8 +2.35 pct`，配对 5 胜 1 负。
- **三层正交组合**：
  - 200 题端到端消融：纯 L3（`69.00%`）→ 纯 L2（`81.00%`）→ L1+L2（`83.50%`）→ L1+L2+L3 无 HyDE（`92.00%`）。L1+L2 在 177 题用户记忆题上已达 `91.53%`，但在 23 题 `single-session-assistant` 上仅 `21.74%`，补齐正交 L3 后该类跃升至 `95.65%`（`22/23`）。

## 被否决的备选方案

- **彻底删除 HyDE 代码与配置项**：删除虽更激进，但 `hyde_enabled` / `hyde_timeout` 已进入插件配置合同与现网实例配置；保留显式开关并以 `False` 为默认值可零破坏迁移，也便于未来切换极低延迟专用模型时再评估。
- **把助手完整输出批量写入 L2 长期记忆**：会大幅膨胀结构化记忆库、稀释用户事实召回并放大后台提炼成本；助手原话属于只读历史检索（L3）职责。

## 代价与复审条件

- 极少数高度抽象、字面与历史事实几乎无词面或语义重叠的问法在关闭 HyDE 后不再触发假设改写；调用方仍可通过工作区配置显式设置 `hyde_enabled: true`。
- 若未来出现延迟稳定低于 300ms 且在同规模评测中对 `Recall@8` 与端到端准确率均有显著正收益的轻量查询改写模型，可复审本决定。

## 影响与验收

- 影响文件：`plugins/default_memory/plugin.py`、`plugins/default_memory/runtime.py`。
- 兼容与回退：已显式配置 `hyde_enabled: true` 的工作区不受影响；未显式配置的工作区默认关闭 HyDE，无需数据库迁移。
- 验收：`pyright --level error`、`scripts/plugin_boundary.py check`、`git diff --check` 通过，并在隔离工作区确认默认 `Config().hyde_enabled is False` 且默认 `recall(intent="answer")` 不产生聊天模型调用。
