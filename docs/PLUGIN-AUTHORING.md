# 社区插件制作与提交要求

面向社区插件作者：从零写一个 Mohobot 插件，到通过审核进入[插件市场](PLUGIN-MARKET-GUIDE.md)。本文是上架要求的**唯一来源**；要求按「强制 / 推荐 / 安全红线」分级，其中「强制·安装/加载校验」的规则由宿主代码执行，发布前可用 `scripts/check_plugin_package.py` 自查。

- 插件 API、钩子、注入与热重载契约见[插件 API 与清单](PLUGIN-API.md)。
- 市场索引格式、安装/更新/卸载事务与恢复见[插件市场机制](PLUGIN-MARKET.md)。
- 开发环境、配置 schema 与扩展步骤见[开发指南 §6](DEVELOPMENT.md)。

> 文档基点为 2026-12-01 的当前代码。`api_version` 当前为 **1**；宿主升级 API 时本文与校验脚本会同步更新。

## 1. 前置约定

- 外置插件**统一使用目录形态**：包根包含 `metadata.yaml`（或 `metadata.yml`）与入口文件；单文件插件只适用于主仓库内置插件，市场不接收。
- 每个插件一个公开 GitHub 仓库，仓库名 `mohobot-plugin-<slug>`；插件名（`metadata.yaml` 的 `name`）只用小写字母、数字、下划线，且以字母开头。
- 只导入 `mohobot.api`。这是发布约定，当前加载器没有 import 守卫，但内部模块随时可能重构，越界导入的插件会在宿主升级时损坏。
- 插件代码运行在宿主进程内、以宿主权限执行。没有沙箱，也没有签名校验，README 必须如实说明插件会访问什么。

## 2. 一眼清单

| 分级 | 内容 | 由谁拦截 |
|---|---|---|
| 强制·安装/加载校验 | 包结构、`metadata.yaml` 字段、归档限制、`class Plugin`、异步钩子声明、`api_version` 匹配 | 宿主安装器/加载器直接拒绝 |
| 强制·上架审核 | LICENSE、README、测试、CI 通过、release 资产与实际测试对象一致、版本与索引一致、依赖声明、安全审查 | 维护者审核索引 PR 时拒绝 |
| 推荐 | 只导入 `mohobot.api`、`file_store`、`TaskSupervisor`、日志前缀、无导入期副作用、资源清理 | 不阻塞上架，但影响可维护性 |
| 安全红线 | 密钥/凭据/隐私数据、导入期执行命令、删除宿主数据、未声明采集外传、资产与源码不一致、许可证不符 | 拒绝上架或下架 |

## 3. 强制·安装/加载校验（代码会拒绝）

### 3.1 包结构

```text
mohobot-plugin-demo/
  metadata.yaml          # 必需，包根
  main.py                # 默认入口，可由 entry 指定其它包根相对 .py
  _conf_schema.json      # 可选，仅包根生效
  requirements.txt       # 可选，宿主不会自动安装
  README.md
  LICENSE
  tests/
```

- 压缩包内清单可以位于包根，或位于唯一的单层包裹目录中（GitHub 自动归档的 `<repo>-<ref>/` 形式也接受）；其它布局会被拒绝。
- `_conf_schema.json` 只从包根读取，嵌套入口目录里的同名文件不会生效。
- 入口类字面名必须是 `Plugin`，且必须定义在入口模块中；加载器按模块内类名查找。

### 3.2 `metadata.yaml` 字段

```yaml
name: demo
author: your-github-login
display_name: 演示插件
version: 1.0.0
description: 一句话说明
repo: https://github.com/your-github-login/mohobot-plugin-demo
license: MIT
api_version: 1
mohobot_version: ">=0.1.0"   # 可选，PEP 440
entry: main.py                # 可选，包根相对路径，默认 main.py
tags: [demo]                  # 可选，字符串数组
logo: logo.png                # 可选，包根相对路径
```

