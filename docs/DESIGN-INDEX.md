# 设计索引

`docs/designs/` 与 `docs/superpowers/` 中设计稿、规格与实施计划的状态汇总。历史文档只保留决策追溯，**不代表当前行为**；当前行为以目标分支代码、配置模板与测试为准。

> 核对基点：2026-12-05（Asia/Shanghai），`dev` = `dbecd02ef8891f48284844199ca10549b8704154`，`main` = `47a42bc4f32d4c9822a75c35d23fb69809aa6047`，内容树一致。状态来源：文档状态行、Git 远端与合并历史、GitHub issue/PR；新增文档的提交不代表功能实施获批。

> 本次增量登记：2026-12-07，增加 #210 关键词编辑单元；基线为 `dev@1bd570316d7d8d7aead84dc0e08359967b71f283`。已提交 [PR #215](https://github.com/CarefreeSongs712/mohobot/pull/215) 至 `dev`，尚未合入，验收见[本地记录](validation/2026-12-07-issue210-keyword-editor.md)；后续重绘键盘焦点修复及验收见[本地记录](validation/2026-12-09-pr215-focus.md)。2026-12-09 增加 #210 K1 关键词运行时规格，实现已提交 [PR #217](https://github.com/CarefreeSongs712/mohobot/pull/217)（分支 `feat/issue210-keyword-runtime`，base 为 PR215 分支，尚未合入），初次验收见[本地记录](validation/2026-12-09-issue210-keyword-runtime.md)；2026-12-12 补充[两项 P2 修复验收](validation/2026-12-12-pr217-review-fixes.md)。不据此重定其他历史条目或其他分支的远端状态。

## 状态口径

