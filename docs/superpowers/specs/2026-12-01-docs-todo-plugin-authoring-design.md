# 文档体系收口与插件市场作者指南设计

> 状态：已实现·已合入 · 日期：2026-12-01（Asia/Shanghai） · 交付：[#204](https://github.com/CarefreeSongs712/mohobot/pull/204)、[#205](https://github.com/CarefreeSongs712/mohobot/pull/205)，2026-12-03 合入 dev；2026-12-05 校准状态，正文保留为实施前设计。
> 基线：`origin/dev` `432d7a38c76414b3bed7ae32495db93cf85099af`
> 范围：TODO 与文档治理、插件市场使用指南、社区插件制作与提交要求、插件包校验脚本。本文不授权合并、发布、部署或修改生产；交付物为两个面向 `dev` 的 PR。

## 1. 问题与目标

以下问题按 2026-12-01 的仓库与 GitHub 记录核实，不沿用旧文档结论：

1. `TODO.md` 的核对基点停在 `dev=de8cb0e`，而 `dev` 已到 `432d7a3`（#198/#200/#202 等已合入）；`#135`、`#176` 已关闭却仍在「未完成」区并附拆分建议；`#105` 实际是已合并的 PR 而不是 issue；`#201`、`#203` 在活动项中无入口（状态一律以 GitHub 为准，文档不复制状态词）。
2. `HANDOVER.md` 与 `CONTRIBUTING.md` 的文档职责表与 TODO 有重叠，但没有「何时更新、谁负责、如何核实」的规则，导致快照过期后无人发现。
3. `docs/designs/` 与 `docs/superpowers/` 的状态行格式不统一（`已确认`、`提案（未实现）`、`已实现于本地分支` 混用），且没有统一索引；读者无法判断历史设计是否已交付。
4. 插件市场文档缺少两个视角：使用者如何安装/更新/卸载/换源/排障，以及社区作者如何制作并通过审核上架。现有 [PLUGIN-MARKET.md](../../PLUGIN-MARKET.md) 是机制与事务文档，[PLUGIN-API.md](../../PLUGIN-API.md) 是契约文档。另外 [PLUGIN-MARKET.md](../../PLUGIN-MARKET.md) 的「外部仓库发布」小节称外置仓库 CI「检出主仓库并设置 `PYTHONPATH`」，与实际外置仓库（如 anysearch 当前 `main`）只跑 ruff/compileall/pytest 不符。
5. 插件包规则散落在 `mohobot/plugins/manifest.py`、`mohobot/plugins/installer.py`、`mohobot/plugins/market.py` 与文档中，作者没有可执行的本地/CI 检查手段。

目标：

- 让 TODO 只保留「需要维护者动作或决策」的活动信息，历史项归档为索引，状态一律以 GitHub 与目标分支代码为准。
- 给 `docs/designs/` 与 `docs/superpowers/` 建立统一状态口径与唯一索引。
- 新增使用者向《插件市场使用指南》与作者向《社区插件制作与提交要求》，按「强制/推荐/安全红线」分级，并把主仓库作为要求唯一来源。
- 提供 `scripts/check_plugin_package.py`，规则复用宿主解析器，支持目录与 release 压缩包，输出可供人读与 CI 使用。
- 模板仓库链接由维护者后续提供，本轮在作者文档中留明确占位，不自行创建模板仓库。

非目标：

- 不重写历史设计正文，只补注状态行。
- 不修改插件运行时行为、安装事务语义或面板接口。
- 不改索引仓库 `mohobot-plugin-index`（只在作者文档中给流程与链接；索引仓库改造另议）。
- 不新增签名校验、不改变代理信任模型。
- 不创建、不合并、不发布任何 release。

## 2. 文档职责模型（方案 A：三层文档）

| 层 | 文档 | 读者 | 负责 | 不负责 |
|---|---|---|---|---|
| 使用层 | 新增 `docs/PLUGIN-MARKET-GUIDE.md` | 部署者/管理员 | 面板操作、源管理、更新/卸载、数据位置、排障、安全边界 | 事务内部实现、索引字段规范 |
| 作者层 | 新增 `docs/PLUGIN-AUTHORING.md` | 社区作者 | 包格式、清单、分级要求、CI 基线、发布与索引提交流程、更新/下架规则、模板入口 | 宿主 API 全量签名（链接 `PLUGIN-API.md`） |
| 机制层 | 保留 `docs/PLUGIN-MARKET.md` | 维护者/审核者 | 索引格式、来源、安装/更新/卸载事务与崩溃恢复、面板接口与错误映射 | 面向新手的操作步骤 |
| 契约层 | 保留 `docs/PLUGIN-API.md` | 插件作者/维护者 | `mohobot.api` 导出、清单字段、钩子、注入、热重载契约 | 上架审核要求 |
| 治理层 | 新增 `docs/DESIGN-INDEX.md`；改写 `TODO.md` | 维护者 | 设计状态索引、活动待办与决策 | 实时 PR/CI 状态 |
| 工具层 | 新增 `scripts/check_plugin_package.py` | 作者/审核者 | 包结构与分级检查 | 替代人工审核或运行时加载 |

互链规则：README 文档导航新增使用指南与作者指南；`PLUGIN-MARKET.md` 顶部加「使用说明见…、作者要求见…」；`PLUGIN-API.md` 顶部加「上架要求见…」；`PLUGINS.md` 顶部加作者指南链接；`HANDOVER.md` 职责表加入新增文档与 `DESIGN-INDEX`。使用指南与作者指南之间互链，避免同一条规则写两处。

## 3. TODO 结构

改版后的固定结构：

- `§0 使用与维护规则`：状态枚举（`待决策`/`可执行`/`被阻塞`/`观察中`）、优先级（P0–P3）、每条必填字段（来源、边界、验证方式、完成条件）、更新时机（release PR 前、issue 关闭时、复审结束时）、与 GitHub 的关系（不复制 PR/CI 状态）。
- `§1 活动待办`：`1.1 待决策`（需要维护者拍板）、`1.2 可执行任务`（无关联 issue 的明确任务）、`1.3 待跟进 issue`（仅 OPEN issue，带链接）、`1.4 复审观察`（待转 issue，写明来源 review/PR）、`1.5 技术债/可选`。
- `§2 已交付索引`：按日期批次记录方向与关键 PR，仅索引，不重复状态表。
- `§3 历史决策与基准`：带日期的决策与性能数据，标注「仅描述当时环境」。
- `§4 测试与 CI 口径`：保留指向 `AGENTS.md`、`DEVELOPMENT.md`、`ci.yml` 的入口，不固定通过数量。

迁移规则：

- 已关闭 issue（`#135`、`#176`、`#167`、`#105`）移入 §2/§3，注释交付 PR；`#105` 更正为 PR 引用。
- 仅保留 `#137`、`#143` 为活动 issue。
- 待办中的复审动作放 §1.4（本批次为 #201）；#203 已交付，移入 §2，保留原始审查供追溯。不复制实时 PR/CI 状态。
- 历史性能基准（history flush、prompt 缓存命中）移入 §3 并保留日期与边界。

初稿核对基点：2026-12-01，`dev=432d7a3`；当时开放 issue 仅 `#137`、`#143`，#201、#203 均为复审观察入口。后续核对时点见 TODO §3。

## 4. 设计/计划状态与索引

状态枚举（唯一口径，`DESIGN-INDEX.md` 与文件状态行共用）：

| 状态 | 含义 |
|---|---|
| `提案（未实施）` | 仅有方案，未获批准或无实现 |
| `已批准·实施中` | 方案已确认，实现/验收未完成 |
| `已实现·已合入（PR/批次）` | 已进入 `dev` 或 `main` |
| `已实现·待合入（PR 评审中）` | 实现存在但在评审分支，未合入 |
| `历史记录（已修复/已交付/实施前设计）` | 只作决策历史 |
| `已取代` | 被后续设计替代，保留追溯 |

规则：

- `docs/designs/*.md`、`docs/designs/specs/*.md`、`docs/superpowers/specs/*.md`、`docs/superpowers/plans/*.md` 首部统一加 `> 状态：… · 日期：… · 交付：…`；已有状态行的就地统一格式，已有正文不动。
- `docs/DESIGN-INDEX.md` 为唯一汇总表（文档、类型、状态、日期、基线/交付、说明），新建 spec/plan 时同 PR 登记。
- 无法确认交付 PR 的，状态写 `已实现·已合入（dev）` 并在说明中指向代码/提交范围，不猜 PR 号。
- 历史设计稿不删除、不改写成「当前状态」（沿用 `CONTRIBUTING.md` 既有规则）。

本批次映射：

| 文档 | 状态 | 交付依据 |
|---|---|---|
| `docs/designs/logger_newline_bug.md` | 历史记录（已修复） | PR #93 |
| `docs/designs/REQ-3_meme_stealer_refactor_design.md` | 历史记录（实施前设计） | PR #61/#64 |
| `docs/designs/REQ-6_news_feature_design.md` | 已实现·已合入 | REQ-6；注入窗口见 TODO §1.2 |
| `docs/designs/REQ-7_OOC_mitigation_design.md` | 已实现·已合入 | REQ-7 |
| `docs/designs/singing_backend.md` | 提案（未实施） | — |
| `docs/designs/song_index_cache_async_build_design.md` | 历史记录（已交付） | PR #98 |
| `docs/designs/specs/2026-11-29-pre-main-issues-design.md` | 已实现·已合入 | #193、#194 |
| `docs/superpowers/specs/2026-11-23-plugin-entry-root-design.md` | 已实现·已合入 | #171 |
| `docs/superpowers/specs/2026-11-23-plugin-market-transaction-design.md` | 已实现·已合入 | #172 |
| `docs/superpowers/specs/2026-11-24-market-runtime-recovery-design.md` | 已实现·已合入 | #172 批次（dev 历史） |
| `docs/superpowers/specs/2026-11-30-n1-n2-maintenance-barriers-design.md` | 未入库 | 本地候选分支 `bugfix/release201-n1-n2-maintenance`（`4dc1dd1`，未推送、无 PR）；推送开 PR 后改为「已实现·待合入」 |
| `docs/superpowers/specs/2026-12-01-docs-todo-plugin-authoring-design.md` | 已实现·待合入（PR 评审中） | 本设计（两个文档/工具 PR；实现已在开放 PR 中） |
| `docs/superpowers/plans/2026-11-23-plugin-config-save-implementation.md` | 已实现·已合入 | #170 |
| `docs/superpowers/plans/2026-11-23-plugin-entry-root-implementation.md` | 已实现·已合入 | #171 |
| `docs/superpowers/plans/2026-11-23-plugin-market-transaction-implementation.md` | 已实现·已合入 | #172 |

## 5. 插件市场使用指南（`docs/PLUGIN-MARKET-GUIDE.md`）

结构：读者与文档关系 → 前置条件（网络、代理、重启语义）→ 打开面板与界面元素（刷新索引、源状态标签）→ 安装（含 `activation=disabled`、审计 `not_written`、首次失败与覆盖失败的差别）→ 更新（仅市场安装记录、版本必须更高、失败回滚与 409）→ 卸载（回收站、是否删除配置与私有数据、内置插件不可删）→ 启停/重载/配置热应用 → 自定义源（ID/名称/URL 规则、官方源只读、删除源不影响已安装）→ 已安装优先于内置与系统插件约束 → 数据与文件位置（`data/plugins/`、`plugins_config/`、`plugins_data/`、`plugin_recycle/`、`plugins_state.json`、`plugin_sources.json`、`plugin_registries.json`、`cache/plugin_market/`、`.market-journal/`）→ 排障表（400/404/409/500 与常见原因）→ 安全边界（安装即信任、代理不是信任锚）。

事实来源：`mohobot/web_panel/static/index.html` 的市场 UI 与客户端行为、`mohobot/plugin_market/service.py`、`mohobot/plugin_market/sources.py`、`mohobot/plugin_market/journal.py`、`PLUGIN-MARKET.md`。不复制事务内部细节。

## 6. 社区插件制作与提交要求（`docs/PLUGIN-AUTHORING.md`）

分级定义与内容：

1. **强制·安装/加载校验（代码会拒绝）**：目录形态与包根 `metadata.yaml`（或 `.yml`，≤1 MiB）；`name` 正则 `^[a-z][a-z0-9_]{1,63}$`；`author` 为 GitHub 登录名；`version` 语义化版本；`repo` 仅 `https://github.com/{owner}/{repo}`；`api_version` 为正整数且等于宿主 `mohobot.api.api_version`（当前 1）；`entry` 必须是包根相对 `.py` 且存在；`logo`/`entry` 不得越界；`tags` 为字符串数组；`mohobot_version` 为 PEP 440 约束；安装目录名等于 `name`；压缩包 ≤50 MiB、解压 ≤100 MiB、拒绝绝对路径/`..`/符号链接，包根或单层包裹目录含清单；入口类字面名 `Plugin`；异步钩子（`on_message`/`on_message_observed`/`on_notice`/`on_meta`/`on_request`/`on_perception`/`on_tick`）必须 `async def`，`on_config_update` 必须同步；`interval_sec` 为正数；`on_startup`/`on_shutdown` 各 30 秒上限。
2. **强制·上架审核（人工/CI 拦截）**：`LICENSE` 文件与清单 `license` 一致；`README` 含安装、配置、命令、数据路径、权限与第三方依赖说明；`tests/` 至少一组可离线运行用例；CI 通过 `ruff --select E9,F63,F7`、`python -m compileall -q .`、`pytest`；release 资产必须与实际测试对象一致（下载资产 → SHA256 → 解压回归）；版本号与索引一致；仓库名 `mohobot-plugin-<slug>`；不得与系统插件同名；宿主不会自动安装 `requirements.txt`，第三方依赖必须在 README 说明并尽量提供可选降级。
3. **推荐**：只导入 `mohobot.api`；用 `file_store.json_update`；后台任务走注入的 `TaskSupervisor`；错误处理与日志前缀；`global_triggers` 多 bot 去重；导入期无副作用；`on_shutdown` 释放资源；插件数据只写 `data/plugins_data/{name}/`。
4. **安全红线（拒绝上架/下架）**：提交真实密钥、token、Cookie、私钥或用户隐私数据；导入期执行任意命令/下载执行/持久化后门；删除或覆盖宿主及其它插件数据、写插件目录之外路径；未声明的数据采集或外传、隐藏遥测；release 资产与源码/索引不一致；未说明来源的二进制 blob；使用不兼容许可证却标注宽松许可；绕过宿主安全与限速机制。

另含：仓库与推荐结构、**模板占位（`TEMPLATE_LINK_TBD`，由维护者后续补已完善模板链接）**、本地校验命令、CI 基线片段、发布与索引提交流程（tag → release 资产 `<name>-<version>.zip` → 下载校验 → 回归 → 更新 `index.json` → 索引 PR → 验收合并）、更新与下架规则、常见问题。

## 7. 校验脚本契约（`scripts/check_plugin_package.py`）

- CLI：`check_plugin_package.py PATH [--json] [--strict]`；`PATH` 可为插件目录或 release 压缩包。
- 复用宿主规则：插入仓库根到 `sys.path` 后使用 `mohobot.plugins.manifest.parse_manifest`、`check_compatibility`、`mohobot.plugins.installer` 的大小/路径常量与包根判定，不复制正则与上限。
- 分级输出：
  - `error`（退出码 1）：安装/加载会被拒绝的项，以及安全红线（密钥、私钥、恶意路径、符号链接、超限）；目录模式按文件总大小校验 100 MiB 解压上限；损坏 zip 归为 `archive/invalid`。
  - `warn`：上架审核必须项与推荐项（README/LICENSE/tests/schema/依赖说明/导入边界等）；文档占位符（如 `sk-xxxx…`、`AKIA…EXAMPLE`）降级为 warn。
  - 通过：其余检查。
- `--strict` 把 `warn` 视为失败（`layout/dir_name` 目录名提示豁免，因为它只表示本地检出/自动归档目录形态，不影响安装）；`--json` 输出机器可读结果；仅读取，不写插件目录；压缩包解压到系统临时目录并在结束时清理。
- 输出包含清单摘要、严重级别分组、压缩包 SHA256（便于填索引）、结论；退出码 `0` 通过、`1` 存在 `error`（或 strict 下 `warn`）、`2` 用法/环境错误。
- 测试：`tests/test_plugin_package_check.py` 用临时目录覆盖合法包、非法清单字段、缺失 LICENSE/README/tests、坏 schema、密钥与占位符、非 async 钩子与基类钩子、`mohobot` 内部导入、目录超限、损坏 zip、zip 越界与符号链接、合法 zip（含 SHA256）、`--strict`（含目录名豁免）与 `--json`。

## 8. 文档同步点

| 文件 | 改动 |
|---|---|
| `README.md` | 文档导航新增使用指南与作者指南两行 |
| `docs/HANDOVER.md` | 职责表新增 `PLUGIN-MARKET-GUIDE`、`PLUGIN-AUTHORING`、`DESIGN-INDEX`；更新 TODO 描述；补文档更新责任一句 |
| `CONTRIBUTING.md` | 文档职责段加入 `DESIGN-INDEX` 与更新规则（行为变更同步文档、release PR 前刷新 TODO、新 spec/plan 登记索引） |
| `docs/PLUGINS.md` | 顶部加作者指南入口 |
| `docs/PLUGIN-MARKET.md` | 顶部加使用/作者入口；「外部仓库发布」小节的 CI 表述改为「基础三件套强制 + 包校验脚本推荐」并链接作者指南 |
| `docs/SPEC-TEMPLATE.md` | 状态词改为 `DESIGN-INDEX` 的统一枚举 |
| `docs/PLUGIN-API.md` | 顶部加上架要求入口 |
| `docs/ADMIN.md` | 插件市场操作入口链接使用指南（如有相关段落） |

## 9. 验证与完成标准

PR1（治理，纯文档）：

- 相对链接存在性检查（脚本遍历改动文档的 markdown 链接）；
- `git diff --check` 无空白错误；
- 状态映射逐项与 GitHub/提交核对；
- 纯文档改动不运行测试，PR 描述如实写明。

PR2（插件文档 + 工具）：

- `python -m pytest -q tests/test_plugin_package_check.py`（32 例，含对抗样例）；
- `python -m compileall -q scripts/check_plugin_package.py`；
- `python -m ruff check --select E9,F63,F7 scripts/check_plugin_package.py tests/test_plugin_package_check.py`；
- 对真实外置插件快照（已有 `metadata.yaml` 的仓库副本）运行脚本，验证通过路径与 SHA256 输出；另用损坏 zip、私钥文件、101 MiB 目录做对抗验证；
- 相对链接与 `git diff --check`；
- 视耗时运行 `tests/_run_all.py` 全量，并如实报告结果；不把未运行写成通过。

## 10. 交付与回滚

- 两个分支均以 `dev@432d7a3` 为基线：`docs/todo-and-doc-governance`（PR #205）与 `docs/plugin-market-authoring`（PR #204），各自独立 PR；不合并、不发布。
- 交付后状态由 `docs/DESIGN-INDEX.md` 维护。
- 全部为文档与新增独立脚本，无运行时路径改动；回滚为 revert 对应 PR。
- 风险：校验脚本与代码规则漂移（缓解：复用宿主解析器；后续 API/清单变更时同 PR 更新脚本与测试）；TODO 再次过期（缓解：§0 更新规则 + `HANDOVER`/`CONTRIBUTING` 交叉引用）。

## 11. 自审

- 除模板仓库链接（明确标注 `TEMPLATE_LINK_TBD`，等维护者提供）外无占位。
- 状态映射、开放 issue 均按 2026-12-01 记录核对，PR 状态只以链接指向 GitHub；不承诺实时。- 「已批准」指本轮对话中维护者的确认，仓库内没有独立审批记录；`DESIGN-INDEX` 的状态行是索引元数据，不是审批凭据。
- 未新增运行时行为；未授权推送、合并或部署。
- 每个新增文档都有唯一职责与互链，不重复机制文档内容。