| 字段 | 必需 | 规则 |
|---|---|---|
| `name` | 是 | `^[a-z][a-z0-9_]{1,63}$`；安装目录名以它为准 |
| `author` | 是 | GitHub 登录名；`plugin_id = author/name` |
| `display_name` | 是 | 面板显示名 |
| `version` | 是 | 语义化版本（如 `1.0.0`、`1.1.0-rc.1`） |
| `description` | 是 | 一句话说明，也用于旧字段 `desc` 的兼容 |
| `repo` | 是 | 仅 `https://github.com/{owner}/{repo}` |
| `license` | 是 | 与仓库 `LICENSE` 一致（如 `MIT`、`AGPL-3.0`） |
| `api_version` | 是 | 必须等于宿主 `mohobot.api.api_version`（当前 `1`） |
| `mohobot_version` | 否 | PEP 440 约束，用于限定宿主版本范围 |
| `entry` | 否 | 包根相对 `.py` 路径，不得越界，文件必须存在 |
| `tags` | 否 | 字符串数组 |
| `logo` | 否 | 包根相对路径；文件不存在会在检查中告警 |

清单文件上限 1 MiB。任何字段不合法都会在执行入口前拒绝加载，不会"部分加载"。

### 3.3 发布压缩包

- 归档 ≤ 50 MiB，解压后 ≤ 100 MiB。
- 拒绝绝对路径、`..`、盘符路径与符号链接；解压总大小超限拒绝。
- 发布资产建议用 `git archive` 从 tag 生成，包根保持仓库根结构：

```bash
git archive --format=zip --prefix=mohobot-plugin-demo/ \
  -o demo-1.0.0.zip v1.0.0
sha256sum demo-1.0.0.zip
```

### 3.4 运行时契约

| 钩子 | 触发 | 返回 | 要求 |
|---|---|---|---|
| `on_message` | 消息进入插件拦截器 | `(handled: bool, reply: str \| list[dict] \| None)` | `async def` |
| `on_message_observed` | 群消息在 gate 前（含未 @bot） | 同上；只消费明确匹配的消息 | `async def` |
| `on_notice` | 群/好友通知 | `None` | `async def` |
| `on_meta` | 元事件（如心跳） | `None` | `async def` |
| `on_request` | 好友申请/群邀请 | `bool`（接管后框架不再自动同意） | `async def` |
| `on_perception` | 感知注入 | `str` | `async def` |
| `on_tick` | 周期任务 | `None` | `async def`，配合正数 `interval_sec` |
| `on_startup` | 插件激活 | `None` | async 或 sync 均可；异步执行上限 30 秒 |
| `on_shutdown` | 停用/重载/退出 | `None` | async 或 sync 均可；异步执行上限 30 秒 |
| `on_config_update` | 配置保存后 | `None` | **必须同步**，不要 `async def` |

类属性（框架读取）：`global_triggers`（群内多 bot 去重，不注册命令）、`no_prefix_triggers`（无 `/` 前缀触发）、`bind_bots`（限定 bot）、`interval_sec`（配合 `on_tick`）、`info`（面板命令说明）。

### 3.5 API 版本

- 宿主加载时校验 `metadata.yaml` 的 `api_version` 与 `mohobot.api.api_version` 相等，不匹配直接拒绝加载。
- `api_version` 只在宿主公开 API 发生不兼容变更时递增；普通功能发布不要改它。
- 插件可在 `mohobot_version` 限定所需宿主版本，但不要用它替代 `api_version`。

## 4. 强制·上架审核（人工/CI 拦截）

### 4.1 许可与文档

- 仓库包含 `LICENSE` 文件，许可证与 `metadata.yaml` 的 `license` 一致；核心框架为 MIT，插件可自行选择但必须如实声明（例如移植代码保留上游 AGPL 声明）。
- `README.md` 必须说明：插件做什么、如何安装与启用、配置项与默认值、命令与权限要求、数据写在哪个目录、第三方依赖与安装方式、已知限制。

### 4.2 测试与 CI 基线

- `tests/` 至少有一组可离线运行的 `test_*.py`，不依赖真实 OneBot、真实 LLM 或生产数据。
- 仓库 CI 必须通过以下三件套（推荐在任何 Python 3.12 环境本地先跑）：

```bash
pip install ruff pytest pyyaml packaging
ruff check --select E9,F63,F7 .
python -m compileall -q .
python -m pytest -q tests
```

