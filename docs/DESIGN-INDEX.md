# 设计索引

`docs/designs/` 与 `docs/superpowers/` 中设计稿、规格与实施计划的状态汇总。历史文档只保留决策追溯，**不代表当前行为**；当前行为以目标分支代码、配置模板与测试为准。

> 核对基点：2026-12-03（Asia/Shanghai），`dev` = `bd384aa23ea4058dc3dba9c831a6889a80024d5d`。状态来源：文档自身状态行、对应 PR/issue 记录与 `dev` 提交历史。

## 状态口径

| 状态 | 含义 |
|---|---|
| `提案（未实施）` | 仅有方案，未获批准或没有实现 |
| `已批准·实施中` | 方案已确认，实现或验收未完成 |
| `已实现·已合入（PR/批次）` | 已进入 `dev` 或 `main` |
| `已实现·待合入（PR 评审中）` | 实现存在于评审分支，尚未合入 |
| `历史记录（已修复/已交付/实施前设计）` | 只作决策历史，不描述当前状态 |
| `已取代` | 被后续设计替代，保留追溯（当前无条目，预留） |

规则：

- 每个设计与计划文件首部保留 `> 状态：… · 日期：… · 交付：…`；状态枚举之外的旧措辞在本次统一，未进入 `dev` 的设计在表外说明。本文表格与文件状态行冲突时，以本文 + GitHub/代码为准，并在同 PR 修正。
- 新增 spec/plan 时在同一个 PR 登记本表；删除或取代时更新状态，不删行。
- 交付 PR 无法确认时写 `已实现·已合入（dev）`，说明中指向代码/提交范围，不猜 PR 号。
- 历史设计正文不改写成「当前状态」；只允许补注状态行与链接（沿用 [CONTRIBUTING](../CONTRIBUTING.md) 的规格生命周期约定）。

## 设计与规格

| 文档 | 类型 | 状态 | 日期 | 基线/交付 | 说明 |
|---|---|---|---|---|---|
| [designs/logger_newline_bug.md](designs/logger_newline_bug.md) | 缺陷记录 | 历史记录（已修复） | 2026-10-30 | PR #93 | 日志记录缺少换行 |
| [designs/REQ-3_meme_stealer_refactor_design.md](designs/REQ-3_meme_stealer_refactor_design.md) | 设计 | 历史记录（实施前设计） | 未标注 | PR #61/#64 | 实施前状态，当前行为见插件代码 |
| [designs/REQ-6_news_feature_design.md](designs/REQ-6_news_feature_design.md) | 设计 | 已实现·已合入 | 未标注 | dev | 注入窗口待补，见 [TODO §1.2](../TODO.md) |
| [designs/REQ-7_OOC_mitigation_design.md](designs/REQ-7_OOC_mitigation_design.md) | 设计 | 已实现·已合入 | 未标注 | dev | 模型行为改善程度需样例评估 |
| [designs/singing_backend.md](designs/singing_backend.md) | 提案 | 提案（未实施） | 未标注 | — | 唱歌后端方案 |
| [designs/song_index_cache_async_build_design.md](designs/song_index_cache_async_build_design.md) | 设计 | 历史记录（已交付） | 2026-10-30 | PR #98 | 歌曲索引持久化缓存 |
| [designs/specs/2026-11-29-pre-main-issues-design.md](designs/specs/2026-11-29-pre-main-issues-design.md) | 设计 | 已实现·已合入 | 2026-11-29 | #193、#194 | 合 main 前 #135/#176 收尾 |
| [superpowers/specs/2026-11-23-plugin-entry-root-design.md](superpowers/specs/2026-11-23-plugin-entry-root-design.md) | 设计 | 已实现·已合入 | 2026-11-23 | #171 | 嵌套入口按包根解析 |
| [superpowers/specs/2026-11-23-plugin-market-transaction-design.md](superpowers/specs/2026-11-23-plugin-market-transaction-design.md) | 设计 | 已实现·已合入 | 2026-11-23 | #172 | 市场安装/更新/卸载事务 |
| [superpowers/specs/2026-11-24-market-runtime-recovery-design.md](superpowers/specs/2026-11-24-market-runtime-recovery-design.md) | 设计 | 已实现·已合入 | 2026-11-24 | #172 批次（dev 历史） | 卸载/退役恢复所有权与清理 |
| [superpowers/specs/2026-12-01-docs-todo-plugin-authoring-design.md](superpowers/specs/2026-12-01-docs-todo-plugin-authoring-design.md) | 设计 | 已实现·待合入（PR 评审中） | 2026-12-01 | #204、#205 | TODO 治理、市场使用指南与作者要求、包校验脚本；实现已在两个开放 PR，状态以 GitHub 为准 |

说明：`2026-11-30-n1-n2-maintenance-barriers-design.md` 目前只存在于本地候选分支 `bugfix/release201-n1-n2-maintenance`（`4dc1dd1`），未推送、无 PR、未进入 `dev`；该分支推送并开 PR 后再按「已实现·待合入」登记，合入后转为「已实现·已合入」。


## 实施计划

| 文档 | 状态 | 日期 | 基线/交付 | 说明 |
|---|---|---|---|---|
| [superpowers/plans/2026-11-23-plugin-config-save-implementation.md](superpowers/plans/2026-11-23-plugin-config-save-implementation.md) | 已实现·已合入 | 2026-11-23 | #170 | 插件配置保存事务；计划引用的规格文件未进入 `dev`（存在于隔离分支 `bae3c02`），实施记录见 #170 |
| [superpowers/plans/2026-11-23-plugin-entry-root-implementation.md](superpowers/plans/2026-11-23-plugin-entry-root-implementation.md) | 已实现·已合入 | 2026-11-23 | #171 | 包根入口实施 |
| [superpowers/plans/2026-11-23-plugin-market-transaction-implementation.md](superpowers/plans/2026-11-23-plugin-market-transaction-implementation.md) | 已实现·已合入 | 2026-11-23 | #172 | 市场事务实施 |

## 维护

- 新增设计或计划：在对应目录建文件，补状态行，并在本表登记。
- 交付状态变化：更新本表与文件状态行；不要改写历史正文。
- 核对周期：与 [TODO](../TODO.md) §0.3 的 release PR 前刷新同步；过期条目以 GitHub 与 `dev` 为准重新核对。
