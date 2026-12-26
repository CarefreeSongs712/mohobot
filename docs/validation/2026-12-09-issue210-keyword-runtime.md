# #210 K1 每 Bot 关键词运行时验收（2026-12-09）

本轮以 `dev@1bd570316d7d8d7aead84dc0e08359967b71f283` 与 PR #215 head `92cb7b8e8245d2927193565fc9bd7039a444a31f` 为起点，在本地分支 `feat/issue210-keyword-runtime` 实现 [每 Bot 关键词运行时规格](../superpowers/specs/2026-12-09-issue210-keyword-runtime-design.md)：关键词自动回复默认关闭，只能在面板显式启用；启用/停用与规则编辑共用同一 service → file 锁内事务，并以覆盖 Bot、有序规则与磁盘开关的运行时基线防止跨请求覆盖。

结果为真实 Firefox **50/50 两次通过**、根 pytest **1707 passed**、关键词专项 **46 passed**、legacy runner **182 passed**，并发/封禁/热重载/启停 smoke 与语法检查退出码均为 0。本单元只在本地工作树与本地分支，**未 push、未开 PR、未合并**；`#210` 不因本单元关闭，PR #215 与生产数据未改动。完整命令、源码哈希与逐项结果见[机器可读记录](2026-12-09-issue210-keyword-runtime.json)。

## 交付内容

| 层次 | 实现 | 边界 |
|---|---|---|
| 配置模型 | `BotConfig.keyword_replies_enabled: bool = False`；加载时严格 `raw.get(...) is True`，非布尔/缺失按关闭；`to_dict` 输出该字段 | 旧配置无需迁移，规则原样保留；旧字段值不被规范化回写 |
| 消息匹配 | `KeywordFilter(config_provider=...)` 每条消息读取 BotManager 当前发布配置；未装配/Bot 未绑定或 stale/停用/开关非真/规则非法即跳过；保留旧 `KeywordFilter(dict)` 构造 | 仍按原位置作为拦截链最后兜底；命令、插件、封禁、gate、私聊/群聊过滤顺序不变 |
| 运行时能力 | 新增 `mohobot/services/keyword_runtime.py`：`RUNTIME_VERSION=1`；`runtime-v1:<sha256>` 基线绑定 Bot、有序规则基线与严格布尔开关；activation 必须恰为 `{version,enabled,baseline}`；视图状态 `unavailable / pending_reload / invalid / disabled / bot_disabled / offline / empty / active` 与 `applied` | 不持有规则缓存，匹配器与面板读同一份已发布 `BotConfig`；状态只是展示，不参与写盘判断 |
| 联合事务 | `PersonaService.update_bot_config(keyword_reply_activation=...)`：先校验协议，再在锁内读磁盘原始规则/开关，比对联合基线，应用代码规则与开关后整体校验活动规则（禁空关键词、禁仅大小写不同重复），最后 `_atomic_json` 并发布 | 冲突整次不写盘（409）；原始 `data.keyword_replies_enabled` 被拒绝，只能走显式协议；未请求的字段保留磁盘原值 |
| 面板 API | GET Bot 配置追加 `keyword_reply_runtime`（含 supported/baseline）；PUT 接受 `keyword_reply_activation`；规则或开关保存成功后返回最新 editor 与 runtime 视图 | 运行时能力未注入时拒绝 activation（503）并禁用开关；旧两参调用路径保持 |
| 面板交互 | 关键词编辑器增加启用开关与状态行、启用确认、已对照/未保存标记；启用前本地拦截非法规则；保存后采用服务端视图；409 采用新基线但保留草稿；未知响应回读并核对运行时 | 不改变 PR #215 的 v1 editor 判断、草稿隔离、冲突协议与重绘焦点行为；未接入运行时显示“仍可编辑保存规则” |
| 装配 | `main.py` 构造一次 `KeywordReplyRuntime(bot_manager)`，同时注入匹配器与 `WebPanel` | 面板内重启重新装配；Python 代码变更仍需进程重启 |

## 已确认的行为口径

