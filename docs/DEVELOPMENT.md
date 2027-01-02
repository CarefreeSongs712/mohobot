# Mohobot 开发指南

> 面向要改这个仓库的人。目标：读完能独立加插件、加配置项、加 LLM 工具、加 DB 字段，并且知道每处改动该动哪些文件。
>
> 这份指南随代码演进，版本号与行数等动态信息不作为验收基线。
> 文末「已知坑与不一致」一章是实际踩点记录，**建议先读那一章**。

---

## 0. 项目速览

一个进程同时服务多个 QQ 机器人的**多 Bot AI 框架**，基于 asyncio + OneBot v11 **反向 WebSocket**（框架当服务端，NapCat / LLOneBot / Lagrange 当客户端连进来）。

```
QQ 协议端(NapCat 等) ──反向WS──▶ WSServer ──▶ MessageHandler ──▶ 拦截器链 ──▶ LLM/插件
                                     │
                                     ├──▶ WebPanel  http://127.0.0.1:9090  (主管理面板)
                                     └──▶ review/   http://127.0.0.1:9091  (审核面板, 独立进程)
```

技术栈：Python 3.12+ / asyncio / websockets / FastAPI + SSE / SQLAlchemy(SQLite) / OpenAI SDK / loguru / Pillow。

三条数据原则（README 明确写的，改代码时必须守住）：

1. **原始数据不可变**：`data/history/` 是只读 JSONL 归档，**绝不允许**作为 LLM 实时输入。
2. **工作数据可变**：`data/contexts/` 是 LLM 实时推理用的记忆（JSON 数组）。
3. **历史入库**：完成的对话轮次另写 SQLite `conversations` 表。

代码分层：

| 目录 | 职责 |
|---|---|
| `main.py` | 装配容器 `MohobotApplication`：创建并互连所有组件 |
| `mohobot/ws_server.py` | 反向 WS 服务端 + 出站队列 |
| `mohobot/bot_manager.py` | Bot 实例生命周期、QQ 绑定、群内 bot 感知 |
| `mohobot/message_handler.py` | **消息处理管线（核心）** |
| `mohobot/context_manager.py` | 会话上下文读写 + AI 总结压缩 |
| `mohobot/llm_service.py` | LLM 流式/工具/视觉/用量 |
| `mohobot/interceptors/` | 拦截器链：封禁、插件、内置命令、关键词 |
| `mohobot/services/` | 横切服务：用量、出站队列、TTS、任务监管、审计、LLM 工具注册表 |
| `mohobot/emotion/` | 情感系统（好感度/亲密度/关系阶段/长期记忆） |
| `mohobot/ban/` | 全局封禁名单 |
| `mohobot/music_knowledge/` | 歌曲知识库（SQLite 事实库 + 模糊匹配 + 多源定时同步） |
| `mohobot/knowledge/` | 虚拟歌手知识库（RAG 文档分块 + 向量索引 + 语义检索与 Rerank） |
| `mohobot/db/` | 独立 SQLite（`conversations` 表） |
| `mohobot/web_panel/` | 主管理面板（FastAPI + 单文件前端 `static/index.html`） |
| `mohobot/plugin_market/` | 插件市场：索引/来源、安装更新卸载事务（journal）与启动恢复 |
| `mohobot/plugins/` | 插件导入跟踪（`imports.py`）、安装器与来源记录 |
| `plugins/` | 动态加载插件 |
| `review/` | 聊天记录审核面板（半独立进程） |
| `tests/` | 原生 runner 与 pytest 双入口回归测试 |

---

## 1. 开发环境与日常循环

```bash
# 依赖
pip install -r requirements.txt

# 配置（global.yaml 已被 .gitignore 排除）
cp config/global.example.yaml config/global.yaml
# 填 LLM Key，或用环境变量：
export MOHOBOT_LLM_API_KEY="sk-xxx"
export MOHOBOT_VISION_API_KEY="sk-xxx"     # 可选

# WebUI 首次必须初始化密码（没有默认 admin/admin）
export MOHOBOT_WEB_PASSWORD='your-strong-password'

# 启动
python main.py
#   WS   监听 config/global.yaml → server.port（示例 8081；dataclass 默认 8060）
#   面板  http://127.0.0.1:9090 ｜ 审核面板 http://127.0.0.1:9091 ｜ 表情包插件 http://127.0.0.1:9092
```

### 分支模型

| 分支 | 用途 | 说明 |
|---|---|---|
| `main` | 发布分支 | 唯一发布线；只接受走完 PR、审查与 CI 的合并 |
| `dev` | 集成分支 | 汇聚经审查的功能/修复 PR，并作为常规开发 PR 的目标分支 |
| `feat/<topic>` | 功能分支 | 例如 `feat/ctx-restore`；通过 PR 进入 `dev` |
| `bugfix/<topic>` | 缺陷修复分支 | 例如 `bugfix/outbound-cancel`；通过 PR 进入 `dev` |
| `docs/<topic>` | 文档分支 | 文档校准或整理，通过 PR 进入 `dev` |

约定要点：

- 常规功能、修复和文档改动走 **分支 → PR → 审查 → CI → 合并 `dev`**；发布改动再由维护者通过 release PR 合入 `main`。不直接推 `main`。
- 分支名不使用前导 `/`：写 `feat/login` 而不是 `/feat/login`。
- Git **不允许** 同一仓库同时存在 `feat` 与 `feat/<topic>`（`refs/heads/feat` 与 `refs/heads/feat/*` 冲突）；因此 `feat`、`bugfix` 采用前缀形式。若团队决定使用字面 `feat` / `bugfix` 分支，必须先把现存 `feat/*`、`bugfix/*` 改名。
- 默认分支与分支保护属于仓库设置，不能通过文件 PR 修改；需要时由仓库管理员在维护窗口调整。

### 发布与部署约定

- 代码先经常规 PR 流程合入 `dev`；发布到 `main` 需独立 release PR 与维护者授权。不直接推送 `main`。
- 部署时只更新经审查合入 `main` 的提交；在经授权且核实的安装目录执行 fast-forward 更新，遇到分叉或本地修改立即停止，不做无备份 reset/force 操作。
- systemd 是仓库提供的新安装模板；实际部署可能使用其他服务管理方式。不要在服务运行时另起 screen/nohup/手工进程；代码更新后需重启实际管理的进程，面板进程内重启不能加载新 Python 代码。通用检查单见 [`docs/DEPLOYMENT.md`](DEPLOYMENT.md)。

### 回归测试

开发环境先安装 `python -m pip install -r requirements-dev.txt`。测试不需要生产配置、LLM API Key 或真实机器人连接；使用隔离数据与替身边界。

```bash
python -m pytest -q tests --ignore=tests/test_concurrency.py  # 逐用例；pytest.ini 自动 await async 测试
python -m pytest -q -n auto --dist loadfile tests --ignore=tests/test_concurrency.py  # 并行(~4-5x 快)；loadfile 让同文件用例同 worker，规避顺序/模块状态依赖
python -m pytest -q -n auto tests/test_<你的模块>.py  # 改一个模块时只跑相关用例(秒级)
python tests/_run_all.py          # 兼容旧调用的 pytest 转发入口；CI 直接运行 pytest，专项见下方 CI 表
python tests/test_context_summary.py   # 单文件（多数测试自带 __main__）
python tests/test_concurrency.py  # 被 _run_all 排除，必须单独跑
python tests/_js_check.py         # WebUI JS 括号平衡检查（改 index.html 后跑）
python tests/smoke_startup.py     # 全临时数据 + mock WS/review，不启动真实服务
python tests/test_persona_ab.py   # 人设评估离线状态机/LLM/图卡/API 回归
python tests/mock_persona_ab_panel.py --port 19091  # 临时模拟 WebPanel，仅监听 localhost
```

关键词编辑器另有按需运行的真实 Firefox 验收，不由根 pytest 或兼容入口自动执行：

```bash
python tests/browser_keyword_editor.py
# Firefox 包装器无法直接启动 BiDi 时，指定本机原生二进制（Linux snap 示例）：
python tests/browser_keyword_editor.py --firefox /snap/firefox/current/usr/lib/firefox/firefox
```

需要 Python 3.12+、已安装的项目依赖（含 `websockets>=13.0`）与支持 WebDriver BiDi 的 Firefox；当前实测平台是 Linux。入口按脚本位置定位仓库，可以从其他目录用脚本绝对路径运行。它使用临时 profile、回环临时端口及假 API，不读取业务配置、登录真实面板或调用真实后端；页面的 `apiJSON`/`personaReadJSON` 包装器保持真实实现。焦点套件会先重新加载页面，避免前面的原生交互残留浏览器焦点导航起点状态。

全部 54 项行为断言（34 项原编辑/保存、2 项配置错误、12 项运行时开关、6 项重绘焦点）、页面源码一致性和 HTTP/BiDi/进程组清理都通过才退出 0；缺依赖、浏览器启动失败或任一检查失败均返回非零。控制台给出临时输出目录，其中包含 JSON 报告、截图与 Firefox 日志。`--output` 可指定一个尚不存在的输出目录，`--firefox` 指定二进制。原始 34 项验收、503 草稿保护与恢复的历史结果见 [PR215 P3 跟进验收](validation/2026-12-08-pr215-p3-follow-up.md)；重绘焦点回归见 [PR215 焦点修复验收](validation/2026-12-09-pr215-focus.md)；K1 初次运行时开关与联合事务的浏览器验收见 [K1 运行时验收](validation/2026-12-09-issue210-keyword-runtime.md)；后续开关草稿与保存响应快照回归见 [PR217 两项 P2 修复验收](validation/2026-12-12-pr217-review-fixes.md)。

### 人设 A/B 核心集成与存储约束

- `services/persona_ab.py` 是主链共享服务，不是插件；main 注入 MessageHandler、CommandHandler、WebPanel。
  MessageHandler 在会话快照、引用和临时上下文准备后、普通 stream 前抽样；未命中仍用原链。
- `_prepare_messages` 准备非人设输入；普通 `_build_messages` 保留包装和 TTS 行为。
  评估只调用 `prepare_input` 一次，`complete_prepared` 复制共享输入、拼人设，无 tools/TTS，
  冻结客户端和模型参数。SDK 自动重试关闭，仅服务端允许一次对应候选受控重试。
  阶段硬上限：准备 60s、两版生成 120s、降级重试 60s、渲染 30s、每次发送 15s。
  最终失败发送独立说明，不将错误或说明写入 assistant 上下文。来源 message_id 去重。
  `votes`/回应率只统计有效反馈（A/B/平局/都不好），跳过单列，不计偏好票。
- `/ab` 在 ban 检查后立即消费，不进入感知、情感或 LLM；投票不依赖会话存在。
  switch 使用 `PersonaService.bind_session(expected_generation, require_active, expected_content_hash)`，
  人设锁内校验 hash，再按 persona → maintenance → chat → file 顺序原子绑定。
  不允许持评估文件锁获取人设锁。配置选择的人设参与删除/恢复引用检查。
- `persona_ab_repository.py` 每 Bot/用户一份 JSON，路径 `data_dir/persona_ab/{bot_id}/{user_id}.json`。
  同一 asyncio 文件锁执行读改写，临时文件 flush/fsync/replace。适用于当前单进程部署；
  不提供跨进程文件事务。记录仅保存本轮问题/候选、人设快照/hash、模型公开参数、映射、
  会话 generation、投票与切换，不存 API Key、客户端或完整历史。
- 状态 `generating → sending → pending → voted/expired`；异常进入 failed/fallback/aborted/delivery_unknown。
  网络与渲染不持文件锁；Pillow 在线程生成内存 base64，每页 1200×1240，默认最多 8 页，
  超限不截断，改发完整文本。WS 必须获得整个图片组明确成功才计展示；unknown 不重发图片。
- 主链 `append_context` 返回 False 时停止 DB/情感回写；投票不改变历史。
  重启恢复 pending/冷却；中断生成 aborted、中断发送 delivery_unknown，不自动重发。
- `/api/persona-ab` 与 `/api/persona-ab/export` 复用面板认证；详情统一转义用户文本。
  统计仅表示单轮同历史偏好。聊天 ZIP 备份不包含 persona_ab；独立 JSON 导出，首版无恢复导入。
  单用户 JSON 与统计全量扫描适合首版规模，未来大样本需索引/归档。

### GitHub Actions CI

`.github/workflows/ci.yml` 在 PR、`push main` / `push dev` 和手工触发时执行。只读仓库权限，不使用生产密钥；同一 PR 或 `dev` 分支的新运行会取消旧运行，`push main` 不取消旧运行。Linux 测试在 Python 3.12 与 3.13 并行运行 pytest、插件热重载、mock 启停和并发专项。`tests/_run_all.py` 仅是兼容旧调用的 pytest 转发入口，不再作为额外 legacy CI job。手工触发必须填写用于比较的完整 `base_sha` 与 `head_sha`，不能留空或退化扫描全仓历史。

**本地提交前不要复制 CI 的完整矩阵。** 提交前至少运行与改动直接相关的测试（例如 `python -m pytest -q tests/test_<你的模块>.py`），以及改动类型需要的 `compileall`、Ruff、`git diff --check` 或专门脚本；涉及主链/生命周期时补跑 `tests/test_concurrency.py`、`tests/test_ban_pipeline.py`、`tests/test_plugin_reload.py` 或 `tests/smoke_startup.py`。这些改动相关用例会与 CI 共跑，提供“没有跳过本地自检”的最小重叠；Windows/3.13 矩阵、完整依赖审计和密钥扫描由 CI 承担，不要求开发者提交前复跑。

CI 的 `secrets-diff` 只检查事件 base 到 head 最终树的新增行，并拒绝新增疑似凭据；`dependency-audit` 在三个独立解析环境中运行固定版本 `pip-audit`，审计报告和现有基线均可下载。依赖安装/审计工具失败按阻塞处理，不把网络错误伪装成“无漏洞”。

