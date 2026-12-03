# 参与贡献

欢迎提交功能、修复、测试与文档 PR。开始前请先读：

| 文档 | 用途 |
|---|---|
| [AGENTS](AGENTS.md) | 数据、并发、生命周期、扩展、验证、安全与授权的硬性约束 |
| [docs/DEVELOPMENT.md](docs/DEVELOPMENT.md) | 代码结构、扩展步骤、测试与 CI 口径 |
| [docs/CODE-MAP.md](docs/CODE-MAP.md) | 快速定位模块与修改入口 |
| [docs/ADMIN.md](docs/ADMIN.md) | 配置、管理员权限、用户可感知行为与备份边界 |
| [docs/PLUGINS.md](docs/PLUGINS.md) | 插件命令与配置入口 |
| [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md) | 新环境部署模板与发布前检查 |
| [docs/SPEC-TEMPLATE.md](docs/SPEC-TEMPLATE.md) | 跨模块功能/行为变更的规格模板 |
| [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md) | 社区行为准则与举报方式 |
| [SECURITY.md](SECURITY.md) | 漏洞的私密报告渠道（不要公开披露细节） |

## 分支与 PR

1. 从最新 `origin/dev` 建分支：`feat/<topic>`、`bugfix/<topic>`、`fix/<topic>` 或 `docs/<topic>`。
2. 改动只提交到该分支，通过 PR 合入 `dev`；`main` 只接受维护者的 release PR。
3. PR 描述按 `.github/PULL_REQUEST_TEMPLATE.md` 填写：改了什么、为什么、影响面、验收标准与验证结果；涉及数据/配置/脚本时说明回滚方式。
4. 涉及运行时行为的改动补回归测试；纯文档改动在验证中注明“未运行测试”，并检查链接与格式。
5. 维护者的实现 PR 由独立复核确认，审核意见与结论留在 PR 中；小修复的流程可相应简化。

## 开发流程

### 新功能

- 明确目标、场景与验收标准；只有**跨模块、行为有歧义或影响多个入口**时才按 [docs/SPEC-TEMPLATE.md](docs/SPEC-TEMPLATE.md) 写 spec（放 `docs/designs/`，状态口径见 [docs/DESIGN-INDEX.md](docs/DESIGN-INDEX.md)），其余直接提 issue/PR。
- 评审后建分支实现；大功能可拆多个 PR。

### Bug 修复

- 普通修复从 `dev` 建 `bugfix/<topic>`；紧急修复是否对发布线进行由维护者决定，决定热修时从 `main` 建 `hotfix/<topic>`，合入 `main` 发布后回流 `dev`（推送/发布仍按 [AGENTS](AGENTS.md) §6 取得授权）。
- PR 描述必须写明：**触发条件、被违反的不变量、根因、修复点、验证结果**（模板中已留字段）。
- 修复需有能证明该场景的回归测试；无法自动化的部分说明手工验证方式。

### 发布

`dev` 经审查与 CI 后由维护者通过 release PR 合入 `main` 并打版本标签；不直接推送 `main`。发布与部署检查见 [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md)。

### 规格生命周期

- 设计与计划文件首部写明 `> 状态：… · 日期：… · 基线/交付：…`，状态取值与登记规则见 [docs/DESIGN-INDEX.md](docs/DESIGN-INDEX.md)；新建 spec/plan 时在同一个 PR 登记索引。
- 进行中的 spec 标“提案 / 已批准·实施中”，实现完成后更新为“已实现·已合入（PR）”或“已实现·待合入（PR 评审中）”。
- 已完成的历史设计**不删除**：本仓库保留 `docs/designs/` 作为决策历史，但不得把历史设计当作当前行为说明；持久约束由测试和 [AGENTS](AGENTS.md) 承载。

## 提交前检查

- 按改动范围运行相关 pytest；涉及主链/并发/插件重载/装配时补跑对应专项，命令与覆盖边界见 [docs/DEVELOPMENT.md](docs/DEVELOPMENT.md#1-开发环境与日常循环)。
- `compileall` 通过；Ruff 门禁为 `E9,F63,F7`（CI 定义见 `.github/workflows/ci.yml`）。
- 改前端时提取内联脚本执行 `node --check`。
- 不要提交密钥、Cookies、本地配置、`data/`、`logs/` 或真实用户数据；测试使用临时目录与替身。
- 文档与实现不符时，先核对当前调用链再改文档；历史审计/设计稿要标明时间基点，不能当作当前事实。

## 文档职责

- 用户/管理员：README、[docs/ADMIN.md](docs/ADMIN.md)、[docs/PLUGINS.md](docs/PLUGINS.md)；
- 开发与架构：docs/DEVELOPMENT.md、docs/CODE-MAP.md；
- 部署与发布：docs/DEPLOYMENT.md；
- 未完成事项与决策：[TODO.md](TODO.md)（更新规则见其 §0）；
- 设计/计划状态：[docs/DESIGN-INDEX.md](docs/DESIGN-INDEX.md)；
- 历史审计与设计稿：保持日期/版本标注，不改写成“当前状态”。

更新要求：行为变更的同 PR 更新受影响文档；新增 spec/plan 登记设计索引；`dev → main` 的 release PR 前刷新 TODO 的核对基点与活动项；纯文档 PR 至少检查相对链接与格式。

## 关于 AI 辅助

- 人类负责目标、场景与验收结论；AI 可以起草代码、测试与文档（含 spec 与代码地图），但提交者必须能解释、调试并维护所提交的内容。
- AI 生成的说明不能替代实际验证结果；描述行为时以源码、测试和本次运行的退出码为依据，跳过/失败项如实报告。
- spec 可以由人或 AI 起草，但需经非作者审核；审核可随实现 PR 一起进行。

## 许可

核心框架为 [MIT](LICENSE)；各移植插件保留上游许可（如 `plugins/meme_stealer`、`plugins/proactive_chat` 的 AGPL-3.0），提交前确认改动未违反对应许可。