1. **默认关闭**：新旧 Bot 配置缺少开关或开关非 `true` 均不触发关键词回复，规则仍可编辑保存；这与 PR #215 只做编辑器时“运行时不启用”的现状一致，不改变存量磁盘规则。
2. **显式启用**：启用必须在同一次请求携带基于当前磁盘状态计算的 activation 基线；基线不匹配返回 409 且整次不写，规则非法返回 400。启用后新消息按已保存规则匹配，受原群聊/私聊触发条件约束。
3. **关闭保留规则**：`enabled=false` 的 activation 只改开关，不删除或重排规则；之后重新启用需要新的基线。
4. **旧客户端兼容**：只发 `data` 或 `keyword_reply_entries`/`keyword_reply_baseline` 的客户端维持原行为，不会隐式打开开关；工程内的旧字典构造 `KeywordFilter(keyword_replies=...)` 也不受开关影响。
5. **磁盘与在线不一致不假装生效**：`pending_reload` 不写盘、不代替重新保存；`offline` 表示已保存启用配置但 Bot 未连接，连接后由运行时读取同一配置生效。
6. 本单元不关闭 `#210`。插件通用 schema 控件、敏感字段协议等其他单元仍待盘点/实施。

## 离线验证与实测结果

全部命令从实现工作树根执行，使用项目开发虚拟环境与非业务临时数据；先清除注入的代理环境变量。实际环境：Linux（POSIX）、Python 3.12.3、pytest 8.4.2、ruff 0.17.0、Node v22.24.0。

```bash
.venv/bin/python -B -m pytest -q -p no:cacheprovider \
  tests/test_keyword_runtime.py tests/test_keyword_runtime_pipeline.py \
  tests/test_keyword_editor_webui.py
.venv/bin/python -m pytest -q -n 4 --dist loadfile -o faulthandler_timeout=120 \
  tests --ignore=tests/test_concurrency.py
.venv/bin/python tests/test_concurrency.py
.venv/bin/python tests/test_ban_pipeline.py
.venv/bin/python tests/test_plugin_reload.py
.venv/bin/python tests/smoke_startup.py
.venv/bin/python tests/_run_all.py
.venv/bin/python -m compileall -q main.py mohobot plugins review scripts tests
.venv/bin/python -m ruff check --isolated --select E9,F63,F7 main.py mohobot plugins review scripts tests
.venv/bin/python -m ruff check --isolated --select E4,E7,E9,F --ignore E402 <本轮变更的 Python 文件>
node --check <提取出的主面板内联脚本>
```

| 门禁 | 实际结果 | 退出码 |
|---|---|---|
| 关键词专项（运行时 38 + 装配链路 7 + DOM 1） | 46 passed，1 warning | 0 |
| 根 pytest，4 workers，排除并发专项 | 1707 passed，7 warnings，148.65s | 0 |
| 真实 Firefox 行为验收（两次） | 50/50 passed，`source_stable=true`，cleanup 全部 true | 0 |
| `tests/test_concurrency.py` | ALL CONCURRENCY TESTS PASSED | 0 |
| `tests/test_ban_pipeline.py` | Ran 14 tests，OK | 0 |
| `tests/test_plugin_reload.py` | ALL PLUGIN HOT-RELOAD TESTS PASSED | 0 |
| `tests/smoke_startup.py` | startup OK（offline，mock 服务，无真实 socket） | 0 |
| `tests/_run_all.py`（legacy） | 182 passed，0 failed | 0 |
| compileall | 无输出 | 0 |
| 全仓/变更文件 Ruff | All checks passed | 0 |
| 主面板内联脚本 `node --check` | 通过 | 0 |

说明：根 pytest 的 1 个 warning 是 `mohobot/web_panel/app.py:132` 既有 Pydantic 旧式 `class Config` 弃用提示，非本轮引入；关键词专项的同一 warning 相同。`tests/_run_all.py` 只按文件计数且存在假绿边界，这里只作为发布线额外保险，不代替上面显式的文件。

## 真实 Firefox 验收

| 项目 | 值 |
|---|---|
| 浏览器 | Mozilla Firefox 160.0.1（X11 Linux x86_64，无头，WebDriver BiDi） |
| 二进制 | `/snap/firefox/9228/usr/lib/firefox/firefox` |
| 页面与服务 | 面板真实内联 HTML/JS + `apiJSON`/`personaReadJSON` 真实包装器；回环临时端口假 API；不访问真实后端 |
| 探针构成 | 34 项原编辑/保存 + 2 项配置错误 + 8 项运行时开关 + 6 项重绘焦点 = 50 |
| 两次结果 | `/tmp/mohobot-k1-browser-20261209f`、`/tmp/mohobot-k1-browser-20261209g` 均 50/50、`source_stable=true`、HTTP/BiDi/进程组清理全 true |