| job | 范围 | 是否阻塞 PR |
|---|---|---|
| Linux tests (Python 3.12 / 3.13) | 两个版本并行执行 compileall、并行 pytest（排除并发文件，并将含性能阈值的 `test_friend_audit_fixes.py` 单独串行运行）、插件热重载专项、mock 启停、并发专项；失败时上传 JUnit/命令日志。`tests/_run_all.py` 是兼容入口，不作为额外 job | 是 |
| Windows platform regressions (Python 3.12) | Windows 标准 `.venv/Scripts/python.exe` 与 Node 22 执行面板 DOM、文件锁、缓存身份/时间戳、备份恢复、封禁事务标记短暂 sharing violation 重试、HTTP 恢复孤儿标记成功/失败及五个非 symlink 路径边界用例 | 是 |
| Perception calendar floor | 安装固定的 `chinese-calendar==1.12.1`，验证节假日数据下限及 2027 年感知日期边界 | 是 |
| Added-lines secret scan | 使用固定校验和的 Gitleaks，只扫描事件 base/head 最终树新增行；报告仅包含规则、文件和行号等脱敏元数据 | 是 |
| Resolved dependency vulnerability audit | 三个独立解析环境分别审计根运行依赖、根开发依赖和表情插件开发依赖；固定 `pip-audit==2.10.1`，未基线化的新漏洞阻塞 | 是 |
| CI tooling regression tests | 离线验证密钥扫描范围、敏感值不进入报告，以及依赖审计基线/工具失败的 fail-closed 语义 | 是 |
| Minimum dependency floor (websockets 13.0) | 固定声明的最低 websockets 版本，执行 `pip check` 及导入/构造回归 | 是 |
| Lint changed Python files (new code) | 相对本次 base/head 的改动 Python 文件执行 Ruff `E4,E7,E9,F`（忽略 `E402`），并检查 diff 空白错误；手工触发必须显式提供两个完整 SHA，不允许静默跳过 | 是 |
| Syntax and control-flow checks | 全仓 Ruff `E9,F63,F7` | 是 |
| Meme plugin regression | 插件自己的 pytest 和现有 lint 规则 | 是 |
| Ruff debt report | Ruff `E4,E7,E9,F`（忽略 `E402`）的既有告警，写入 step summary 并上传 artifact | 否（job 保持绿色，见下） |

阻塞 job 是 PR 的合并信号；它们失败就是真的失败。Linux 测试脚本会为每个实际启动的步骤保存日志；pytest 只有在真实进程退出后才提供 JUnit。若 pytest 被外部超时终止而未能生成报告，脚本写入明确记录该进程退出码的失败 JUnit，不会以零失败占位掩盖超时。其他步骤分别使用 workflow 中配置的命令/超时。新增 Python 文件路径按 NUL 分隔读取，保留 Unicode 路径；文件名中若有换行则明确拒绝。密钥扫描器的 Git 与 Gitleaks 子进程均有硬超时，并过滤调用环境中的仓库/配置重定向变量。

`Ruff debt report` 是**信息性**的：它报告较宽规则集（忽略 `E402`）下的 lint 结果，但不阻塞 PR；报告写入 step summary，并作为 `ruff-debt-report` artifact 上传。具体条目数随代码变化，应查看对应 Actions 运行，不在此固定数字。全仓语法门禁使用 `E9,F63,F7`，改动 Python 文件另受上表较宽规则集约束。

**Python 兼容性策略：只支持 3.12+。** CI 使用 Python 3.12 作为基线，并以 Python 3.13 提供额外兼容性信号；CI 未证明 3.14+，仓库也未承诺 3.10/3.11 兼容。过去版本的兼容测试记录仅适用于当时提交，不代表当前支持范围。

仓库管理员还需在分支保护或规则集中逐项选择当前 workflow 的阻塞 job；新增或重命名 job 后同步规则，不能只固定最早的三个检查。workflow 本身不会修改保护设置，也不能仅凭全部 job 绿色断言分支保护已启用。

发布前先固定候选提交 SHA，再对同一合成版本执行完整验收：根 pytest、并发、封禁链、插件重载、mock 启停、独立 meme 套件及其 lint、全仓语法与改动文件 lint、编译、涉及页面的行为回归，以及临时数据上的升级/恢复检查。兼容入口 `tests/_run_all.py` 只转发根 pytest，不需重复运行。单个 PR 的绿色结果不能替代最终候选的验收；候选内容发生变化后，重跑受影响的检查并记录新 SHA。CI 不包含的专项仍由维护者执行，命令和覆盖边界见上文。验收后通过 `dev → main` 的 release PR 发布。

meme 插件应在独立目录执行，避免与根测试命名空间混用：

```bash
(cd plugins/meme_stealer && python -m pytest -q -rs tests)
(cd plugins/meme_stealer && python -m ruff check --isolated --select E4,E7,E9,F --ignore E402 main.py meme_stealer_core tests)
```

> 注意口径：meme 插件目录下的 `ruff check .`（不带 `--select`）**不是门禁**——ruff 0.17 默认规则集远宽于 CI 显式集，会报数百条存量风格债（含 CI 不扫的 `pages/`）。判红请以上面的 CI 命令为准。

插件 UMAP 用例和历史 schema 用例会在可选包或原始 Git 对象缺失时明确报告 skip。

测试数量会随代码与收集规则变化；不把未绑定具体提交的历史计数当作当前基线。当前应以本分支实际运行结果及 workflow 定义为准。

兼容入口 `tests/_run_all.py`：

- 将旧调用转发为当前 Python 解释器执行的 `python -m pytest -q tests`。
- 排除 `tests/test_concurrency.py` 与 `tests/test_friend_audit_fixes.py`，二者由独立专项运行，避免重复或性能阈值受并行影响。
- 将 pytest 子进程退出码原样返回；调用方可据此阻塞发布。
- 新 CI 工作流直接运行 pytest 与专项测试，不把此兼容入口作为额外 legacy job。

写新测试的约定：

```python
"""新功能回归测试: 一句话覆盖点。"""
import asyncio, sys, tempfile
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))   # 必需

from mohobot.context_manager import ContextManager
from mohobot.file_store import json_read


class FakeLLM:                       # 桩：按被测代码实际调用的签名实现
    async def chat(self, **kw):
        return ("桩回复", None)


async def test_feature_roundtrip() -> None:
    with tempfile.TemporaryDirectory() as td:      # 必须隔离磁盘
        mgr = ContextManager(data_dir=td)
        await mgr.append_context("bot_001", "group", "2001", [
            {"role": "111-昵称", "content": "你好", "timestamp": 1},
            {"role": "assistant", "content": "你好呀", "timestamp": 2},
        ])
        ctx = await json_read(Path(td) / "contexts/bot_001/group/2001/main.json")
        assert len(ctx) == 2
    print("[1] 覆盖点 OK")


async def main() -> None:
    await test_feature_roundtrip()

if __name__ == "__main__":
    asyncio.run(main())
```

桩的惯用写法：每个测试文件内联定义 `FakeWS` / `FakeLLM` / `FakePlugins`（不共享 fixture 库）。`FakeWS` 需要提供 `send_to_bot(bot_id, action, params=None, wait_response=False, timeout=10.0)`、`send_group_msg`、`send_private_msg`，并记录调用。要测 `MessageHandler` 的私有方法时，惯用 `MessageHandler.__new__(MessageHandler)` + 手工绑定属性，避免构造重组件。

---

## 2. 启动装配：`main.py` 的 `MohobotApplication`

`startup()` 的顺序是有依赖的，加组件时要插进正确位置：

| 步骤 | 内容 |
|---|---|
| 1 | `GlobalConfig.load(config_path)`（路径来自 `MOHOBOT_CONFIG`，默认 `./config/global.yaml`） |
| 2 | 建数据目录：`data/{bots,history,contexts,cache/images}` + `plugins_dir` |
| 3 | `BotManager` → `migrate_legacy_bots()`；`ContextManager`；`UsageRecorder` |
| 3b | 歌曲知识库 `SongInfoMatcher`/`SongInfoService`（失败降级为 None） |
| 4 | `LLMService`；把 `summarize_context` 注入 ContextManager + `set_trim_config(...)` |
| 4b | 情感系统 `EmotionManager`（`emotion.enabled` 为真才建，失败降级） |
| 4c | `ImageCache`；TTS `TTSService`（`tts.enabled` + `base_url`，失败降级） |
| 5 | 创建 `PluginSystem`，准备管理员配置、任务监督器、歌曲匹配器和可选 Anysearch 客户端；此时不激活插件 |
| 6 | `DatabaseManager`（`database.enabled`）→ `MessageHandler(...)` |
| 7 | 拦截器：`BanStore`/`BanInterceptor`、`CommandHandler`、`KeywordFilter` |
| 8 | `WSServer` → 回填循环引用（`message_handler._ws`、`command_handler._ws`）；若启用 TTS，注入 WS 并启动 TTS；最后连接入站回调 |
| 8b | `PluginSystem.set_runtime_refs(...)` → `load_plugins()`；先注入，再调用 `on_startup` |
| 9 | `ws_server.start()`，此时才开始接收入站事件 |
| 10 | `WebPanel` 创建 + 作为受监管任务启动 |
| 11 | 上下文周期压缩任务 `context-sweep` |
| 12 | `_maybe_start_review_panel()` 拉起审核面板独立进程 |

**拦截器链顺序（`main.py:241`）**，顺序本身是语义：

```python
interceptors = [ban_filter, plugin_system, command_handler, keyword_filter]
#               封禁静默丢弃 → 插件(含 /jrlp 等别名) → 内置命令(/help /sess) → 关键词兜底
```

**事件回调**：`WSServer._dispatch` 把事件作为**独立 task** 派发（`owner="events"`），慢处理器不会阻塞 WS 连接。

**优雅关闭**：`shutdown()` 顺序为 WebPanel → 插件 `on_shutdown` + 取消 owner `plugins` → 取消 `context-sweep` → 情感 flush → TTS stop → WS stop → LLM close → ImageCache close → MessageHandler.close()（刷文件 writer）→ UsageRecorder close → supervisor shutdown。

关闭阶段发生普通异常时仍继续清理其他服务，最后报告失败；已完成的阶段按资源实例记录，重试只处理尚未完成的阶段。情感落盘失败时保留原 manager 和 dirty 状态；监管器仍有在途任务也视为关闭未完成。`startup()` 在关闭成功前拒绝重新装配，修复存储故障后可重试关闭/重启，不能用新实例覆盖未落盘状态。

`WSServer.stop()` 先关闭新事件/消息准入并排空出站队列，再结清在途发送和归档，最后关闭 WebSocket 与归档 writer。已派发消息的归档由传输层持有，supervisor 取消发送调用方时不取消归档；关闭期间仍接收已有发送的 echo，超时才使用 `local:` 身份。私聊合并转发与普通消息走同一禁用检查、队列、追踪和归档路径。

应用进入关闭时先同步退休当前插件代，封闭事件、配置变更和工具准入；工具排空超时、调用方取消或在途激活/回滚都不能重新开放该代。旧实例与任务仍保留供重试，成功退休后重新装配的新代可正常启用。普通热重载在退休前排空失败时仍恢复旧代准入。

> **关键约束（`main.py:551-557` 有注释警告）**：`startup()` 和 `run_forever()` 必须共享**同一个 event loop**。曾用两次 `asyncio.run()` 导致服务器全部死亡。

**重启**：`WebPanel` 的 `POST /api/settings/restart` → 1 秒后调 `MohobotApplication.restart()` → **进程内** `shutdown()` + `startup()`。所以 `shutdown` 必须真的释放端口（面板先 `stop()` 再 await 其任务，超时则取消，否则重启会 `Address already in use`）。

---

## 3. 消息处理管线（`mohobot/message_handler.py`）

这是全项目最核心的文件。`handle_event` 是入口，按事件类型分流；`_handle_message` 是消息主路径。

### 3.1 `_handle_message` 执行顺序

1. **记录群内 bot 存在**（`note_group_message`）→ 全局指令去重与合并回复的依据。
2. **群聊最近消息缓冲**（`_note_group_recent`，内存 `_group_recent_msgs`，单条截断 80 字）。
3. **环境感知收集**（`plugin_system.collect_perception` → 缓存 `_perception_text`）。
4. **群聊多 bot 合并回复**（`_try_merged_group_reply`）：命中 `_MERGED_GROUP_TRIGGERS` 且群内多 bot 时，由随机选中的 bot 收集全部 bot 回复，发一条合并转发，其余 bot 静默；返回 `True` 即消费掉。存在 @ 定向（开头 @ 任意具体 QQ，含外部 bot）时不做合并。
5. **插件观察钩子**（`plugin_system.dispatch_observed`）：**所有消息**（含未 @bot 的群消息）在 gate 之前先过一遍插件。返回 `(True, reply)` 即消费。存在 @ 定向时钩子照常运行以保留副作用，但未被 @ 的 bot 的消费结果被丢弃（开头 @ 外部 bot 时所有本框架 bot 都丢弃消费结果）。
6. **群 gate**（`_should_respond_to_group`）—— 只在以下情况放行：
   - 文本以 `/` 开头（命令）
   - 文本 strip 后 lower == `ping`（全局，无需斜杠）
   - **直接 @ 本 bot 的 QQ**（不是 @all）
   - 引用的消息 id 属于**本 bot 自己发过的**（`BotInstance.is_my_message` 追踪）
6.5. **@ 定向**（`_mention_restricts_command`）：消息开头（首个非空白正文段之前）@ 了**任意具体 QQ**（含其他框架的 bot、普通成员；不含 @全体）时，指令只由该 QQ 对应的本框架 bot 执行；@ 多只则它们各自执行，未被 @ 的 bot 静默跳过，@ 外部 bot 时本框架所有 bot 都跳过。指令正文里的 @（如 `/ban @某人`）视为参数，不当作定向。没有开头 @ 目标时，保留「@ 了已绑定 bot（任意位置）才定向」的兼容规则；没有任何具体 @ 目标时行为不变。此判断优先于第 7 步抽签；未知指令提醒与 `no_prefix_triggers` 同样遵循。
7. **全局指令去重**（`_should_defer_global_command`）：命中全局指令且群内多 bot 时，只有随机抽签选中的 bot 继续（存在 @ 定向时不做抽签）。
8. **私聊图片限流**（`_check_image_rate_limit`，10 秒冷却，超限剥掉 image 段只留文本）。
9. **图片引用归一化**（`_normalize_image_segments`）：NapCat 群图常只有 `file` 没有 `url`，经 `get_image` API 换 base64 → data URI。
10. **拦截器链**：`for interceptor in self._interceptors: handled, response = await interceptor.intercept(...)`；`handled=True` 则发回复并 return。
11. **ping/PONG**：剥空白后完全匹配 → 回 `PONG`。
12. **LLM 路径**：
    - 解析引用消息（`_resolve_quoted_display`，走 `get_msg` API，TTL 缓存）→ 作为 `system` 块注入
    - `_build_legacy_context`：加载 context + 追加**临时** `system` 块（群聊最近消息 / 环境感知 / 情感状态），**这些块不写回文件、不参与总结**
    - `_stream_llm_reply` → 流式接收 + 分段发送（见 3.3）
    - 成功且有内容 → `append_context`（写 `user` + `assistant` 两条）+ `_persist_legacy_turn`（写 SQLite 两行）+ `emotion.schedule_turn`