| 状态 | 含义 |
|---|---|
| `提案（未实施）` | 仅有方案，未获批准或没有实现 |
| `已批准·实施中` | 方案已确认，实现或验收未完成 |
| `已实现·待评审（本地）` | 实现及本地验收完成，尚未提交或创建 PR |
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
| [designs/llm-fallback-per-use-mockup.svg](designs/llm-fallback-per-use-mockup.svg) | 面板草图 | 已实现·待评审（本地） | 2026-12-24 | feat/llm-fallback-per-use | Chat/Vision/Emotion 按用途配置自定义备用模型 |
| [superpowers/specs/2026-12-24-llm-fallback-per-use-design.md](superpowers/specs/2026-12-24-llm-fallback-per-use-design.md) | 设计规格 | 已实现·待评审（本地） | 2026-12-24 | feat/llm-fallback-per-use | 按用途继承、自定义或限制首选目标的策略边界 |
| [designs/song_index_cache_async_build_design.md](designs/song_index_cache_async_build_design.md) | 设计 | 历史记录（已交付） | 2026-10-30 | PR #98 | 歌曲索引持久化缓存 |
| [designs/specs/2026-11-29-pre-main-issues-design.md](designs/specs/2026-11-29-pre-main-issues-design.md) | 设计 | 已实现·已合入 | 2026-11-29 | #193、#194 | 合 main 前 #135/#176 收尾 |
| [superpowers/specs/2026-11-23-plugin-entry-root-design.md](superpowers/specs/2026-11-23-plugin-entry-root-design.md) | 设计 | 已实现·已合入 | 2026-11-23 | #171 | 嵌套入口按包根解析 |
| [superpowers/specs/2026-11-23-plugin-market-transaction-design.md](superpowers/specs/2026-11-23-plugin-market-transaction-design.md) | 设计 | 已实现·已合入 | 2026-11-23 | #172 | 市场安装/更新/卸载事务 |
| [superpowers/specs/2026-11-24-market-runtime-recovery-design.md](superpowers/specs/2026-11-24-market-runtime-recovery-design.md) | 设计 | 已实现·已合入 | 2026-11-24 | #172 批次（dev 历史） | 卸载/退役恢复所有权与清理 |
| [superpowers/specs/2026-12-01-docs-todo-plugin-authoring-design.md](superpowers/specs/2026-12-01-docs-todo-plugin-authoring-design.md) | 设计 | 已实现·已合入 | 2026-12-01 | [#204](https://github.com/CarefreeSongs712/mohobot/pull/204)、[#205](https://github.com/CarefreeSongs712/mohobot/pull/205) | 2026-12-03 合入 dev：市场指南/作者要求/包校验与文档治理；本次只校准状态行，保留历史正文 |
| [superpowers/specs/2026-12-04-status-card-browser-design.md](superpowers/specs/2026-12-04-status-card-browser-design.md) | 设计提案 | 提案（未实施） | 2026-12-04（12-05 更新） | main `47a42bc` / dev `dbecd02` | P2 后续功能；当前故障、资源增长、新闻与数据护栏、持久化优先。归属结合 #207 确认，具体浏览器设计尚未批准 |
| [superpowers/specs/2026-12-06-issue137-runtime-bounds-design.md](superpowers/specs/2026-12-06-issue137-runtime-bounds-design.md) | 修复设计 | 已实现·已合入（dev） | 2026-12-06（12-07 复验） | `bugfix/issue137-runtime-bounds`；基线 `555db55`；[PR #214](https://github.com/CarefreeSongs712/mohobot/pull/214) | #137 剩余三项已实现并已于 2026-12-20 合入 dev（merge `749469f`）；初轮 R1–R4 与[验收记录](ISSUE-137-VALIDATION-2026-12-06.md)保留，PR 自审 N1–N3 已修复并完成[最终源码复验](PR-214-RECHECK-2026-12-07.md) |
| [superpowers/specs/2026-12-07-issue210-keyword-editor-design.md](superpowers/specs/2026-12-07-issue210-keyword-editor-design.md) | 设计规格 | 已实现·已合入（dev） | 2026-12-07 | #210 · [PR #215](https://github.com/CarefreeSongs712/mohobot/pull/215) → `dev` | S1 关键词有序编辑、同字段冲突保护与 Bot 草稿隔离；[验收记录](validation/2026-12-07-issue210-keyword-editor.md)。2026-12-09 增补重绘键盘焦点（规格 §8），[验收记录](validation/2026-12-09-pr215-focus.md)。K1、插件通用 schema 和敏感字段协议留后续 |
| [superpowers/specs/2026-12-09-issue210-keyword-runtime-design.md](superpowers/specs/2026-12-09-issue210-keyword-runtime-design.md) | 设计规格 | 已实现·待合入（PR 评审中） | 2026-12-09（12-12 更新） | #210 · [PR #217](https://github.com/CarefreeSongs712/mohobot/pull/217) → `dev` | K1 每 Bot 关键词运行时：默认关闭、显式启用、运行时基线与 service→file 锁内联合事务；旧字典协议保留磁盘开关；[初次验收](validation/2026-12-09-issue210-keyword-runtime.md)、[保存期间草稿和事务快照修复验收](validation/2026-12-12-pr217-review-fixes.md)。尚未合入 |
| [superpowers/specs/2026-12-27-broadcast-confirmation-design.md](superpowers/specs/2026-12-27-broadcast-confirmation-design.md) | 修复规格 | 已实现·待合入 | 2026-12-27 | #224 → `dev` | 严格校验广播确认参数与已配置 Bot；拒绝时保留待确认内容 |
| [superpowers/specs/2026-12-29-issue228-ban-transaction-recovery-design.md](superpowers/specs/2026-12-29-issue228-ban-transaction-recovery-design.md) | 设计规格 | 已实现·待合入（PR 评审中） | 2026-12-29 | #228 · [PR #246](https://github.com/CarefreeSongs712/mohobot/pull/246) → `dev` | 封禁事务补偿、取消安全与恢复树持久化 |

说明：`2026-11-30-n1-n2-maintenance-barriers-design.md` 目前只存在于本地候选分支 `bugfix/release201-n1-n2-maintenance`（`4dc1dd1`），未推送、无 PR、未进入 `dev`；该分支推送并开 PR 后再按「已实现·待合入」登记，合入后转为「已实现·已合入」。


## 实施计划

| 文档 | 状态 | 日期 | 基线/交付 | 说明 |
|---|---|---|---|---|
| [superpowers/plans/2026-11-23-plugin-config-save-implementation.md](superpowers/plans/2026-11-23-plugin-config-save-implementation.md) | 已实现·已合入 | 2026-11-23 | #170 | 插件配置保存事务；计划引用的规格文件未进入 `dev`（存在于隔离分支 `bae3c02`），实施记录见 #170 |
| [superpowers/plans/2026-11-23-plugin-entry-root-implementation.md](superpowers/plans/2026-11-23-plugin-entry-root-implementation.md) | 已实现·已合入 | 2026-11-23 | #171 | 包根入口实施 |
| [superpowers/plans/2026-11-23-plugin-market-transaction-implementation.md](superpowers/plans/2026-11-23-plugin-market-transaction-implementation.md) | 已实现·已合入 | 2026-11-23 | #172 | 市场事务实施 |
| [superpowers/plans/2026-12-04-next-stage-roadmap.md](superpowers/plans/2026-12-04-next-stage-roadmap.md) | 提案（未实施） | 2026-12-04（12-05 更新） | main `47a42bc` / dev `dbecd02` | T00–T15 的顺序、估算、依赖、验收与决策；已整合 [TODO](../TODO.md)，/status 后移，#207 设计/盘点先行。文档交付不代表功能实施 |

## 维护

- 新增设计或计划：在对应目录建文件，补状态行，并在本表登记。
- 交付状态变化：更新本表与文件状态行；不要改写历史正文。
- 核对周期：与 [TODO](../TODO.md) §0.3 的 release PR 前刷新同步；过期条目以 GitHub 与 `dev` 为准重新核对。