运行时 8 项探针覆盖：默认关闭可见、启用确认后只发 activation、规则保存刷新基线供后续停用、停用保留规则、activation 冲突保留草稿并采用新基线、未接入运行时禁用开关且不写 activation、开关草稿按 Bot 隔离、非法旧规则阻止启用。焦点 6 项探针覆盖此前 PR #215 对照/采用/清空重绘落点、异步读取不抢外部焦点/保留选区、删除最后一行落点。

本机无头 BiDi 的焦点套件会在开头重新加载页面再执行：先前的原生交互会留下浏览器“顺序焦点导航起点”状态，使 Shift+Tab 从被移除节点的旧位置继续；整页重载是测试隔离手段，不是产品要求，也不改变 PR #215 已实现的 `blur()` + 焦点恢复逻辑。页面源码哈希、测试源码哈希与逐项探针清单见 JSON 记录。

## 已知限制与未覆盖

- 真实浏览器验收只覆盖 Linux Firefox 160.0.1 + 假 API；不等于真实后端、真实 QQ/OneBot WS、Windows DOM/浏览器或真实群聊流量。
- 本记录生成时分支尚未推送，因此当时没有 GitHub Actions 结果。推送后已创建 [PR #217](https://github.com/CarefreeSongs712/mohobot/pull/217)（叠加在 PR #215 分支上）；首轮 CI 暴露并修复了一处测试隔离问题，见下节。PR 阶段的 Windows DOM、websockets 13 floor 等门禁以该 PR 的 CI 为准。
- `pending_reload`/`offline` 由固定装置模拟在线实例状态；真实重连、配置目录损坏、并发多进程写配置等场景未做生产演练。
- 未启动真实 Bot、未访问生产、未运行迁移/同步/清理、未改业务数据；实现工作树之外的旧工作树、review 报告、归档与截图均保留。
- 未对 `#210` 的其他剩余单元（插件通用 schema 控件、敏感字段协议等）实施或验收。

## PR CI 首轮修复（2026-12-10）

PR #217 首轮 CI 的 `Tests (Python 3.12)` 在 1706 passed 后失败 1 项：
`test_main_shares_runtime_with_panel_and_reloads_event_api_configuration` 报
`AttributeError: <module 'main' from '.../plugins/wifepicker/main.py'> does not have the attribute 'KeywordReplyRuntime'`。

根因：该用例原先用模块名字符串 `patch("main.KeywordReplyRuntime", ...)` 打补丁；在 CI 的 xdist worker 中，同 worker 的 `tests/test_wifepicker.py` 会把 `sys.modules["main"]` 重绑到插件自己的 `plugins/wifepicker/main.py`，于是按名查找打到了插件模块。本机 `-n 4` 的分组恰好没把两个文件放进同一 worker，因此本地全量未暴露。

修复：测试改为在导入时捕获根 `main` 模块对象（`import main as application_main`），一律 `patch.object(application_main, ...)`；与既有 `tests/test_application_song_retirement.py` 的处理一致。产品代码无改动。复验：同进程先跑 `tests/test_wifepicker.py` 再跑本文件（直接制造 `sys.modules["main"]` 被重绑的条件），23 passed，exit 0；随后 PR CI 重跑结果以 PR 页面为准。

## 待维护者决定

1. 合并顺序：本分支已推送为 [PR #217](https://github.com/CarefreeSongs712/mohobot/pull/217)，base 暂为 PR #215 的分支（`feat/issue210-keyword-editor`）以便只审增量；PR #215 合入 `dev` 后应把 #217 的 base 改为 `dev`（或先合 #215 再合 #217）。本 PR 不关闭 `#210`。
2. 若 PR #215 需要调整，本分支需要 rebase/重新生成运行时基线测试；不自动改其他分支。
3. `#210` 后续单元的范围与优先级（通用插件表单/冲突协议、敏感字段等）。

## 复放手记

从仓库根执行，需先清除 `HTTP(S)_PROXY/ALL_PROXY/NO_PROXY` 等注入变量并设置 `PYTHONDONTWRITEBYTECODE=1`；输出目录必须尚不存在：

```bash
env -u HTTP_PROXY -u HTTPS_PROXY -u ALL_PROXY -u NO_PROXY \
  -u http_proxy -u https_proxy -u all_proxy -u no_proxy \
  PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -B tests/browser_keyword_editor.py \
  --firefox /snap/firefox/9228/usr/lib/firefox/firefox \
  --output /tmp/mohobot-k1-browser-<日期>
```

脚本断言页面文件在运行前后哈希一致（`source_stable`），任一探针失败、依赖缺失或清理未完成都返回非零。