### 3.2 消息内容渲染规则

`_render_message_content(bot_id, message, describe_missing=...)` 把消息段渲染成给 LLM/上下文看的文本：

- 纯文本段：原文拼接。
- `reply` / `at` 段：**不进内容**（reply 只用于取 id，at 不入文）。
- `image` 段：有 `summary`（NapCat 表情包，如 `[动画表情]`）直接用；否则占位 `[图片]`，**第一张照片**会尝试替换为 `[图片]（概要：…）`。
- 其他段走 `_SEG_PLACEHOLDERS`：`[语音]` `[视频]` `[表情]` `[合并转发]` `[卡片消息]` `[文件]`。
- `describe_missing=True`（引用消息场景）会缓存未命中时**现调视觉**；`False`（上下文存储）只读缓存。

> 铁律：**绝不把段列表的 repr 存进上下文或送进 LLM**（归一化后含 base64 data URI，会爆 prompt）。

### 3.3 分段发送算法（`_flush_ready_segments`）

「标点符号 + 长度分隔法」，优先级从高到低：

0. **长引文保护**：`“…”` 内长度 ≥ 16（`_QUOTE_MIN_LEN`）视为完整语段（歌词/台词）整体单独成段；引文**未闭合**（流式中途）时绝不在引文中间切分。引文前的文字在 `_seg_max_len` 窗口内按 `_QUOTE_PREFIX_BOUNDARY`（含冒号/破折号）找最近边界；窗口内无边界时硬切前缀，引文仍完整保留（前缀很短且无边界时保持与引文相连）。
1. **双换行 `\n\n`** —— 段落分隔，无最小长度要求，但不返回仅空白段；分隔符中的第一个双换行保留在正文段，其后连续换行归一化移除。单个 `\n` 不是分隔。空白段不占发送尝试数或熔断配额。
2. **硬上限** `_seg_max_len`（默认 60）：非引文段超限强制切，尽量切在最后一个标点。受保护长引文本身可超过该上限。
3. **软下限** `_seg_min_len`（默认 12）：达到最小长度后可在最后一个强标点（`。！？!?…`）或弱标点（`；;，,、`）处切。

发送时：首段可按 `reply_quote` 引用触发消息，后续段之间 `random.uniform(segment_delay_min, segment_delay_max)` 随机延迟。配置全在 `ReplyConfig`。

### 3.4 其他管线行为