- 鼓励在 CI 中追加包检查 job（见 §8.3）。这是推荐项，不阻塞上架；审核时维护者会自己跑一遍。

### 4.3 资产与实际测试对象一致

发布前必须对**实际 release 资产**验收，不能只测仓库工作树或内置副本：

1. 打 tag 并上传 `<name>-<version>.zip`；
2. 下载该资产，计算 SHA256 并与将写入索引的值一致；
3. 在临时目录解压该资产，运行包检查脚本与插件回归；
4. 资产、源码与索引三者不一致时不合并索引更新。

### 4.4 依赖声明

- 宿主**不会**自动执行 `requirements.txt` 或 `pip install`；插件不能假设依赖已被安装。
- 优先只使用标准库与宿主已提供的依赖；确需第三方库时，在 README 写明安装命令与版本范围，并尽量提供缺失依赖时的降级或清晰报错。
- `check_plugin_package.py` 发现包根存在 `requirements.txt` 时会报告 `deps/requirements` 警告，即使 README 已写安装步骤；这是提醒作者“宿主不会自动安装”，在 `--strict` 下会阻断发布。若插件只依赖宿主已有库，可不分发该文件，并在 README 写明宿主版本要求；若确实需要额外库，应保留声明并把警告视为人工审核项。
- 发布资产中不要包含 `venv/`、`node_modules/`、缓存或本地配置。

### 4.5 命名与唯一性

- 仓库名必须是 `mohobot-plugin-<slug>`，插件名与 slug 对应；`plugin_id` 全局唯一。
- 不要与系统内置插件同名：市场安装的同名外置插件会覆盖内置副本，系统插件不应通过市场分发。
- 版本号必须递增；同一版本不要重复发布资产（索引以 SHA256 为准，重发会被审核拒绝）。

### 4.6 安全审查

- 仓库与资产中不得有真实密钥、token、Cookie、私钥、用户隐私数据或生产地址。
- 导入期不得执行网络请求、命令执行、文件删除等副作用；所有副作用放在钩子或启动后的任务中。
- 数据只写 `data/plugins_data/<name>/`；不得读写其它插件的数据、`data/` 下的业务数据或仓库外路径。
- 发消息必须走宿主注入的 `ws_server`（`send_group_msg`/`send_private_msg`/`send_image` 等），不要自建连接绕过队列限速与出站归档。
- 网络访问目标、管理员命令、批量改群/删好友等危险能力必须在 README 明示，默认关闭破坏性行为。

## 5. 推荐做法

- **导入边界**：只 `from mohobot.api import ...`；需要宿主私有能力时先在主仓库提 issue 讨论，不要直接 import 内部模块。
- **文件 I/O**：使用 `json_read`/`json_write`/`json_update`/`JSONLWriter`；同一文件的读改写用 `json_update`，关键数据自行用临时文件加 `os.replace`。
- **后台任务**：注入 `TaskSupervisor`，用固定 `owner`（`create_task(coro, name=..., owner=...)`）；不要 `asyncio.create_task` 裸跑。重载与退出会按 `plugin:{name}` 命名空间取消任务，因此不要在导入期启动不可取消的后台任务。
- **资源清理**：在 `on_shutdown` 中关闭网络会话/写入器/外部进程，避免重载后泄漏。
- **日志**：使用 `mohobot.api.logger`，带插件名前缀；异常日志包含可定位的上下文，不打印密钥。
- **多 bot 去重**：群内命令用 `global_triggers` 声明，避免多 bot 重复响应。
- **配置**：在 `_conf_schema.json` 声明默认值与类型；`on_config_update` 中刷新派生缓存；不要依赖宿主自动影响已构造实例。
- **数据生命周期**：为已发送消息 ID、缓存、临时文件设计容量上限或过期清理，避免长期运行无限增长。

### 5.1 Bot 关键词编辑与插件配置的边界