- **合并转发**：群聊纯文本回复 ≥ `_forward_min_len`（600 字）自动改合并转发，每块 1000 字（`_forward_chunk_chars`），失败回退普通发送。
- **工具结果泄漏防御**：`_sanitize_tool_leak` —— 整条以 `[工具` 开头则丢弃；含 `"\n[工具调用: "` 则截断。
- **私聊自动回复过滤**（`ignore_auto_reply`，默认开启）：消息先归档，再于主处理链前检查；命中后静默忽略，不进入插件/命令/LLM 处理。当前规则包括 `[自动回复]` 前缀及同一 bot/用户连续 **3 条**相同文本（**300 秒**窗口）；常量见 `mohobot/message_handler.py:_AUTO_REPLY_REPEAT_LIMIT/_AUTO_REPLY_REPEAT_WINDOW`，回归见 `tests/test_auto_reply.py`，用户侧说明见 [ADMIN §3](ADMIN.md#3-私聊自动回复过滤)。
- **戳一戳**：`notice_type=notify, sub_type=poke` 且 target 是本 bot → 从 `touch_replies` 随机取一条回复。优先级：bot 私有 > 全局 > 内置 `DEFAULT_TOUCH_REPLIES`。
- **request 事件**：交给插件 `on_request`；插件不接管则**静默不处理**（不自动同意好友/入群）。
- **上下文写的 role 是 `"QQ号-昵称"`**（`_speaker_role`），LLM 靠这个知道「谁说的」；`LLMService._build_messages` 把非 `user`/`assistant`/`system`/`summary` 的角色转成 `user` 并加 `[role]: ` 前缀。
- **`summary` 角色** → 转成 `system` 的「【较早对话总结】」块。

---

## 4. 数据层与持久化铁律

### 4.1 `file_store.py` —— 所有新 I/O 必须走这里

```python
from mohobot.file_store import json_read, json_write, json_update, JSONLWriter, ensure_dir

data = await json_read(path)                      # 缺失/空 → None
await json_write(path, data, pretty=True)         # 整体覆盖
new = await json_update(path, fn, default=[])     # 原子读-改-写（同一把锁内）
```

- 模块级 `_file_locks: {绝对路径: asyncio.Lock}`，按路径互斥。
- **`json_update` 是多人/多协程改同一文件时的唯一正确选择** —— 它把 read→mutate→write 全放在锁内，避免丢失更新（ContextManager 的 `append_context`、BanStore、插件配置都靠它）。
- `JSONLWriter` 是追加式写入器，每次 append 刷盘；MessageHandler 为每个 history 文件缓存一个 writer，关闭时统一 `close()`。
- ⚠️ **`json_write` 不是 temp+rename 原子写**：它是 `open("w")` 就地截断。进程在写到一半崩溃会留下半截文件（`json_update` 会把损坏文件当 `default` 处理）。

### 4.2 会话上下文布局与文档结构

```
data/contexts/{bot_id}/
├─ group/{group_id}/main.json                  # 群聊固定单会话
│                    session_index.json
└─ private/{user_id}/sess_main.json | sess_001.json | ...
                     session_index.json        # {"sessions":[{id,name,created}], "active":"..."}
```

群聊固定 `main.json`；私聊一个用户可有多个会话，由 `session_index.json` 索引。

**路径参数契约**：`bot_id` 与 `session_id` 只能包含 ASCII 字母、数字、`_`、`-`（1–128 字符）；`chat_type` 只能是 `private`/`group`；`chat_id` 只能是 1–20 位十进制数字。运行时、面板路由、备份/恢复与人设引用扫描共用同一组校验，且在生成锁或文件路径/替换现有数据前拒绝非法值，不能借助 `..`、分隔符、超长数字或任意目录名访问 contexts。

context 文件是**扁平 JSON 数组**，元素形如：

```json
{"role": "100000001-样例用户", "content": "你好", "timestamp": 1730000000}
{"role": "assistant", "content": "你好呀", "timestamp": 1730000001}
{"role": "summary",   "content": "【总结块】…", "timestamp": 1730000002}
```

**轮数计算**（`_count_rounds`）：`summary` 记 **1.0** 轮，其余每条记 **0.5** 轮，求和后 `ceil`。所以「一轮」= 一条 user + 一条 assistant。

### 4.3 上下文压缩（三种触发）

配置项全在 `GlobalConfig` 顶层：

```yaml
context_summary_enabled: true                 # 总开关
context_trim_at_rounds: 40                    # 满多少轮触发
context_trim_remove_rounds: 15                # 每次最早期多少轮交给 AI 总结
context_summary_age_hours: 3                  # 「旧对话」判定年龄
context_summary_sweep_enabled: true           # 周期时间压缩
context_summary_sweep_interval_minutes: 30
context_summary_min_interval_hours: 24        # 已压缩会话再次周期压缩的最小间隔
```

1. **满轮压缩**：`append_context` 后重读，轮数 ≥ `trim_at_rounds` → `_compact`。把最早的 `remove_rounds` 轮交给 `LLMService.summarize_context`，总结作为**唯一一个** `role="summary"` 块插到最前。总结块视为 1 轮，**可被再次嵌套总结**。
2. **满轮时顺带时间压缩**：`_head_for_compaction` 取「最早 N 轮」与「超龄前缀」两者中**更长**的那个（`_old_prefix_len` 从头扫描 `timestamp < now - age_hours` 的连续前缀，最多包含开头那一个 summary 块；**必须至少含一条非 summary 旧消息**才会返回非 0，避免孤立 summary 被反复总结）。
3. **周期扫描**：`main.py:_context_sweep_loop` 每 `sweep_interval_minutes` 调 `sweep_all_sessions()`，遍历所有 `private/{活跃会话}` 与 `group/main`。已压缩且未超轮数的会话受 `min_interval_hours` 日闸限制。

**失败语义差异（重要）**：`trim_on_failure=True`（满轮路径）总结失败也照裁，防止无限增长；`trim_on_failure=False`（周期路径）失败**保留数据**待下轮重试。

**并发保护**：`_merge` 在锁内重读，只有当前头部仍等于捕获时的头部（`_same_entries`，JSON 排序键比对）才写回，否则放弃。所以压缩不会覆盖并发 append 的新消息。

### 4.4 SQLite `conversations` 表

`schema`（`mohobot/db/sql_database.py`）：

```python
uuid (PK)  user_id  character_id  timestamp  source  type  content
speaker_id  speaker_nickname  meta_data
```

- `character_id` = `bot_id`；群聊行 `user_id` = **群号**，真实发言人放在 `speaker_id`/`speaker_nickname`。
- 唯一应用写入点：`message_handler._persist_legacy_turn`，每完成一轮写 **2 行**（`source="user"` / `"agent"`）。
- 连接参数：WAL + `synchronous=NORMAL` + `busy_timeout=15000`。

**加一列的固定套路**（增量迁移，不重建表）：

1. 在 `sql_database.py` 的模型加 `Column`。
2. 在 `_migrate_sqlite_schema` 加守卫：

```python
cols = {row[1] for row in connection.exec_driver_sql("PRAGMA table_info(conversations)").fetchall()}
if "new_col" not in cols:
    connection.exec_driver_sql("ALTER TABLE conversations ADD COLUMN new_col VARCHAR")
connection.exec_driver_sql("CREATE INDEX IF NOT EXISTS ix_conversations_new_col ON conversations (new_col)")
```

歌曲库同理，走 `song_database.py` 的 `_SONG_MIGRATION_COLUMNS` + `migrate_song_schema`。

### 4.5 其他存储位置

| 位置 | 内容 |
|---|---|
| `data/history/group/{群号}.jsonl` | 群聊合并归档（跨 bot 共享一个文件，写入时按 message_id 近期窗口去重，行内 `bot_id` 标注接收/发送 bot） |
| `data/history/{bot_id}/private/{QQ}.jsonl` | 私聊原始事件归档（不同 bot 与同一用户的私聊是不同对话，不合并） |
| `data/personas/personas.json` | 共享人设预设（系统编号、名称、正文） |
| `data/bots/{bot_id}/config.json` | per-bot 配置（`persona_id` 引用预设） |
| `data/cache/images/` + `data/cache/image_cache_map.json` | 图片缓存 + phash 映射 |
| `data/ban/{ban_list,banall_list,pass_list,passall_list}.json` | 封禁名单 |
| `data/emotion/{bot_id}/{user_states,memory}.json` | 情感状态与长期记忆 |
| `data/stats/llm_usage.jsonl` | 用量流水 |
| `data/audit/web_admin.jsonl` | 管理面板变更审计 |
| `data/plugins_config/{plugin}.json` | 插件配置（全局一份） |
| `data/plugins_state.json` | 插件启停状态 |
| `data/plugins_data/{plugin}/…` | 插件私有数据 |
| `review/data/review.db` | 审核面板自己的库 |
| `review/data/loader_cache.db` | 审核面板的 history 解析缓存（SQLite，按文件存取，可再生；取代旧 `loader_cache.json`） |

> `data/` 与 `logs/` **完全未纳入版本控制**（`git ls-files data` 为空）。

### 4.6 history 群聊合并布局（双写已移除）

群聊消息曾经每 bot 单独存一份（`history/{bot_id}/group/{群号}.jsonl`），同一条群消息多只 bot 都会收到 → N 份重复。现改为**合并存储 + 写入去重**：

- **写入**（两处）：`MessageHandler._archive_event`（收到的消息）写 `history/group/{群号}.jsonl`，行内注入 `bot_id`（接收 bot）；`WSServer._write_archive_line`（`message_sent`）写同一文件，行内 `bot_id`（发送 bot）。**私聊仍按 bot 分目录**，路径不变。
- **去重**：`MessageHandler._claim_group_mid` —— 每群一个 `OrderedDict` 窗口（`_GROUP_MID_WINDOW = 2048`），重复 mid 直接跳过合并写入。检查与登记之间无 await，天然互斥。窗口仅存内存：重启后理论上可能重复写一次，消费方（review loader 的 `seen_mids`）读侧兜底去重。
- **单写**：群消息/发言只写 `history/group/{群号}.jsonl`。旧的 `history_dual_write` 配置与旧布局写入代码已删除（2026-10-23）。旧布局文件不再产生；review loader 的 `history_path` 仍能按旧 session key 读取（`list_sessions()` 只枚举新布局，存量旧文件需迁移或按 key 直接调用）。
- **存量迁移**：`python scripts/migrate_history_layout.py`（**停机运行**）把旧 per-bot 群文件（含遗留 QQ 号目录）按 mid 去重合并进新布局、补 `bot_id`、按时间排序，旧文件移入 `data/history_legacy_{时间戳}/` 备份。幂等，可重复执行。
- **读侧适配**：review loader（群会话单文件 + 按行内 bot_id/@/引用做归属过滤，`_CACHE_VERSION` 已 bump 作废旧 sidecar）、chat_manager `history_path`（群路径不含 bot_id）、web_panel `_count_sync`（group 目录单层遍历）。备份/恢复/清理按 bot 筛选时不含群合并数据（共享，不拆分）。

---

## 5. 配置系统

### 5.1 结构

`GlobalConfig` 是纯 dataclass（**不是 pydantic**），`load()` 用 PyYAML + 逐字段 `raw.get(key, default)`。

| 顶层段 | 关键字段与默认 |
|---|---|
| `admins: list[int]` | 全局管理员 QQ（封禁系统与插件共用；回退旧 `ban.admins`） |
| `server` | `host="0.0.0.0"`, `port=8060`, `max_size=10MB`, `outbound_interval=0.5`, `outbound_maxsize=100`, `access_token=""`（反向 WS 鉴权, 空=不校验）；`outbound_enqueue_timeout` **已废弃**——队列满时 `submit()` 立即抛 `OutboundQueueFullError`，该值不再影响行为（字段保留仅为兼容旧配置） |
| `llm` | chat/vision/emotion 三组 model+base_url+api_key+温度+max_tokens；多提供商 `providers/chat_provider/vision_provider/emotion_provider`（WebUI"多提供商"页, `PUT /api/providers`）；`summarize_*/vision_prompt/vision_max_tokens/vision_temperature`；`stable_system_prefix=false`（实验开关, 前缀缓存）；`models: list[str]` 供 WebUI 下拉 |
| `web_panel` | `enabled/host/port=9090/username/password_hash` |
| `interceptor` | `keyword_file="./data/keywords.json"` |
| `reply` | `stream/segment_reply/segment_min_len=12/segment_max_len=60/segment_delay_min=0.2/segment_delay_max=0.5/reply_quote/strip_english_fillers=true/ooc_guard_enabled=true` |
| `database` | `enabled/folder="./data/database"/file="luotianyi.db"`（示例 yaml 写 `mohobot.db`） |
| `anysearch` | `enabled/api_key/base_url/timeout=30`（**故意不给 WebUI 编辑**，与 server/database 同类） |
| `ban` | `enabled` |
| `news` | `enabled/db_path/inject_enabled/inject_limit/inject_window_days/inject_header/default_ttl_days/tool_enabled/collector_enabled/collector_uids/collector_interval_seconds/collector_max_items_per_uid/collector_ttl_days`（采集器只在本文件配置） |
| `knowledge` | `enabled/embedding_model/embedding_api_key/embedding_base_url/rerank_model/rerank_api_key/rerank_base_url/top_k/top_n/chunk_size/...`（WebUI 有"知识库"页，路径/api_key 只读保护） |
| `persona_ab` | `enabled/sample_probability/cooldown_seconds/pending_timeout/...`（WebUI"人设评估"页，bot 白名单等） |
| `emotion` | `enabled=False/smart_update/force_update_interval=10/significance_threshold=5/favour_*/intimacy_*/analysis_timeout_sec/keyword_threshold=3/analysis_round_cooldown=2/min_interval_sec=180/max_concurrent=4/queue_*/burst_*(burst_model 默认 DeepSeek-V4-Flash, 示例 yaml 留空=不启用 burst)` |
| `tts` | `enabled=False/backend="http"/base_url/api_key/convert_to_mp3=true/queue_maxsize=16/timeout/tts_prompt_template/cmd_max_chars=30/cmd_cooldown=120/untagged_tts_prob=0.1/model/voice_id/speed/vol/pitch/sample_rate=32000/bitrate=128000/format="mp3"` |
| `music_knowledge: dict` | 无类型字典，不经 WebUI |
| 顶层标量 | `touch_replies`, `log_dir`, `data_dir`, `plugins_dir`, `context_summary_*` 系列, `group_recent_msgs_count`, `ignore_auto_reply`, `usage_excluded_models`, `external_service_groups`, `snitch_admin_group` |

> LLM 排除群与完全禁用群已移至外置 `group_control` 插件配置（`data/plugins_config/group_control.json`）；`GlobalConfig` / `/api/config` / 全局配置面板不再包含 `llm_excluded_groups`。宿主自 `0.2.0` 起提供同步群控策略钩子；`0.2.0` 自带的临时内置副本已在 `0.2.1` 移除，插件市场安装的 `group_control` 清单要求 `mohobot_version >=0.2.1`。

OOC 治理分两层: `reply.ooc_guard_enabled` 在发送口(含 TTS 文案)删除冷门文字系统乱码、丢弃内心独白段、整条回复级判定英文漂移(中文回复中的英文报错/代码/URL 引用放行, 用户明确要求外语/翻译时豁免); `strip_english_fillers` 清理句首英文填充词。命中记 `[ooc-guard]` 日志。LLM 语言约束(始终简体中文, 翻译请求放宽)由 `_persona_with_language` 拼在人设之后、环境信息之前。

`BotConfig`（`data/bots/{bot_id}/config.json`）：`bot_id / qq / nickname / persona_id / enabled / touch_replies / chat_model_override / vision_model_override / tts_enabled / tts_voice_id / command_prefix / keyword_replies`。旧 `persona` 仅作已有配置迁移输入，不再是页面中独立编辑的人设。

#### 人设库与解析

`PersonaService` 是应用共享实例，在 BotManager 旧目录迁移后、插件和网络启动前加载。预设库为 `data/personas/personas.json`，编号系统生成且不复用，名称与正文可编辑。首次将既有 bot 文本人设导入预设并绑定，修改前备份 bot 配置；同文复用、重复启动幂等。特殊 bot＋用户的源码硬编码规则已删除，不迁移为额外绑定。

私聊的 `session_index.json` 在 session 元数据中保存 `persona_id`；不存在覆盖则继承 bot 默认。解析顺序是 session → bot → 系统默认，群聊和 QQ空间仅解析 bot 默认。CRUD、引用检查和绑定写入经过同一个服务锁，使用中的预设禁止删除，正文不进入上下文。锁顺序为 service → context maintenance → chat → file_store 路径锁。上下文恢复与清理参与维护互斥，避免进行中的追加或压缩跨越目录替换；联合恢复按替换后的引用检查，库及目录失败时回滚，恢复的私聊 generation 重新生成。维护锁只覆盖短时存储操作，总结 LLM 请求仍在锁外。预设 JSON 损坏必须报错，不能静默重置；持久化采用临时文件替换，缓存只在写成功后发布。

主聊天捕获 session ID、不可复用的 generation、bot 配置与人设正文快照，三种回复路径及工具续轮共用本轮快照。上下文读取和写回显式指定捕获的 session；切换 active 不影响在途回复，删除或重建同名 session 后旧回复不落盘。清空消息不清人设引用，删除 session 才移除。

人设选项接口 `/api/personas/options` 只深拷贝已发布内存快照，无文件 I/O、无引用扫描、无服务锁等待；详情和编辑存在性检查使用 `get_persona()`。管理列表引用统计缓存 30 秒，首次通过一个线程批量只读扫描索引，不经会升级索引的 ContextManager getter。CRUD、bot 更新、绑定和 Web 会话删除/恢复/清理使缓存失效；删除和恢复校验必须 `force=True` 重扫，不能把缓存零计数当作删除授权。线程扫描取消时等待工作线程完成后释放维护屏障。管理页面复用一次列表返回值刷新下拉，并显示持久加载/错误/重试状态。

新增 `/persona` 为全局管理员命令，明确指定 `bot_id 用户QQ session_id`；支持 `list/sessions/set/get/clear`，群多 bot 去重，不隐式创建或切换目标会话。面板「人设管理」CRUD 和 bot 下拉共用服务；对话详情只读显示实际人设来源。所有引用在下一轮读取最新正文，在途请求不被编辑改变。具体用法见 `mohobot/interceptors/command_handler.py` 的 `_PERSONA_USAGE` 与 `/help` 输出。

**bot_id 与 QQ 分离**：`bot_id` 是自动编号内部标识（`bot_001`…，`next_bot_id` 取最大号 +1，零填充 3 位）；`qq=0` 表示未绑定；**QQ 唯一绑定**（`bind_qq` 会先从其他 bot 解绑）。新 QQ 连进来默认不分配 bot，需在面板创建/绑定。

### 5.2 加一个配置项的完整清单

以顶层标量（参照 `group_recent_msgs_count`）为例，**8 处**：

| # | 文件 | 改什么 |
|---|---|---|
| 1 | `mohobot/models/config.py` | dataclass 加字段：`group_recent_msgs_count: int = 10` |
| 2 | 同文件 `load()` | `group_recent_msgs_count=int(raw.get("group_recent_msgs_count", 10)),` |
| 3 | 同文件 `save()` | `"group_recent_msgs_count": self.group_recent_msgs_count,` |
| 4 | 同文件 `to_dict()` | 同上（与 `save()` 是两份重复字典，都要加） |
| 5 | `mohobot/web_panel/app.py` `PUT /api/config` | 顶层标量是**显式白名单**，必须把 key 加进那个 `for key in (...)` 元组 |
| 6 | `mohobot/web_panel/static/index.html` | `loadConfigPage()` 加 `formField(...)` 渲染；`saveGlobalConfig()` 加取值发送 |
| 7 | `config/global.example.yaml` | 加带注释的模板项（仅文档作用） |
| 8 | 热生效钩子（可选） | `update_config` 里 `cfg.save()` 之后调对应 `sync_config`/`set_*_config` |

**不同形态的差异**：

- **嵌套段字段**（如 `reply.stream`）：跳过第 5 步 —— `PUT /api/config` 对 `reply/ban/emotion/tts/interceptor/web_panel` 走通用 `hasattr` 循环。
- **`llm.*`**：不经 `/api/config`，走独立端点 `PUT /api/models`。
- **per-bot 字段**：改 `BotConfig` 的 dataclass / `load` / `to_dict`，页面在 `loadBotConfig()` / `saveBotConfig()`。配置写入经 `PersonaService.update_bot_config`，`persona_id` 需要有效预设，身份及旧内联 `persona` 不允许通过通用表单修改。
- **`server` / `database` / `log_dir` / `data_dir` / `plugins_dir` / `anysearch`**：故意不给 WebUI 编辑（服务端路径/密钥），`GET /api/config` 会 `pop("server")`。

### 5.3 环境变量

**没有通用的 env→config 合并**，全是在使用点读，且 **YAML 值优先**（`config_value or os.environ[...]`）。

| 变量 | 作用 |
|---|---|
| `MOHOBOT_CONFIG` | 指定 global.yaml 路径 |
| `MOHOBOT_LLM_API_KEY` | 回退 `llm.chat_api_key` |
| `MOHOBOT_VISION_API_KEY` | 回退 `llm.vision_api_key`（再回退 chat key） |
| `MOHOBOT_EMOTION_API_KEY` | 回退 `llm.emotion_api_key` |
| `MOHOBOT_TTS_API_KEY` | HTTP TTS 后端回退 `tts.api_key` |
| `MOHOBOT_MINIMAX_API_KEY` | MiniMax TTS 后端回退 `tts.api_key` |
| `MOHOBOT_WEB_PASSWORD` | **仅**在 `password_hash` 为空时初始化，随后哈希落盘 |
| `MOHOBOT_TEST_CONFIG` | 测试用 |

---

## 6. 插件开发

### 6.1 形态与加载

- **单文件插件**：`plugins/xxx.py` → 插件名 `xxx`。
- **目录插件**：默认入口 `plugins/xxx/main.py`；有清单时可指定相对于包根的入口（如 `src/worker.py`），内置插件名取清单 `name`。外置插件要求清单名与安装目录名一致；不一致时不执行入口，错误条目以安装目录名作为配置、重载与卸载的操作身份，列表错误说明同时给出目录与声明名。可选的 `_conf_schema.json` 放包根，加载失败时仍可读取合法 schema。外置插件另见[插件 API 与清单](PLUGIN-API.md)。
- 跳过规则：以 `_` 或 `.` 开头的目录、没有所选入口文件的目录。
  > 现状：`plugins/feed/` 是只剩 `__pycache__` 的空目录（已删插件的残留），加载器会静默跳过。
- 导入方式：入口以 `mohobot_plugin_{name}` 载入 `sys.modules`；类必须是该入口模块内定义的、字面名为 `Plugin` 的类。
- 目录插件的导入根是包根，即使入口在子目录，也可用根相对导入或现有的 `import xxx_core` 形式（wifepicker / relationship / qzone 都这样组织）。
- **热重载**：`reload_plugins()` 退役旧实例后重新扫描；`reload_plugin(name)` 只针对指定插件。冷启动和热重载都先注入，再运行 `on_startup`；成功的实例才开始接收事件和运行 tick。**没有文件监听 watchdog**，由面板操作触发。
- **子模块与导入跟踪**：`mohobot/plugins/imports.py` 按插件包根记录其导入的模块；卸载/重载时从 `sys.modules` 移除该插件自有模块（改 helper/core 子模块后重载即可生效），只共享同一根路径且仍被其它插件引用的模块，不全局清理无关依赖。
- **市场安装**：`data/plugins/` 中的外置插件优先于主仓库 `plugins/` 的同名内置副本。安装/更新/卸载由 `mohobot/plugin_market/` 的 journal 事务承载，未完成操作在插件发现前恢复，证据不可调和时拒绝加载并报错（面板映射 409）。索引格式、来源、信任边界与发布流程见[插件市场](PLUGIN-MARKET.md)。
- **市场生命周期**：先同时封闭旧代事件与 LLM 工具准入并排空调用，再运行关闭与任务收尾；候选启动钩子仍存活时保留归属并阻止回滚覆盖。候选工具在磁盘提交前只暂存并预留名称，提交后才与事件同步发布。卸载在退休完成后记录待删除配置/数据的最终身份；代码更新不回滚运行期配置，默认配置只在提交后补建缺失文件。
- **启停状态**：`data/plugins_state.json`，格式 `{plugin_name: {"enabled": bool}}`，缺省为启用。

### 6.2 钩子契约全表

| 钩子 | 签名 | 返回 | 派发点 |
|---|---|---|---|
| `on_message` | `async (self, bot_id, event, raw)` | `(handled: bool, reply: str\|list\|None)` | 拦截器链 |
| `on_message_observed` | `async (self, bot_id, event, raw)` | `(handled, reply)` | gate **之前**，所有消息 |
| `on_notice` | `async (self, bot_id, event, raw)` | 忽略 | notice 事件 |
| `on_meta` | `async (self, bot_id, event, raw)` | 忽略 | meta 事件 |
| `on_request` | `async (self, bot_id, event, raw)` | `bool`（True = 已接管） | 好友/入群申请 |
| `on_perception` | `async (self, bot_id, event, raw)` | `str`（多插件用 `\n` 拼） | 注入 LLM 请求，**不落盘** |
| `on_config_update` | `(self, config: dict) -> None` | 忽略 | 面板保存插件配置后 |
| `group_llm_excluded` | 同步 `(self, group_id: int) -> bool` | 是否跳过 LLM 聊天链（含 ping），命令/插件拦截器不受影响 | 拦截器链之后、LLM/ping 之前 |
| `group_disabled` | 同步 `(self, group_id: int) -> bool` | 是否在群内完全禁用 Bot | 入站归档后所有群事件入口、`_handle_message` 入口、WSServer 出站群发送前/实际 dispatch |
| `on_startup` | `(self)` 无参，sync/async 均可 | 忽略 | 插件加载完 |
| `on_shutdown` | `(self)` 无参，sync/async 均可 | 忽略 | 关闭时（逆序） |
| `on_tick` | `(self)` 无参，sync/async 均可 | 忽略 | 周期任务（需配合 `interval_sec`） |

`group_llm_excluded` / `group_disabled` 必须是同步函数（加载时校验），插件被禁用或未就绪时不生效；多个插件任意一个返回 `True` 即生效。`group_disabled` 命中后：群消息先归档到 history 再跳过全部下游（通知/申请/meta 同样跳过），WSServer 的群发送保护在入队、`dispatch_guard` 与实际 dispatch 前都会重查，返回 `blocked/group_disabled`（查询和私聊不拦）。外置 `group_control` 插件（插件市场安装）同时提供两项配置并每次读取最新 `plugin_config`，保存即热生效；宿主不内置该插件。

`handled=True` 的含义：**管线停止**，`response` 由框架发送（经 `_send_reply`，带长文本自动合并转发与工具泄漏防御）。插件自己发图就返回 `(True, None)`。

⚠️ **`on_config_update` 是同步调用的**（`plugin_system.py:531-536` 直接 `updater(merged)`，不 await）。写成 `async def` 会导致协程被丢弃、代码根本不执行。

**周期任务**：类上同时提供 `on_tick` 和 `interval_sec` 才会启动；`interval_sec` 可以是 `@property`，每轮重读（配置热生效）。任务以 `owner="plugins"` 注册进 supervisor。需要自己的后台任务时用注入的 supervisor：

```python
self._daily_task = self._task_supervisor.create_task(
    coro, name="my-task", owner="plugins"
) if self._task_supervisor else asyncio.create_task(coro)
```

### 6.3 类属性（框架读取）

| 属性 | 作用 |
|---|---|
| `global_triggers: set/list/tuple` | **只控制群内多 bot 去重**，不注册命令。精确匹配或「命令 + 空格 + 参数」。 |
| `no_prefix_triggers: set` | 无需 `/` 前缀的精确整词触发（在 `dispatch_observed` 内处理）。若同时也在 `global_triggers`，群内同样去重。 |
| `bind_bots: list[str]` | 限定只在指定 `bot_id` 上派发（插件仍加载、`on_tick` 仍跑）。 |
| `info: dict` | `/help` 与面板的描述元数据，如 `{"commands":[{"name","desc","usage","aliases","admin"}]}`。`usage` 单独一行显示，`aliases` 渲染为「别名：/a /b」，`admin` 显示徽标；描述里的 `(管理员)` 也会被识别并剥离。类 docstring 自动成为 `description`。 |
| `help_category` | 可选，`/help` 分类：`内置/会话/情感/封禁/工具/娱乐/管理`；不声明时按内置映射表兜底（未知插件归「工具」）。 |
| `interval_sec` | 配合 `on_tick`。 |

**群内多 bot 去重机制**：`message_handler._should_defer_global_command` 收集内置 `{"/help","/tts"}` + 所有插件的 `global_triggers` + 前缀集 `("/ban","/pass","/dec-")`，命中后调 `BotManager.claim_global_command(group_id, group_message_fingerprint(event))` 认领 —— 指纹由「发送者+时间+消息签名」组成，不含账号独有的 `message_id`，因此同一条物理消息经多个账号推送时得到**同一个 owner**，不会出现都回或都不回。认领结果在 TTL 内复用；owner 离线/被禁用/离开该群时按实时候选重选。只有具备发送能力（Event+API，或 Universal）的 bot 才进入候选，Event-only 连接不参与，避免选中后发送必然失败。

**@ 定向优先于抽签**：消息开头的 `at` 段点名任意具体 QQ（含未绑定到 Mohobot 的外部 bot/成员；`qq` 不是 `all`）时，只由该 QQ 对应的本框架 bot 执行指令；@ 多只则多只都执行；未被 @ 的 bot 静默；@ 外部 bot 时本框架全部跳过。开头 @ 外部 bot 时同样不抽签、不合并回复、观察钩子消费不生效。正文之后的 `at` 段视为指令参数（如 `/ban @某人`）。没有开头 @ 目标时，兼容旧的「@ 了已绑定 bot（任意位置）才定向」判断；没有任何具体 @ 目标（包含仅 @全体）时才走抽签。`qq=0`（未绑定）的 bot 不会被 `@0` 命中。

实现位置：`MessageHandler._leading_at_targets()`（开头具体 QQ 目标）、`_bot_qq_for_event()`（当前 bot QQ）、`_mention_restricts_command()`、`_try_merged_group_reply()`、`_should_defer_global_command()`；兼容判断仍用 `BotManager.bot_ids_for_qqs()`（QQ→bot_id，只认已绑定且在线的）与 `extract_at_targets()`（CQ/数组两种格式解析）。

**CQ 与数组消息**：框架路由、引用 ID、命令/封禁正文、ping、最近图片读取共用 `utils/cq_code.py` 的段视图。CQ 先识别控制段再单层解码实体；数组字段不重复解码，转义的 CQ 字样保持普通文本。引用 ID 支持 OneBot 负数，群引用触发仍只认当前 bot 在当前群登记过的发送 ID；不通过 `get_msg` 推测门控归属。`build_cq_code()` 对普通文本只转义 CQ 保留字符（`&`、`[`、`]`），并且只输出 int64 范围内的规范十进制 reply id（前导零会去除，`-0` 规范为 `0`）；布尔值、浮点数、对象、空值、非数字字符串及越界 ID 的 reply 段会被跳过。图片归一化/私聊限流只修改请求内事件与段副本，不覆盖调用方事件或原始 history。插件自己的私有解析器仍须自行兼容两种协议表示。

**发送 ID 保留边界（#137）**：`services/sent_messages.py` 的 `SentMessageStore` 由同一 bot 的 Event/API peer 共享。使用 monotonic 时钟，最后一次登记后最长保留 7 天；每 `(chat_type, chat_id)` 最多 2,048 个唯一 ID、共享总计 32,768 个，超限按最后登记顺序提前淘汰。重复登记刷新时间和顺序，查询不续期；惰性删除过期 ID 与空会话桶，不逐消息扫描全表。Event/API 单侧断线或角色替换时沿用仍存活 peer 的整个存储对象；全部断开或 Universal 全量重新注册后新建窗口（与旧集合的生命周期一致）。过期/淘汰的旧引用不再单独触发群回复，但命令、`ping`、明确 @ 的现有路径不变；不使用 `get_msg` 补猜归属。容量和 TTL 是集中常量，暂不新增配置界面。

**感知群名缓存（#137）**：`plugins/perception/main.py` 的缓存归属于插件实例，成功 600 秒、失败/空名/异常 60 秒，共用 4,096 项 LRU 容量。TTL 从请求完成起算，用 monotonic 时钟；命中更新 LRU 顺序而不续期，请求键到期即删，冷键最多每 60 秒在访问时扫描清理一次。`enable_platform` 切换或插件关闭会清空缓存并切换代次；重载失败后恢复同一旧实例时，启动钩子以新缓存代次重新激活，退役前的在途响应仍不能回填。没有后台清理任务；空闲时可暂留不超过容量的过期条目，实例销毁后释放。

**主动聊天状态（#137）**：插件独立 `state.sqlite3` 按 bot/用户事务读写，修订号拒绝陈旧任务覆盖；同一会话的变更和所有权读取共用顺序锁，生成后/发送前等待此前来信提交，避免线程逆序及 WAL 旧快照误发；不同会话的读取保持独立。配置变更使旧生成作废，仍被允许的用户按新配置重排；排除名单在目标行事务内重验，为其他用户改名单不会吞掉本用户的登记/排期，全局启停仍使旧任务失效。旧 JSON 只读导入一次，失败回滚并保留原文件；框架重试启动已关闭的插件时重建状态库。线程工作在插件关闭时排空。兼容与备份边界见[主动聊天说明](../plugins/proactive_chat/README.md#旧状态兼容与备份)。离线基准 `scripts/benchmark_issue137.py` 默认比较固定旧引擎与当前实现的 1k/5k/10k 会话、8 并发持久化；输出延迟、事件循环心跳与进程 I/O，初始化/导入不在计时窗口，不能视作生产吞吐或物理磁盘指标。

**`/help` 与 `/status` 卡片**：`/help` 由 `command_handler._build_help_sections` 按固定分类聚会，`_build_help_pages` 处理权限折叠与每页 30 条拆分；渲染在 `mohobot/utils/image_card.py`，按字体实际宽度换行/截断，不在命令或括号中间硬切。`/status` 是目录插件 `plugins/status/`，数据采集在 `main.py`，排版在 `mohobot/utils/status_card.py`。两者共用 `mohobot/utils/contact_info.py` 解析联系方式；`/help` 通过 `plugin_system.get_plugin_config("status")` 读取同一份配置，插件未加载时回退默认值。`status.admin_qqs` 只用于卡片展示「联系管理员」，命令权限始终由全局 `admins` 决定；`community_group`/`help_url` 由两卡共用。`/status` 内存条用 `free/buffers/cached` 做版本无关分解（应用 + 缓存 + 空闲 == 总量），`available` 单列展示，不参与堆叠加法。修改卡片布局时优先调渲染模块并补 `tests/test_status_help_redesign.py` 的边界断言。

### 6.4 注入 API

必须在 `Plugin` 类上定义 **`@classmethod`**（框架查的是 `inst.__class__`，且只传一个位置参数）：

```python
@classmethod
def inject_ws_server(cls, ws_server) -> None: ...
@classmethod
def inject_bot_manager(cls, bot_manager) -> None: ...
@classmethod
def inject_data_dir(cls, data_dir) -> None: ...          # 总是调用
@classmethod
def inject_anysearch_client(cls, client) -> None: ...     # 配了 anysearch 才调
@classmethod
def inject_llm_service(cls, llm_service) -> None: ...
@classmethod
def inject_task_supervisor(cls, supervisor) -> None: ...
@classmethod
def inject_song_matcher(cls, matcher) -> None: ...
@classmethod
def inject_admin_ids(cls, admin_ids) -> None: ...          # list[str]，注意是字符串
```

**插件配置**注入方式不同：schema 有默认值时框架用 `object.__setattr__` 设实例属性 **`plugin_config`**（不是 `self.config`，也没有 `get_config()`）。

### 6.5 `_conf_schema.json`

放在**插件目录**下。⚠️ **单文件插件拿不到自己的 schema** —— schema 路径取 `entry_path.parent`，对单文件插件就是 `plugins/` 本身（所有单文件插件会共用 `plugins/_conf_schema.json`）。**要 per-plugin 配置就必须用目录形态。**

字段 spec：

```json
{
  "my_int": {
    "type": "int",                       // string|text|int|float|bool|list|object
    "default": 20,
    "description": "面板标签",
    "hint": "面板灰字说明",
    "slider": {"min": 1, "max": 100, "step": 1},   // 仅 UI
    "options": ["a", "b"],                          // 仅 UI（字符串枚举）
    "invisible": true                               // 仅 UI（隐藏）
  },
  "my_obj": {
    "type": "object",
    "items": { "child": {"type": "bool", "default": true} }   // object 走嵌套
  }
}
```

加载器行为：`object` 递归 `items`；`list → []`；`bool → False`；`int → 0`；`float → 0.0`；**其余（含 `text`）→ `""`**（除非给了 `default`）。读取配置时组合 schema 默认值与存档的有效视图；保存时按 schema 强转提交字段（`list` 接受 JSON 数组或逗号分隔字符串；`bool` 接受 `"true"/"1"/"yes"/"on"`），把补丁深合并进最新的 `data/plugins_config/{name}.json`，保留未提交字段与插件私有值。首次激活可写入默认配置。

面板递归检查 object 的可编辑后代：空 `items`、全部 `invisible` 或仅含这些嵌套分组时显示只读说明，不生成控件，也不提交空对象。混合分组只提交实际修改的可见叶子；保存或无改动反馈列出未提交的只读分组路径，原存档保持不变。提示不展示隐藏字段名或值；标签、说明、路径与控件值按 HTML 上下文转义，反馈使用 `textContent`。`invisible` 仅控制表单可见性，不构成配置 API 的秘密掩码。

### 6.6 发消息 / 调 OneBot

```python
# 通用出口：任何 OneBot action
resp = await ws.send_to_bot(bot_id, "get_group_info", {"group_id": gid},
                            wait_response=True, timeout=5.0)   # 返回 {"status":"ok","retcode":0,"data":{...}}

await ws.send_group_msg(bot_id, group_id, "文本或段列表")
await ws.send_private_msg(bot_id, user_id, "…")
await ws.send_image(bot_id, chat_type, chat_id, img_path)   # 内部转 base64://，NapCat 无需读本地路径
await ws.send_group_forward_msg(bot_id, group_id, nodes)
```

两种产出方式：**返回** `(True, "文本")` 让管线发（推荐，长文本自动合并转发）；或**自己发**（发图、延迟、主动推送）。

### 6.7 完整插件模板

```
plugins/myplugin/
├── main.py
├── _conf_schema.json          # 可选；目录形态才有意义
└── myplugin_core/__init__.py  # 可选子模块（main.py 里 sys.path 已含插件目录）
```

```python
"""一句话摘要（面板显示）。"""

from __future__ import annotations

import sys, os
from pathlib import Path
from typing import Any

from loguru import logger

_PLUGIN_DIR = os.path.dirname(os.path.abspath(__file__))
if _PLUGIN_DIR not in sys.path:
    sys.path.insert(0, _PLUGIN_DIR)
# from myplugin_core.core import do_something


class Plugin:
    """类 docstring → 面板/help 描述。"""

    # ── 框架读取的类属性 ──
    global_triggers = {"/mycmd"}          # 群内多 bot 去重（不注册命令）
    # no_prefix_triggers = {"mykeyword"}
    # bind_bots = ["bot_001"]
    # interval_sec = 60                   # 配合 on_tick

    info = {"commands": [
        {"name": "mycmd", "desc": "做某事（/mycmd <参数>）"},
        {"name": "myadmin", "desc": "管理员命令", "admin": True},
    ]}

    # ── 注入（必须 classmethod）──
    _ws_server = None
    _data_dir = "./data"
    _admin_ids: list[str] = []
    _task_supervisor = None

    @classmethod
    def inject_ws_server(cls, ws_server) -> None:
        cls._ws_server = ws_server

    @classmethod
    def inject_data_dir(cls, data_dir: str) -> None:
        cls._data_dir = data_dir

    @classmethod
    def inject_admin_ids(cls, admin_ids) -> None:
        cls._admin_ids = [str(a) for a in (admin_ids or [])]

    @classmethod
    def inject_task_supervisor(cls, supervisor) -> None:
        cls._task_supervisor = supervisor

    # ── 配置：schema 有默认值时框架注入 plugin_config ──
    _DEFAULTS = {"enabled": True, "limit": 1}

    def __init__(self):
        self.plugin_config: dict = dict(self._DEFAULTS)

    def _cfg(self, key: str, default):
        value = (getattr(self, "plugin_config", None) or {}).get(key, default)
        return value if value not in (None, "") else default

    def _is_admin(self, event) -> bool:
        return str(getattr(event, "user_id", "") or "") in set(self._admin_ids)

    @staticmethod
    def _text(event) -> str:
        msg = getattr(event, "message", "")
        if isinstance(msg, str):
            return msg.strip()
        return "".join(
            seg.get("data", {}).get("text", "")
            for seg in (msg or []) if isinstance(seg, dict) and seg.get("type") == "text"
        ).strip()

    # ── 钩子 ──

    async def on_message(self, bot_id: str, event: Any, raw_event: dict[str, Any]):
        """/ 前缀命令。返回 (True, 回复) 即终止管线。"""
        text = self._text(event)
        if not (text == "/mycmd" or text.startswith("/mycmd ")):
            return (False, None)
        if text.startswith("/myadmin") and not self._is_admin(event):
            return (True, "❌ 你没有权限。")
        return (True, f"echo: {text[len('/mycmd'):].strip()}")

    async def on_message_observed(self, bot_id, event, raw):
        """每条消息（含未 @bot 的群消息）在 gate 前调用。
        不要消费无关消息 —— 一律 return (False, None) 放行。"""
        return (False, None)

    async def on_notice(self, bot_id, event, raw) -> None: return None
    async def on_meta(self, bot_id, event, raw) -> None: return None
    async def on_request(self, bot_id, event, raw) -> bool: return False
    async def on_perception(self, bot_id, event, raw) -> str: return ""

    def on_config_update(self, config: dict) -> None:      # 同步！不要写 async
        self.plugin_config = config or {}

    async def on_shutdown(self) -> None:
        pass      # 释放资源写这里
```

### 6.8 插件侧边习惯

- **管理员判定**：`str(event.user_id) in set(self._admin_ids)`（无框架 helper）。
- **插件私有数据**：`data/plugins_data/{name}/…`，用 `file_store.json_update`。
- **异常是被吞掉的**：每个插件单独 `try/except` 并 log，一个插件抛错不影响其他插件 —— 所以出错只会看到日志，不会看到崩溃。

---

## 7. LLM 服务

### 7.1 客户端与模型

chat / vision / emotion 各自解析 API key 与 base URL；key 回退链是 `yaml → env → chat key`。client 按 `(api_key, base_url)` identity 复用，因此只有 key 和端点都相同才共用实例。

`chat_model` 可被 `BotConfig.chat_model_override` 覆盖。图片识别由 `llm.vision_mode` 控制：`describe`（默认）先调用视觉模型转成文本；`direct` 将图片多模态内容直接发给主模型，失败可回退 `describe`。

`max_tokens` 会被 `min(cfg, 131072)` 夹紧（过大的值在某些网关返回空流）。

### 7.2 工具调用

内置工具三个（`llm_service.__init__` 里硬编码 schema）：

| 工具 | 状态 |
|---|---|
| `get_current_time` | 正常（UTC+8 格式化） |
| `get_group_member_info` | 保留兼容执行分支，但从提供给模型的 schema 中过滤，不会广告 |
| `anysearch_search` | 正常；未配 key 时从 schema 列表里**移除** |

插件工具经 `mohobot/services/llm_tools.py` 的**进程内 `registry`** 注册：

```python
from mohobot.services.llm_tools import LLMTool, registry, tool_schema

registry.register(LLMTool(
    tool_schema("song_search", "描述", {"query": {"type": "string"}}, ["query"]),
    song_search,          # sync/async 均可，参数按 schema 关键字传入
))
```

`registry` 的填充有两条路：

1. `llm_tools.py` import 时 `load_plugin_tools()` 主动 import `plugins.song_tools` / `plugins.snitch`（模块级 `_register()`）。
2. 核心服务工具由装配方注册：`main.py` 在 `KnowledgeService.startup()` 成功后调 `knowledge.tools.register_knowledge_tools(service)`（失败/禁用时 `unregister_knowledge_tools()` 摘除）。

`_current_tools_schemas()` 每次调用重读 registry（热重载插件工具可见）。

**执行路由**：`_execute_tool` 优先匹配内置工具，其后对任意名称查询 `registry` 并执行；任意注册工具名都可用，不限 `song_` 前缀。内置保留名优先；registry 可用于注册/注销模块工具。

工具循环上限 4 轮（`max_tool_rounds`），最后一轮不再提供工具以逼出文本；若仍空则非流式重试一次。

### 7.3 流式与降级

`chat_stream` 是 async generator，yield `(chunk, is_final)`。

- 首次调用 `stream=True, stream_options={"include_usage": True}`，`tool_choice="auto"`。
- 无重试：初始调用异常直接 `[LLM 调用失败: ...]`（`chat()` 同样，返回错误串作为回复内容）。
- 工具后续流没产出内容 → 非流式重试一次；仍空 → `[工具调用完成，但模型未返回文本]`。
- 识图两种模式（`llm.vision_mode`）：`describe`（默认）先调视觉模型转述成文本再交主模型；`direct` 把 `image_url` 多模态直发主模型，省一次调用，失败（如主模型不支持图片）自动回退 `describe` 重试一次。两种模式都只处理消息里的首张图片，且 `direct` 只影响本次请求、不写入上下文。
- 视觉 `describe_image*` 失败降级为空串。
- `analyze_emotion` 失败返回 `None`；`EmotionExpert` 外面有超时 + 重试 + **连续 3 次失败熔断**。

### 7.4 用量 `UsageRecorder`

流水文件 `data/stats/llm_usage.jsonl`，一行一次请求：

```json
{"time":…, "request_id":…, "bot_id":…, "module":"chat|summary|emotion|vision|tts",
 "kind":"chat|stream|tool_follow_up|vision|summary|emotion|tts",
 "provider":"openai-compatible", "model":…, "chat_type":…, "chat_id":…, "user_id":…,
 "prompt_tokens":…, "completion_tokens":…, "total_tokens":…, "cached_tokens":…, "chars":…}
```

- `chars` 是 TTS 计费字符（此时 token 字段全 0）。
- 缓存命中：优先 OpenAI `prompt_tokens_details.cached_tokens`，否则 DeepSeek `prompt_cache_hit_tokens`。
- **没有金额成本模型**，只有 token / 字符计数。
- 聚合接口：`get_session_usage_stats`（按会话）、`get_user_usage_stats`（按用户）、`get_module_usage_stats`（按 bot×module）、`get_usage_stats`（全局）。区间语法 `today|7d|30d|Nd|Nh`（`\d{1,4}[dh]`）。JSONL 读取按文件 offset 增量解析新增行；文件截断时重置并重读。聚合结果短缓存 15 秒。
- `UsageRecorder.health_snapshot()` 提供本进程成功/失败/连续失败次数、最近成功/失败 Unix 时间及异常类型；`idle` 表示尚无完成的记录尝试，`degraded` 表示最近记录失败，下一次成功转为 `ok` 并保留累计失败。`usage=None` 且无字符用量不计数；取消向上传播。故障仍不阻断聊天与上下文/SQL/情感回写。
- 首次故障立即 WARNING，同一故障期每 30 秒至多再告警一次；恢复时 INFO 一次。健康与告警不包含原始异常字符串、请求正文或完整 usage payload。
- 装配入口把 LLM/TTS 共用的记录器注入面板；已认证的 `/api/health`、`/api/dashboard`、三个 `/api/usage/*` 视图增加 `usage_health`，在返回聚合结果后即时读取，不进入 15 秒统计缓存。未注入时 `status=not_configured`；健康接口原有顶层 `status/time` 保持兼容。总览与用量页展示故障、累计失败和恢复提示；故障期统计可能缺失，计数只覆盖本进程，不能解释为零消耗。

### 7.5 总结压缩接口

`LLMService.summarize_context(entries) -> str | None`：prompt 要求「2-4 句全局概要 + 最多 5 条重点轮次浓缩，≤800 字，不要 markdown」；失败返回 `None`，由调用方决定降级（见 4.3）。

### 7.6 行为日志前缀约定

行为追溯日志统一为 `[前缀] key=value ...` 单行格式，字段顺序固定，可直接
`grep '\[tool\]'`。正文/参数只留约 120 字预览，完整内容以 history 为准。

| 前缀 | 位置 | 内容 |
|---|---|---|
| `[tool]` | `LLMService._execute_tool` | `bot/chat/call/args/结果规模/耗时`；参数非法、未知工具、工具异常都落日志 |
| `[inject]` | `main._make_song_annotator` | `bot/chat/song/singer/conf/chars/lyric_lines`（不记正文） |
| `[llm]` | `LLMService.chat_stream` | `bot/chat/model/msgs/stream/temp/tools`；初始请求与 `[llm]` 日志共用一次 schema 快照；工具跟进轮按轮重算 |
| `[reply]` | `MessageHandler` 发送口 | `bot/chat/segments/chars/text`（正文 120 字预览） |

- `chat` 统一为 `group:<群号>` / `private:<QQ号>`，无事件时为 `?`。
  `_tool_call_context()` 的返回 dict 没有 `event` 键，`[tool]` 的会话标识由其中的
  `chat_type`/`chat_id` 构造。
- 模型/知识库可控字段（工具名、参数预览、歌名、歌手、回复正文）一律用 `!r`
  转义，防止换行伪造出额外的日志行。
- `[reply]` 当前覆盖 handler 的 LLM 发送口：流式分段、非流式分段、单条发送、
  主动消息 `send_proactive_reply`；LLM 诊断文案带 `(diagnostic)` 标记，主动消息带
  `(proactive)`。**不覆盖**：A/B 评估 `PersonaABService.run` 的发送、内置命令 /
  PONG / 关键词等非 LLM 回复（这些走 `_send_reply`，不是模型输出）。
- 日志模板末尾必须自带 `\n`：loguru 对 callable 格式按原样输出，不自动补换行，
  否则所有记录会粘连（见 `mohobot/utils/logger.py`）。

---

## 8. 各子系统速查

### 8.1 `TaskSupervisor` —— 所有后台任务的注册处

```python
supervisor.create_task(coro, name="xxx", owner="group")   # 受监管
await supervisor.cancel_owner("group")
await supervisor.shutdown()
```

- `owning` 分组便于按模块取消（现有 owner：`application` / `web-panel` / `context-sweep` / `plugins` / `events` / `emotion` / `tts`）。
- 关闭中再 `create_task` 会抛 `TaskSupervisorClosed`（WS 派发处专门捕获）。
- 组件持有 supervisor 时惯用 `supervisor.create_task(...) if supervisor else asyncio.create_task(...)`。

### 8.2 出站队列 `services/outbound.py`

- 每个 bot 一条 `PriorityQueue` + 一个 worker，**串行发送**并强制最小间隔（`server.outbound_interval`，默认 0.5s）。
- 两个优先级：`CONTROL_PRIORITY=0`（**内联执行**，绕过队列与限速）、`MESSAGE_PRIORITY=10`。
- 队列满 → 立刻 `OutboundQueueFullError`（快速失败）。`server.outbound_enqueue_timeout` **已废弃**：不再有"等待入队"阶段，该值不影响行为。
- **新消息一律走 `WSServer.send_group_msg/send_private_msg/send_image`**，这样才有限速 + `message_id` 追踪（引用回复识别依赖 `_pending_sent` 的 echo 记录）。

### 8.3 情感系统 `emotion/`

- 存储 `data/emotion/{bot_id}/{user_states,memory}.json`，内存缓存 + dirty 集，`emotion-autosave` 每 60 秒落盘。
- 模型：`favor(-100..100)` / `intimacy(0..100)` / 8 维情绪 / 交互统计 / 关系阶段。
- 阶段：正向 `INITIAL→DEEPENING→COMMITMENT→SYMBIOSIS`，负向 `COLD/DISLIKE/HOSTILE`；用**滞回**切换（上阈值 vs 阈值-5）防抖。
- 每轮 `schedule_turn` 起一个 `emotion-turn` 任务（fire-and-forget），`SmartUpdateManager.should_update` 决定是否真的调 LLM（情绪跨度 ≥8 / 关键词强度 / 陈旧 / 强制间隔 / 久别 7 天）。
- 命令：`好感度` `关系阶段` `好感排行 [N]` `负好感排行 [N]`；管理员 `设置好感/设置亲密/设置态度/重置好感/查看好感/情感重置`。
- 注入：`build_context_block` 作为临时 `system` 块（不落盘）。LLM 分析失败降级为 `_smart_fallback`。
- 情感配置保存后会同步到已装配的 `EmotionManager`：`enabled`、`min_interval_sec`、`analysis_round_cooldown` 等新配置值即时读取；但若启动时 `emotion.enabled=false` 导致 manager 未装配，之后开启不会创建实例，需重启/重新装配。`max_concurrent` 对应的信号量容量构造时固定，修改需重启。

### 8.4 TTS `services/tts.py`

- 默认后端为自建 HTTP（`POST {base_url}/tts`，Bearer 鉴权，返回 WAV；可用 ffmpeg 转 MP3），MiniMax `t2a_v2` 是可选的兼容后端。`TTSConfig.enabled` 默认 `false`；服务只在启用且有 `base_url` 时于启动装配，Bot 还需启用 `tts_enabled`。
- 两条通路：LLM 回复标注自动朗读、`/tts <文本>` 指令。无标注时按 `tts.untagged_tts_prob`（默认 0.1，0=关闭）概率朗读展示文本；标注朗读文本会合并**全部**标注，按出现顺序以换行分隔。
- 全局 FIFO 单飞行队列（`queue_maxsize` 默认 16），**队列满丢最新**。面板保存后除队列容量外配置即时热同步，包含 enabled 与后端切换；队列容量构造时固定，需重启。
- `http` 后端密钥回退 `MOHOBOT_TTS_API_KEY`，MiniMax 后端回退 `MOHOBOT_MINIMAX_API_KEY`；两者共用 `tts.api_key` 配置字段。失败时 LLM 来源静默（文本已发），指令来源返回错误提示。

### 8.5 封禁 `ban/`

- 四个 JSON：`ban_list`（会话封）/ `banall_list`（全局封）/ `pass_list`（会话解禁）/ `passall_list`（全局解禁）。
- `session_key` = `group:{群号}` 或 `private:{QQ号}`。
- **优先级：会话解禁 > 会话封禁 > 全局解禁 > 全局封禁**。
- 语义是「bot 静默忽略被禁用户的消息」，不是 QQ 群管理封禁。
- 时间格式 `1d2h30m10s` 可组合，不带时间 = 永久。
- 拦截器**排在链首**，被禁用户的一切消息静默丢弃（`return (True, None)`）。
- 存储有 60 秒进程内缓存 + 一把全局锁串行化读写。

### 8.6 歌曲知识 `music_knowledge/`

- SQLite 事实库默认位于 `<data_dir>/song_knowledge/knowledge_db.db`：启动匹配器、事实查询和手动/定时同步共用解析后的绝对路径；显式配置 `music_knowledge.song_database.db_folder/db_file` 时按配置使用，不自动移动旧库。`songs` 宽表保存合并后的字段（`name/safe_name/uploader/singers/lyricist/composer/arranger/mixer/tuner/mastering/pv/illustrator/year/introduction/lyrics`，另有 `aliases/bvid/lang/normalized_name/primary_source/updated_at`）；`song_sources` 存每个来源的原始记录（溯源、内容哈希、未对齐原因）；`sync_state` 存各来源断点与游标。
- **匹配（保守优先）**：`《歌名》` → 裸歌名（长度 ≥3 且含语境词，含"库里只有《X(歌手)》而用户只说《X》"的核名）→ 歌词片段（10 字精确滑窗）→ 模糊层（歌名 Damerau 距离 ≤1 且唯一；歌词 6-gram 倒排，长歌词 `cov≥0.3 且 hits≥4`、短歌词 `cov≥0.4 且 hits≥5`）。模糊命中带 `confidence`，低于 `min_confidence` 或候选歧义时不注入。
- **注入预算**：命中后 `build_annotation(max_chars=…)` 生成 `【歌曲信息】…`；`injection.max_chars > 0` 时只给「介绍摘要 + 歌词命中处前后 N 行」，并提示可用 `song_get_lyrics` 取全文；`max_chars=0` 保留旧的完整歌词行为。注解**只拼进本轮主系统提示，不写 context**。
- **多来源同步**（`sources/` + `merge.py` + `sync.py`）：
  - `vcpedia`：包装现有 Anubis PoW 客户端与 wikitext 解析（洛天依曲最全）。
  - `vocawiki`：MediaWiki API + wikitext（Songbox/LyricsKai/Introduction），接口最稳；中文覆盖薄（洛天依 59、乐正绫 3、言和 7），但可补 BV 号与词曲编。
  - `moegirl`：适配器按当前接口实现解析分类与歌词，并使用来源配置的 UA 和请求间隔；外部站点接口与限流策略可能变化，具体行为以适配器和当前响应为准。
  - 字段优先级：歌词/演唱/歌名 `vcpedia > vocawiki > moegirl`；词曲编混调/PV/曲绘/简介/年份 `moegirl > vocawiki > vcpedia`。非空值不被空值覆盖；来源冲突写入 `song_sources`，不静默丢弃。
  - 身份对齐：BV 号优先，其次按归一化名、演唱集合、年份与 P 主等元数据打分；同名但演唱信息冲突时避免直接合并。具体判据见 `mohobot/music_knowledge/merge.py`，不要依赖一次性数据规模统计。
  - 模式：`new_only`（只抓新歌）/ `fill_missing`（默认，补残缺字段）/ `full_refresh`（全量重抓）。断点写在 `sync_state`，进程重启可续跑；单来源连续失败达 `max_fail` 熔断，不影响其它来源。
  - 入口：`/sync-songs [new|fill|refresh|status|来源名]`（管理员，支持定时）、`python scripts/sync_songs.py [--status]`。定时由 `song_sync` 插件 `on_tick` 驱动，开关在 `music_knowledge.sync.enabled`。
  - 库为 **WAL + busy_timeout=10s**，同步写库时匹配器仍可读；同步与匹配器共用 `pool.py` 的 engine，不再开第二套连接池。
- **索引缓存与后台构建**（`index_cache.py` + `matcher.py`）：
  - 歌词 6-gram 倒排按**紧凑扁平格式**落盘（`data/cache/song_index/<指纹>.bin`，默认 `keep=2`）：头部 magic/version/header_json + body 的 doc_uuid/doc_name/归一化歌词/原始歌词/`doc_len`/`grams_blob`/`gram_off`/`post_ptr`/`post_doc`，body sha256 校验、临时文件 + `os.replace` 原子写入、`.lock` 防多进程并发写。原始歌词单独存一份，保证 `_find_by_lyrics` 的精确子串行为与直接构建一致（该路径只去空白、不去标点）。
  - 指纹 = 主库与 `-wal` 的 `mtime_ns/size` + 格式/归一化/gram/`fuzzy` 版本（sha256 前 16 位）。只改 `-wal` 也会失效；改序列化或归一化规则必须递增 `INDEX_FORMAT_VERSION` / `NORMALIZE_VERSION`。
  - 启动时命中缓存 → 同步加载并安装快照；未命中 → **立即返回**，后台线程构建。未就绪期间 `match()` 返回 `None`（歌曲识别降级为空），`_find_by_lyrics()` **不会**触发同步重建。构建完成后先写缓存、再在锁内原子替换快照；旧快照仍可被在途查询安全读取。
  - `build.mode` 支持 `thread`、`subprocess`、`sync`；应用装配显式传入配置时默认使用 `thread`，未传 build 配置的兼容调用退回 `sync`。后台线程构建通过 `gc_control` 暂停/恢复循环 GC，按 `build.yield_every`（默认 500）让出执行并以进度回调记录构建进度；子进程模式写缓存后由主进程加载，失败时回退线程构建。关闭缓存或选择同步模式会走同步构建路径。`song_sync` 完成后调用 `request_rebuild(reason="song_sync")`。
  - 加载紧凑索引时按小样本 benchmark 在两种等价的倒排布局间选择：`dict[str, memoryview]`（查询 O(1)、加载要逐 gram 插入）或有序 `grams_blob` + 二分（加载近零成本、内存更低）。选择结果与耗时见 `LyricGramIndex.last_load_stats` / 启动日志。
  - 配置：`music_knowledge.index_cache {enabled, dir, keep}` 与 `music_knowledge.build {mode, yield_every}`；缓存默认 `./data/cache/song_index`（备份默认跳过该子目录，恢复时保留现有缓存），整目录删除等同强制重建。
  - 一致性/生命周期：匹配器持有绑定本次数据库的 session factory 租约，全局池切换路径后，读行、详情查询与指纹仍指向同一物理库。切库/关闭全局池时旧 engine 延后到最后一个 owner 和在途会话退出才释放；匹配器关闭后不再准入新查询，构建排空超时仍保留原租约。读行前后各取一次 DB 指纹，不一致不写缓存（避免旧行配新指纹被长期命中）；后台构建线程支持 `close()` 取消并在 `shutdown()` 调用，失败自动退避重试一次；匹配缓存只接受当前快照的结果。
- 许可：VCPedia / voca.wiki 为 CC BY-NC-SA 4.0，萌娘百科为 CC BY-NC-SA 3.0 CN；适配器把来源与协议写进 `song_sources.license`，本库为本地非商业自用。

### 8.7 知识库 `knowledge/`（虚拟歌手 RAG）

- 数据：知识源 `data/knowledge_db/`（markdown 条目 + `index.json`，不入 git）；派生向量索引 `data/knowledge_index/knowledge.db`（可整目录删除重建）。
- 切块（`chunker.py`）：md 按二级标题切（超长按空行再切）、`index.json` 的 singers/songs/producers 逐条成卡（同时是别名来源）、README 跳过。**嵌入输入是「标题\n正文」**（标题不含在正文里）。
- 检索（`service.py`）：query 嵌入 → numpy 余弦 top_k → 配置了 `rerank_model` 时 POST `/rerank`（硅基流动格式，非 OpenAI 标准）→ 截断 top_n。rerank 失败自动回退 embedding 排序。
- 增量：`files` 表记录 (mtime,size)，文件变化整文件重嵌，消失即清理；embedding 模型或端点身份变更 → 强制全量重嵌。网络嵌入完成后，以单个短事务发布本轮全部文件、删除项与模型/指纹；失败整轮回滚，取消等待提交线程结束后才释放重建锁与 provider 租约。旧索引缺少 `embedding_generation_protocol=atomic-v1` 时首次完整重嵌，修复旧逐文件提交可能遗留的混合向量。
- 工具：`knowledge_search`（语义）/ `knowledge_lookup`（名称+别名精确查档案，支持「洛神」「404」等）。未就绪/失败返回错误 JSON，不影响主聊天路径。
- 密钥回退：`embedding_api_key` → `MOHOBOT_EMBEDDING_API_KEY` → chat key；`rerank_api_key` → `MOHOBOT_RERANK_API_KEY` → embedding key。
- 生命周期：`knowledge.enabled` **启动时读取**；初始化失败降级（工具摘除，正常聊天不受影响）；启动后台增量索引（owner=`knowledge`）；其余字段 WebUI 热同步，embedding 模型变更自动重建。面板「知识库」页：状态/强制重建/测试检索。
- 与歌曲知识（8.6）**互补并存**：那个是确定性匹配自动注入，这个是模型自主调用的语义检索。

### 8.8 AnySearch

Anysearch MCP JSON-RPC over httpx。`safe_search()` 失败返回 `""`（不阻塞回复）。只在 `anysearch.enabled` + `api_key` 都满足时构造并注入插件；未配置时 `anysearch_search` 工具 schema 被摘掉。

### 8.9 图片缓存 `image_cache.py`

- 300 MB LRU 上限，按 `cached_at` 淘汰最旧；`data/cache/image_cache_map.json` 存 `{url: {path, phash, description, cached_at, size}}`。
- **phash 去重**：Hamming 距离 < 5 视为同一张图，复用描述。
- `get_or_describe(url, vision_callback)` → `(local_path, description)`，同 URL **单飞行**（`_in_flight` Future + `asyncio.shield`），并发请求只调一次 VLM。
- **空描述不入缓存**（注释明确：临时失败不能被永久掩盖）。
- `peek_description(url)` 只读不下载不识别（占位符 `[图片]` / `[图片下载失败]` 返回 `None`）。

---

## 9. 两个 WebUI

### 9.1 主面板 `mohobot/web_panel/app.py`

- 单文件 FastAPI，全部路由是 `_setup_routes()` 里的闭包；前端是单文件 `static/index.html`。
- **认证**：PBKDF2-HMAC-SHA256（100000 轮，格式 `pbkdf2_sha256$salt$hex`）+ **Bearer token**（32 字节 hex，1 小时 TTL，进程内存）。**不用 cookie**。前端存 `localStorage['mohobot_token']`。登录防爆破（与 review/ 同款）：处理全局串行化（`_login_lock`）+ 每次尝试无条件 0.5s 硬延迟（耗时恒定防计时侧信道），失败写 loguru WARNING（用户名不存在/密码错误分列），成功写 INFO。
- 无默认密码：`__init__` 找不到 hash 也没有 `MOHOBOT_WEB_PASSWORD` 就 `raise ValueError`。
- **改密下限**：主面板 `PUT /api/settings/password` 拒绝少于 6 个 Unicode code point 的新密码，并拒绝包含无法编码为 UTF-8 的未配对代理项；前端按 Unicode code point（`Array.from(...).length`）执行同一长度提示，后端仍是最终约束。
- SSE 日志流：因为 `EventSource` 不能带 header，先 `POST /api/logs/ticket` 拿一次性 30 秒票据，再 `GET /api/logs/stream?ticket=...&level=DEBUG,INFO`。日志 sink 是 loguru handler，`stop()` 时移除（防重启后重复 sink）。
- **密钥掩码 + 留空保留**：`GET` 时 `llm/anysearch/tts` 中含 `key|token|secret|password` 的字段返回 `********`；保存时提交空串或掩码则**保留原值**。
- **路径安全**：所有 `bot_id` 路径参数过 `_safe_id`（`^[A-Za-z0-9_-]{1,128}$`）。
- 备份/恢复/清理需再次输入账号密码；zip 恢复有 zip-slip 防护。
- **在线一致性（issue #126）**：backup 不使用破坏性 history freeze；`file_store.snapshot_jsonl()` 与 `JSONLWriter` 共用路径锁，先等待完整 append/flush，再复制完整行前缀，同文件后续写入排队而不是跳过。persona/context 仍按维护锁复制静态快照。新 contexts 包带 `mohobot-backup.json`（format/version），现代包缺成员拒绝；无标记旧包仅兼容未物化的默认 `sess_main`，其他悬空会话或非法引用仍拒绝。
- **主库恢复租约**：`db/maintenance.py` 按规范化的 SQLite 绝对路径登记共享 gate；SQLAlchemy 连接从创建/借出到归还参与租约，完成轮次从 context append 到两条 DB 写入另持外层共享租约，`to_thread` 接收到稳定 admission token 可在排他等待时续完该轮。restore 持 persona 锁校验后，先取得数据库排他、再取 context maintenance，排他覆盖补偿快照、发布与失败补偿。取消尚未取得的准入立即撤销；已运行的线程必须排空才释放租约。同步 event-loop DB 调用遇维护等待抛可重试 busy，异步写入在线程等待；外部进程/自开 SQLite 连接不受此进程内协议保护，存在它们时离线恢复。
- **慢总结不持数据库租约**：主链使用任务局部 `ContextManager.defer_compaction()` 把 append 的压缩尾部延后，完成 DB 持久化并释放租约后才调用原 `_compact()`；网络总结不占数据库或 context 维护锁，合并时仍重验 generation。
- **恢复取消与补偿**：`database` 使用 SQLite backup API；一次解析的目标路径用于预备快照、恢复及补偿。请求首次取消会取消异步事务，所有 SQLite 工作线程均先结束，再执行文件、人设和数据库补偿；后续取消只等待收尾。维护互斥、persona/context 锁、history 冻结与上传临时目录保留至事务结束，补偿失败明确报错。原先不存在的数据库恢复失败后会移除本次创建的库及其日志文件；若缺库但已有 WAL/SHM/journal，则恢复前拒绝覆盖。此协议为单进程内的异常/取消补偿，不提供进程崩溃原子性，也不阻止其他进程写库，数据库恢复仍应安排低峰或停写窗口。
- 审计：除登录外所有 POST/PUT/PATCH/DELETE 写 `data/audit/web_admin.jsonl`，敏感 key 递归打码。
- 板块与端点（实际 11 个，docstring 里写「7 个」已过时）：

| 板块 | 端点 |
|---|---|
| 数据总览 | `GET /api/dashboard` `/api/usage/{sessions,users,modules}` `/api/health` |
| 配置文件 | `GET/PUT /api/config`；bot `GET/POST /api/bots`、`PUT /api/bots/{id}/bind`、`POST .../unbind`、`GET/PUT .../config` |
| 模型配置 | `GET/PUT /api/models` |
| TTS 语音 | `GET /api/tts/{status,config}`、`PUT /api/tts/config` |
| 插件管理 | `GET /api/plugins`、`POST /api/plugins/{toggle,reload}`、`POST /api/plugins/{name}/reload`、`DELETE /api/plugins/{name}`、`GET/POST /api/plugins/{name}/config` |
| 插件市场 | `GET /api/plugins/market`、`POST /api/plugins/market/{refresh,install,update}`、`GET/POST /api/plugin-sources`、`DELETE /api/plugin-sources/{id}` |
| 对话数据 | `GET /api/contexts`、`.../{bot}/{type}/{id}`、session 增删切、message 编辑、reset |
| 实时日志 | `POST /api/logs/ticket`、`GET /api/logs/stream` |
| 系统设置 | `PUT /api/settings/password`、`POST /api/settings/restart` |
| 数据管理 | `POST /api/data/{backup,restore,cleanup}`（scope: cache/history/contexts/ban/personas/database；database 用 SQLite 一致性快照，不支持在线清理） |
| 封禁管理 | `GET /api/ban`、`POST /api/ban/operate` |
| 情感管理 | `GET /api/emotion/status`（队列/burst/熔断/存储快照）、`GET /api/emotion/states?bot_id=`（按好感降序、跳过零互动用户）、`POST /api/emotion/operate`（action=set_favor/set_intimacy/set_attitude/reset_user/clear_bot）、`GET /api/emotion/memory?bot_id=&user_id=`（只读记忆） |

> 情感板块用户身份只显示 QQ 号（不解析昵称）。`clear_bot` 清空该 bot 的情感状态与长期记忆（store.clear_bot 两者一起清）；态度文本在 manager 层先截断到 20 字再校验。回归测试 `tests/test_emotion_webui.py`。

### 9.2 审核面板 `review/`

半独立：**独立进程、独立端口（默认 9091）、独立配置（`review/config.yaml`）、独立数据库（`review/data/review.db`）**。

- 主进程 `main.py:_maybe_start_review_panel()` 负责拉起：缺 `config.yaml` / `enabled: false` / 端口已被监听 → 跳过；否则以 detached `Popen` 起 `review/main.py`，日志写 `review/panel.log`。
- **生命周期注意**：审核面板作为子进程启动。主进程退出后子进程是否继续运行取决于平台和进程管理器；部署或重启时应按实际进程管理方式检查它是否退出及重新启动。
- **数据源：`data/history` 消息事件流（唯一来源）**。history 只增不删，条目身份 = **message_id**（`mid:<id>`；无 id 时退回内容指纹 `hash:...`），审核结论永不因上下文压缩而失联（旧 contexts 指纹方案已废弃；审核身份基于归档事件的 message_id 或内容指纹）。
- **群聊审核范围（面板侧过滤，归档保持完整）**：只审 bot 发言（`message_sent`）与用户 @ 某只 bot（`at` 段 qq == 该 bot 的 self_id）或引用某只 bot 发言（`reply` 段 id ∈ 该 bot 已归档发言 mid 集合）的消息；私聊全部审（按 bot 独立会话）。
- **群聊单文件会话**：群聊归档本身已合并存储（`history/group/{群号}.jsonl`，见 §4.6），session_key 仍固定 `"_merged/group/{群号}"`（兼容 review.db 既有结论）。bot 发言按行内 `bot_id` 归属（旧数据无该字段时按 self_id 反查 bots 配置）；用户消息命中 @/引用 时归属到对应 bot（同时命中多只取 bot_id 排序最前者）。按 bot 的 mid 集合（`bot_mids_by_bot`）与 self_id（文件内 message_sent 行自带 ∪ bots 配置）做过滤。用户消息无 id 时按 time+uid+text 兜底去重；bot 发言不做内容级去重。
- `WSServer` 出站层把 bot 发送的消息以 `post_type: "message_sent"` 追加进同一个 history JSONL（`ws_server._write_archive_line`，echo 超时用 `local:` id 兜底；发送明确失败不归档；`base64://` 大字段净化为占位）。
- 加载器对 history 文件做**增量解析**（记录 offset，只读新增字节）。增长时先流式校验已消费前缀的完整 SHA-256，摘要不符（截断/替换/就地改写）即全量重读，纯追加才继续增量；已观察到删除时主动撤销该文件及派生缓存。等长且落在同一时间戳粒度内的就地改写仍属已披露的检测边界。
- **内存模型（#236）**：每个文件常驻的只有标量元数据与摘要（入审总数、带 mid 行数、无 mid 唯一身份计数、最后时间、显示名；搜索全文持久化只存 SQLite，身份集合不进入冷摘要），行（解析行、消息 ID、引用索引、身份集合、去重键集合）在打开会话、解析增量或无盘上索引的分类时按需加载，超过 `_HOT_ROW_BUDGET` 行 / `_HOT_FILE_BUDGET` 个文件按最近最少使用淘汰，单文件自身超过行预算时每次入口用完即卸载并清空这些集合。会话列表、分类计数与免检计数在缓存可用时只读 SQLite `identities` 表（`identity_presence`/`exempt_identities`），无缓存时才按需读取行并立即释放；搜索用 SQLite `files.search_text` 预筛候选，再逐行确认（内存中的文件用热行、冷文件只读已发布的行）。解析后摘要只按本次新增/替换的行增量更新，不扫描其余已发布行；文件重读或从缓存恢复时全量重建。任何会改变已发布行内容的路径都必须同步摘要，否则必须全量重建。`_HOT_ROW_BUDGET`/`_HOT_FILE_BUDGET` 约束的是各入口返回后的常驻热索引；单次全量解析一个 history 文件或返回整会话明细列表时仍会为该次调用构建相应行对象，瞬时峰值随该文件/会话大小线性增长，不属于常驻预算。
- **解析缓存** `review/data/loader_cache.db`（`review/cache_store.py`，按文件整体替换、单事务写入，冷启动只读摘要表）：淘汰前、进程退出（`close()`）与有增量的文件按 30 秒节流后台落盘；每文件在事务内分配数据库单调 revision，写入按 `(writer UUID, 本地单调版本, base_revision)` 做 compare-and-set（多个独立 loader 共享缓存库时旧快照同样不能覆盖新写入），被拒绝的 path 由 loader 按当前 history 刷新索引、更新基线 revision 后有限重试，不静默丢弃 dirty；写盘中的 path 视为未提交（读/分类/搜索使用内存行），提交后使分类缓存失效；多语句缓存读取与身份表读取固定在同一个 SQLite 只读事务快照中，初始化由单飞锁保护；身份表摘要随 files 摘要校验，缺行或篡改会作废缓存并冷恢复；身份摘要按 `(identity, uid, is_user)` 主键升序流式 SHA-256（域前缀、UTF-8 长度前缀字段与行计数）计算，不构造全量 Python 副本，schema v5 起旧摘要自动作废重建；删除写墓碑（包括尚无缓存行的 path）阻止旧后台快照复活；`identities` 表保存已发布行身份供分类与免检查询；每文件带 `exempt_uids` 配置指纹与内容校验摘要（文件摘要/已发布行/全量行，含搜索文本与行内容一致性）。`SCHEMA_VERSION` 变化、配置变化或文件损坏/不一致时作废对应缓存并从 history 冷解析重建。旧版单文件 JSON sidecar 不是 SQLite 库，启动时同样作废，`review/main.py` 会删除遗留的 `loader_cache.json`。
- 待审列表/统计/明细使用同一把 store 锁内的 `statuses_snapshot`（状态、计数、revision 同代返回；写时复制 + `PRAGMA data_version` 检测外部提交），计数缓存 key 含各会话的 fingerprint 集合，避免“同条数换 fingerprint”后持续返回旧计数。大文件尾读按逻辑非空行计数并有界读取，兼容 CR/LF/CRLF。
- 会话明细接口分页（`?page=&page_size=`，默认锚定第一条待审所在页；判定后重开自动跳下一批）。
- 审核状态存自己的库（`reviewed_entries` / `abnormal_records` / `review_log`）。
- 多用户支持，改密码时**按行替换 `config.yaml` 的 `password_hash:` 行以保留注释**（`_write_user_password`，结构不符时兜底整体重写、注释会丢）。
- **登录防爆破**：登录处理全局串行化（`asyncio.Lock`）+ 每次尝试固定 0.5s 硬延迟（耗时恒定防计时侧信道）。

### 审核身份迁移（历史兼容说明）

> 这是旧版本升级时的历史记录，不是日常部署步骤。执行迁移前应阅读脚本当前说明、获取备份并按 [DEPLOYMENT.md](DEPLOYMENT.md) 的授权与预检边界操作；不可从此记录推断任何现存部署需要迁移。

早期版本曾基于 contexts 内容识别审核记录；当前审核身份以归档事件的 `message_id` 为主，无 ID 时使用内容指纹。旧版本切换可能影响既有审核标记以及对旧引用的识别。本文不提供清库或迁移命令；处理已有数据前，应核对当前迁移脚本、备份策略和目标版本行为，并取得单独授权。

---

## 10. 已知坑与不一致（改动前必读）

**已核实的开发约束**

1. **插件配置更新钩子必须同步**：`on_config_update` 若写成 `async def`，框架同步调用不会 await。
2. **单文件插件不能拥有独立 `_conf_schema.json`**：schema 路径取 `entry_path.parent`，单文件插件因此共用 `plugins/_conf_schema.json`；需要独立配置时用目录插件。
3. **`json_write` 非崩溃原子写**：就地截断而非 temp+rename，写入中崩溃可能留下半截文件；同文件读改写使用 `json_update`。
4. **已删除的历史机制**：旧 `_HARDCODED_PERSONAS` 特殊用户覆盖不再存在；群聊 history 双写也已移除，只写合并布局（见 §4.6）。
5. **不把历史快照当作当前环境**：配置模板与源码 dataclass 默认可能不同，开发/运行时先看实际配置与加载逻辑，不据此记录当前部署值。
6. **开发测试使用隔离数据**：`data/` 与 `logs/` 不入库，测试应使用临时目录，避免污染本地数据。
7. **主面板 JS 检查**：`tests/_js_check.py` 只作辅助；改内联脚本时提取后运行 `node --check`，不能以辅助脚本零退出码作为语法通过证明。
8. **`config.log_dir` 不生效**：`main.py` 固定以 `./logs` 初始化日志，改配置不会移动日志目录；需要别的路径时改装配代码。
9. **`GlobalConfig.save()` 会重写配置并丢失注释**：保存走 `yaml.dump`，手写的注释与字段顺序不会保留；手改 `global.yaml` 后若经面板保存，内容会变成纯序列化输出。
10. **`plugins/feed/` 是已移除插件的空目录**：只存在于工作区、不入库，可直接删除。
11. **插件工具 owner/stage 生命周期**：预加载的内置插件工具在入口执行前被接管进当前加载 attempt 的 stage；禁用、卸载、关闭与失败重载必须清理 stage、import 工具快照与绑定实例，否则会出现工具残留、旧 handler 被复用或插件实例无法回收（见 `llm_tools.py`、`plugin_system.py` 的统一卸载路径）。
12. **出站最终门控**：TTS、主动聊天等排队操作不仅要在 scheduler 派发前重验 `enabled`/generation，还要在实际 socket 发送取得连接发送锁后再次校验；已进入 socket 写入的消息不可撤回，取消只应影响尚未开始写入的消息，且不能产生幽灵归档或残留发送指纹。
13. **审核缓存身份是完整前缀 SHA-256**：增长时逐块校验已消费前缀（`review/loader.py`；缓存格式版本是 `review/cache_store.py` 的 `SCHEMA_VERSION`，旧 JSON sidecar 自动作废）。历史上 v12 重建 v11 可能错误保留的晚到引用重复行，按最早有效归档位置去重；v13 使用运行时共用的 CQ 解析，重建字符串消息中曾遗漏的用户提问和引用。不要再用“尾部 64B 相同”推断纯追加。等长且同一时间戳粒度内的就地改写仍是已披露边界。行不常驻内存（#236），改解析逻辑时要保持摘要与行一致。

源码与配置会持续演进；本节仅保留稳定约束，具体行为以相应实现为准。

---

## 11. 常见任务 Cookbook

### 加一个配置项
见 §5.2 的 8 步清单（顶层标量）/ 差异说明（嵌套段、llm、per-bot）。

### 加一个插件
1. 建 `plugins/myplugin/main.py`（+ 可选 `_conf_schema.json`）。
2. 按 §6.7 模板写 `Plugin` 类。
3. 要群内多 bot 去重 → 声明 `global_triggers`。
4. 要无需 `/` 前缀 → 声明 `no_prefix_triggers` + `on_message_observed`。
5. 要周期任务 → `on_tick` + `interval_sec`。
6. 要配置 → 目录形态 + `_conf_schema.json` + 读 `self.plugin_config`。
7. 写 `tests/test_myplugin.py`（参考 `tests/test_wifepicker.py` 的桩法）。
8. `python -m pytest -q tests`（或兼容入口 `python tests/_run_all.py`）；面板「插件管理」热重载验证。

### 加一个 LLM 工具
1. 在插件里 `registry.register(LLMTool(tool_schema(...), handler))`。
2. 确保模块启动时被 import（`mohobot/services/llm_tools.py:load_plugin_tools()` 的 import 列表）。
3. handler 返回 `str` 或可 JSON 序列化的对象；异常会被 registry 转成 `{"error": ...}`。

### 加 `conversations` 表字段
见 §4.4 的两步迁移套路。

### 调一个新的 OneBot API
```python
resp = await ws.send_to_bot(bot_id, "action_name", {...}, wait_response=True, timeout=5.0)
data = (resp or {}).get("data")
```
`wait_response=True` 走 control 优先级（内联、不限速）；不需要回包就用 `wait_response=False`。

### 让某功能「保存即热生效」
在 `web_panel/app.py` 的 `update_config` / `update_tts_config` 里，`cfg.save()` 之后调用对应组件的 `sync_config(...)` / `set_*_config(...)`，或在组件里提供 `@property` 每轮重读（如 ContextManager 的 `sweep_interval_minutes`）。

### 发一条消息
```python
await ws.send_group_msg(bot_id, group_id, "文本或段列表")
await ws.send_private_msg(bot_id, user_id, "…")
await ws.send_image(bot_id, chat_type, chat_id, path)
await ws.send_group_forward_msg(bot_id, group_id, nodes)
```
别绕过 `WSServer`（会丢限速与 reply 追踪）。

---

## 12. 提交前检查

从仓库根目录使用项目 Python 环境运行与改动相关的测试。完整官方命令及各入口覆盖边界见上文「回归测试」和 `.github/workflows/ci.yml`；不要把历史通过数量当作当前基线。提交前按当前 CI 运行完成全部适用门禁，并检查实际退出码和未覆盖项。

另外自重这些：

- 新增文件 I/O 是否走了 `file_store`（多人改同一文件必须用 `json_update`）？
- 新增上下文相关逻辑是否避免了把临时块写回 context 文件？
- 新增后台任务是否注册进 `TaskSupervisor`（带 name/owner），并在 `shutdown` 路径能停？
- 新增配置项是否 8 处都改了（尤其 `PUT /api/config` 白名单）？
- 新增消息发送是否走了 `WSServer` helper？