#210 的本地关键词编辑单元只服务宿主“配置文件 → 每 Bot → 关键词回复”，不改变 `_conf_schema.json`、插件配置存档、敏感字段处理或公开插件 `api_version`。插件仍从 `self.plugin_config` 取配置，并用同步 `on_config_update` 更新派生状态；不要把 Bot 编辑字段加入插件 schema，也不要自行写 `data/bots/{bot_id}/config.json`。

定制宿主面板的客户端须区分两种表示：磁盘仍是 `keyword_replies` 字典，接口的 `keyword_reply_editor.entries` 则是有序数组。例如关键词 `10` 排在 `2` 前时，必须保留数组顺序，不能先转成 JavaScript 对象再枚举。写入通过既有 Bot 配置服务，将 entries 和**同一 Bot 读取所得**的 baseline 成对提交；基线包含关键词内容与顺序，不是鉴权凭据。关键词冲突会拒绝整次提交，行错误可含 1 起算的 `row`；旧字典调用虽兼容，不具备这份新协议的并发保护。

插件作者无需接入该宿主内部接口。需要新增通用插件控件、插件字段冲突保护或密钥编辑协议时，仍须另行设计；当前保存关键词也不表示 K1 消息匹配链已接通。完整读写示例、只读兼容与错误语义见[关键词编辑规格](superpowers/specs/2026-12-07-issue210-keyword-editor-design.md)，管理员操作见[配置与管理员参考](ADMIN.md#在面板逐条编辑-bot-关键词)。

## 6. 安全红线（拒绝上架或下架）

出现以下任一情况，维护者会拒绝索引 PR；已上架的会被移除索引并通知作者：

1. 提交真实密钥、token、Cookie、私钥、用户隐私数据，或在 README/测试中回显真实凭据。
2. 导入期执行任意命令、下载并执行代码、写入自启动/持久化后门。
3. 删除或覆盖宿主及其它插件的配置、数据、目录；写插件目录之外的路径；利用路径穿越。
4. 未声明的数据采集或外传（隐藏遥测、上报聊天内容/用户标识/文件）。
5. release 资产与源码、索引记录不一致；或包含来源不明的二进制 blob。
6. 使用与 `LICENSE` 不符的许可证，或违反上游许可证（如把 AGPL 代码标成 MIT）。
7. 绕过宿主安全机制（自建 OneBot 连接、绕过出站队列/限速、规避封禁、私聊用户索要凭据等）。
8. 以插件名义分发与功能无关的付费/推广内容，或强制外链。

## 7. 仓库与模板

**官方模板仓库（待补）**：维护者后续会提供已完善的插件模板仓库链接，本节保留占位 `TEMPLATE_LINK_TBD`。在链接补齐前，按 §3.1 的目录结构与 §3.2 的清单示例自建。

模板预计包含：`metadata.yaml`、`main.py`（`class Plugin` 与全部钩子骨架）、`_conf_schema.json`、`tests/`、CI、README 与 LICENSE 模板。拿到模板后仍需按本文 §4 与 §8 自查，模板不替代审核。

## 8. 本地开发与校验

### 8.1 运行插件

1. 把插件目录放到 `data/plugins/<name>/`（或用市场安装）。
2. 在面板「插件管理 → 已安装」启用并点「重载」。
3. 需要宿主注入的服务时（`inject_*`），确认宿主实际提供了对应服务；未启用的可选服务不会注入，插件必须处理缺失引用。
4. 开发期使用隔离的 `data/` 目录或副本，不要写生产数据。

### 8.2 包检查脚本

主仓库提供 `scripts/check_plugin_package.py`，规则复用宿主解析器（清单字段、兼容性、归档限制），并补充静态检查（钩子声明、schema、README/LICENSE/测试、依赖、导入边界与密钥风险）。

```bash
# 在主仓库内（.venv 已安装 pyyaml、packaging）
.venv/bin/python scripts/check_plugin_package.py /path/to/mohobot-plugin-demo
.venv/bin/python scripts/check_plugin_package.py /path/to/demo-1.0.0.zip --json
.venv/bin/python scripts/check_plugin_package.py /path/to/mohobot-plugin-demo --strict
```

- 退出码：`0` 通过；`1` 存在 `error`（`--strict` 时 `warn` 也算失败，目录名提示除外）；`2` 用法/环境错误。
- `error`：安装/加载会被拒绝，或命中安全红线，发布前必须修复。
- `warn`：上架审核必须项或推荐项，建议修复；`--strict` 用于发布门禁。
- 对压缩包会输出 SHA256，可直接填入市场索引。
- 目录模式会按文件总大小估算解压上限（100 MiB）；压缩包模式由宿主在解压时强制校验 50 MiB 归档 / 100 MiB 解压上限。
- 密钥扫描覆盖代码、文本、证书与脚本文件；单文件超过 5 MiB 或无法读取时会提示扫描未完成，并导致 `--strict` 不通过。需要通过严格门禁时，应拆分或移除该文件。文档中的示例占位符（如 `sk-xxxx…`、`AKIA…EXAMPLE`）会降级为 `warn`，发布前仍需确认不是真实凭据。

示例输出：

```text
[mohobot 插件包检查] /path/to/mohobot-plugin-demo
清单: name=demo author=your-github-login version=1.0.0 api_version=1 entry=main.py
SHA256: 3f2c...（压缩包时显示）

警告（1 条，上架审核必须项/推荐项）：
  [warn] docs/readme: 缺少 README.md：上架审核要求安装/配置/命令/数据路径/权限说明

结论: 通过（1 条警告）
```

路径与命名说明：本地仓库目录名为 `mohobot-plugin-demo` 时不会有目录名告警；从 GitHub 下载的 `demo-main` 之类目录会提示目录名与插件名不一致，这是预期行为，不影响安装（安装目录以清单 `name` 为准）。`--strict` 只对需要作者修复的上架项生效：目录名提示（`layout/dir_name`）不会阻断发布，其余 `warn` 会阻断。

### 8.3 CI 示例

基础三件套（强制）：

```yaml
name: ci
on: [push, pull_request]
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-python@v5
        with:
          python-version: "3.12"
      - run: pip install ruff pytest pyyaml packaging
      - run: ruff check --select E9,F63,F7 .
      - run: python -m compileall -q .
      - run: python -m pytest -q tests
```

可选的包检查 job（推荐，需要检出主仓库；主仓库未提供可安装包，不要 `pip install mohobot`）。必须先将插件的 Git 跟踪内容暂存到 `RUNNER_TEMP`，再把该干净目录交给检查器；不能直接检查工作区根目录，因为其中的 `.mohobot` 宿主源码会被递归扫描为插件文件并触发 `imports/internal` 告警。

```yaml
  package-check:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: actions/checkout@v4
        with:
          repository: CarefreeSongs712/mohobot
          path: .mohobot
          ref: dev
      - uses: actions/setup-python@v5
        with:
          python-version: "3.12"
      - run: pip install pyyaml packaging
      - name: Stage tracked plugin files outside the host checkout
        env:
          PACKAGE_DIR: ${{ runner.temp }}/mohobot-plugin-demo
        run: |
          mkdir -p "$PACKAGE_DIR"
          git archive --format=tar HEAD | tar -xf - -C "$PACKAGE_DIR"
      - name: Check plugin package
        run: python .mohobot/scripts/check_plugin_package.py "$RUNNER_TEMP/mohobot-plugin-demo" --strict
```

将包暂存于宿主 checkout 之外，可避免检查器把 `.mohobot` 及其内部导入误认为插件内容；`git archive HEAD` 也让 CI 检查当前提交的 Git 跟踪文件，而不是本地缓存或未提交文件。若测试本身要 import 插件（进而 import `mohobot.api`），除了给 pytest 加上 `PYTHONPATH=.mohobot`，还要安装主仓库依赖（`pip install -r .mohobot/requirements.txt`；`mohobot.api` 会拉入 loguru、Pillow 等宿主依赖）。

## 9. 发布与索引提交

1. **合并与打 tag**：插件仓库 `main` 合并后打 `v<version>` tag。
2. **上传资产**：创建 release，附加 `<name>-<version>.zip`（结构见 §3.3）。
3. **验收实际资产**：下载该资产 → `sha256sum` → 解压到临时目录 → 跑 `check_plugin_package.py` → 跑插件回归。不能用仓库工作树或内置副本替代。
4. **更新索引**：在 [`mohobot-plugin-index`](https://github.com/CarefreeSongs712/mohobot-plugin-index) 的 `index.json` 中更新条目：

```json
{
  "$meta": {"schema_version": 1},
  "plugins": {
    "your-github-login/demo": {
      "author": "your-github-login",
      "name": "demo",
      "display_name": "演示插件",
      "version": "1.0.0",
      "description": "一句话说明",
      "repo": "https://github.com/your-github-login/mohobot-plugin-demo",
      "download_url": "https://github.com/your-github-login/mohobot-plugin-demo/releases/download/v1.0.0/demo-1.0.0.zip",
      "sha256": "<实际资产的 64 位十六进制>",
      "api_version": 1,
      "mohobot_version": ">=0.1.0",
      "license": "MIT",
      "tags": ["demo"],
      "updated_at": "2026-12-01"
    }
  }
}
```

`plugins` 的键必须等于 `author/name`；`sha256` 必填；`repo` 只允许 GitHub HTTPS；`$meta.schema_version` 当前为 `1`。

5. **提交索引 PR**：描述中附上资产 SHA256、实际资产验收命令与结果、插件仓库 tag 链接。维护者按 §3–§6 审核。
6. **合并后生效**：用户在面板刷新索引即可看到并安装。版本更新必须重复上述流程，`version` 递增且资产重新发布。

## 10. 更新与下架

- **版本策略**：遵循语义化版本。修复用 patch、兼容功能用 minor、破坏性变更用 major，并在 README 给出迁移说明。
- **API 兼容**：`api_version` 只在宿主 API 变更时同步修改；不要用版本号掩盖不兼容。
- **配置迁移**：schema 字段重命名/删除时，在 `on_config_update` 或启动逻辑中兼容旧值，并在 README 说明。
- **下架**：维护者可从索引移除条目（当前索引没有单独的 `deprecated` 字段）。已安装用户保留本地版本，不会自动删除；需要用户手动卸载或升级。
- **安全事件**：确认属于 §6 红线时立即移除索引并通知作者与用户；修复后按完整发布流程重新上架。
- **长期不维护**：长期无法构建、CI 持续失败或无法联系维护者的插件，维护者可移除索引；不删除已安装用户的本地文件。

## 11. 常见问题

**为什么只接受目录形态？** 市场安装要求包根有 `metadata.yaml`，配置 schema 也只从包根读取；单文件插件无法满足这套包根语义，容易在覆盖安装/卸载时出错。

**为什么 `api_version` 必须严格相等而不是兼容范围？** 宿主没有跨 API 版本的兼容层；等值校验能让不兼容插件在安装/加载时明确失败，而不是运行期产生难以定位的错误。

**能不能依赖 pip 包？** 可以，但宿主不会自动安装。README 必须写清安装方式，并尽量在缺失依赖时给出可读错误或降级。

**能不能访问内网/本机服务？** 技术上行得通（插件运行在宿主进程内），但审核会检查：未声明的内网访问、读取宿主数据、危险操作属于红线。确有需要时在 README 与索引 PR 中说明用途与访问范围。

**宿主升级后插件坏了怎么办？** 如果宿主公开 API 发生不兼容变更，`api_version` 会递增，旧插件会被拒绝加载并提示版本不匹配；作者需要按新 API 更新并发布新版本。

**修改了已上架版本怎么办？** 不要覆盖已发布资产；递增版本重新走发布流程。索引以 SHA256 为准，覆盖资产会导致现有用户校验失败。

## 12. 相关文档

- [插件市场使用指南](PLUGIN-MARKET-GUIDE.md)：安装、更新、卸载、换源与排障。
- [插件市场机制](PLUGIN-MARKET.md)：索引格式、来源、事务与恢复、面板接口。
- [插件 API 与清单](PLUGIN-API.md)：`mohobot.api` 导出、钩子、注入、配置与热重载。
- [开发指南 §6](DEVELOPMENT.md)：插件开发、配置 schema 与扩展步骤。
- [贡献指南](../CONTRIBUTING.md)：分支、PR、测试与提交前检查。
