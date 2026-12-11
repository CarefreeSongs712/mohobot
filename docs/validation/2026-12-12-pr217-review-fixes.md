# PR #217 两项 P2 修复验收（2026-12-12）

本轮修复 [PR #217](https://github.com/CarefreeSongs712/mohobot/pull/217) 在 `c7fe1a7e5c5ab872845cb9612aae5ad4a972eeab` 上的两项审核意见。实现位于原分支 `feat/issue210-keyword-runtime`；本记录与修复一同提交。PR 的 base 仍为 `feat/issue210-keyword-editor@92cb7b8e8245d2927193565fc9bd7039a444a31f`，未合并、未部署，不关闭 #210。

最终隔离验收：关键词/人设专项 **161 passed**、根 pytest **1711 passed**、真实 Firefox **54/54**、legacy runner **182 个文件 passed**；并发、封禁 14 项、插件重载、mock 启停、compileall、两类 Ruff 与面板内联脚本 `node --check` 均退出 0。

## 修复与证据

### N1：保存期间的后续开关草稿

对应[行评论](https://github.com/CarefreeSongs712/mohobot/pull/217#discussion_r4889499017)。旧实现会在规则保存成功时用返回的开关值覆盖当前草稿；已有 activation 的成功分支还会无条件清除编辑标记。

[页面保存确认](../../mohobot/web_panel/static/index.html) 增加每 Bot 的 `runtimeEditVersion`，在点击保存时冻结版本；确认只前进服务端原值及 runtime 基线。版本已变化时保留后续 `runtimeEnabled` 和 `runtimeEdited`，并让当前 checkbox 与草稿一致。正常成功与未知结果回读共用此确认逻辑，不禁止等待期间继续编辑。

[实际脚本 DOM 回归](../../tests/test_keyword_editor_webui.py) 覆盖成功/回读 × 初始开/关 × 规则/activation 提交的 8 个组合，包括切 Bot 返回、确认 GET 等待时再次编辑、焦点/选区、第二次保存确实携带新 activation 和新基线；另有 2 个异常开关的同值显式关闭场景。新增回归曾在旧页面上失败：`ok/false/rules: keep the later draft false !== true`。

[Firefox 回归](../../tests/_keyword_browser_checks.py) 新增 4 项，原生点击 checkbox，并以 PUT/GET 闸门覆盖启用/停用 × 成功/未知回读。断言第一笔只保存原快照、后续草稿仍 dirty、第二笔携带 activation，最终服务端、草稿和控件一致。

### N2：规则保存响应的原始开关基线

对应[行评论](https://github.com/CarefreeSongs712/mohobot/pull/217#discussion_r4889499123)。旧实现保留磁盘异常原值，却用归一化布尔值构造 PUT 的 runtime 视图，造成响应与紧接着的 GET 基线不同，无并发时后续 activation 也会 409。

[共享配置服务](../../mohobot/persona_service.py) 增加 `BotConfigUpdateSnapshot` 及 `update_bot_config_with_snapshot(...)`：在同一 service → file 锁内完成原有保存事务，并深复制实际保留或明确写入的开关值。原 `update_bot_config(...) -> BotConfig` 返回契约保留。[面板 API](../../mohobot/web_panel/app.py) 用事务配置与原始开关构造成功响应，支持和未接入运行时两条路径一致，不另作锁外读盘，不静默清洗旧值。

[服务/API 回归](../../tests/test_keyword_runtime.py) 覆盖缺字段、合法布尔、字符串、整数、null、数组及对象：规则保存/无变化保存后 PUT 与 GET 的 runtime 相同，可直接用返回基线启用或显式关闭；未请求 activation 时原始值和类型不变。竞争事务在第一笔保存结束后立即写入时，第一笔仍返回自己的规则和原始开关快照，旧基线按预期 409。另验证旧方法仍返回已发布的 `BotConfig`。

最终版本的新增 API 回归在旧产品源码上以退出码 1 复现 `self.assertEqual(saved, latest)` 失败，在修复源码上通过。开发期间首轮扩大测试有 135 passed、1 failed，原因为新增断言误将“字段缺失且关闭”的无变化提交视为必须落字段；按既有缺失等价 false、无变化不改文件的契约修正断言后，完整重新验收通过，产品持久化语义未为测试改变。

## 隔离环境与命令

环境：Linux x86_64、Python 3.12.3、pytest 8.4.2、ruff 0.17.0、Node v22.24.0、Mozilla Firefox 160.0.1。解释器为项目 `.venv/bin/python`。清除代理变量，设置 `PYTHONDONTWRITEBYTECODE=1`、`PYTHONUTF8=1`；从 `/tmp/mohobot-pr217-p2-final-20261212/source` 的源码快照执行，测试只用临时数据。Firefox 使用原生二进制 `/snap/firefox/9228/usr/lib/firefox/firefox` 和回环假 API。

```bash
# 下列 python 均为项目 .venv/bin/python，工作目录为隔离源码根。
python -B -X utf8 -m pytest -q -p no:cacheprovider \
  tests/test_keyword_runtime.py tests/test_keyword_runtime_pipeline.py \
  tests/test_keyword_editor.py tests/test_keyword_editor_webui.py \
  tests/test_persona_service.py tests/test_persona_webui.py \
  tests/test_persona_loading.py tests/test_persona_pipeline.py \
  tests/test_persona_restore.py tests/test_persona_ab.py
python -B -X utf8 -m pytest -q -p no:cacheprovider -n 4 --dist loadfile \
  -o faulthandler_timeout=120 tests --ignore=tests/test_concurrency.py
python -B -X utf8 tests/test_concurrency.py
python -B -X utf8 tests/test_ban_pipeline.py
python -B -X utf8 tests/test_plugin_reload.py
python -B -X utf8 tests/smoke_startup.py
python -B -X utf8 tests/_run_all.py
python -B -X utf8 -m compileall -q main.py mohobot plugins review scripts tests
python -B -X utf8 -m ruff check --isolated --select E9,F63,F7 main.py mohobot plugins review scripts tests
python -B -X utf8 -m ruff check --isolated --select E4,E7,E9,F --ignore E402 \
  main.py mohobot/interceptors/keyword_filter.py mohobot/models/config.py \
  mohobot/persona_service.py mohobot/web_panel/app.py mohobot/services/keyword_runtime.py \
  tests/_keyword_browser_checks.py tests/browser_keyword_editor.py \
  tests/test_keyword_editor_webui.py tests/test_keyword_runtime.py tests/test_keyword_runtime_pipeline.py
python -B -X utf8 tests/browser_keyword_editor.py \
  --firefox /snap/firefox/9228/usr/lib/firefox/firefox \
  --output /tmp/mohobot-pr217-p2-final-20261212/firefox
```

| 验证 | 最终结果 | 退出码 |
|---|---|---|
| 关键词、装配链路、编辑器与人设专项 | 161 passed，1 warning，102.88s | 0 |
| 根 pytest，4 workers，排除并发专项 | 1711 passed，7 warnings，153.17s | 0 |
| 真实 Firefox + 假 API | 54/54，`source_stable=true`，HTTP/BiDi/线程/进程组清理全 true | 0 |
| 并发专项 | 5 类并发检查全部通过 | 0 |
| 封禁主链专项 | Ran 14 tests，OK | 0 |
| 插件热重载、mock 启停 | 全部通过；启停不绑定真实 socket | 0 |
| legacy runner | 182 passed，0 failed；按文件计数 | 0 |
| compileall、全仓控制流 Ruff、PR 改动 Python Ruff | 全部通过 | 0 |
| 主面板内联脚本 `node --check` | 由实际脚本 DOM 入口提取并严格检查，通过 | 0 |

warnings 为既有 Pydantic `class Config` 和 websockets 弃用提示。legacy runner 有顶层发现限制，上表不将其文件数量当作逐用例覆盖。

本地机器记录与日志：`/tmp/mohobot-pr217-p2-final-20261212/checks.json`、`source-hashes.json`、`*.log`、`firefox/report.json`。待提交产品及回归源码与隔离快照逐字节一致；面板 HTML SHA-256 为 `12493c9c078dd3d69db67676ee357e1bce2c14212eff25267fd0a0612c6a54f2`。Firefox 54 项由原编辑/保存 34 项、配置错误 2 项、运行时 12 项和焦点 6 项组成。

## 覆盖边界与交付

- 浏览器验收仅为 Linux Firefox + 假 API；Python 后端另用临时文件和真实 ASGI 验证，不代表真实 QQ/OneBot、Windows 浏览器或生产环境联调。
- 推送后 CI 必须绑定新的 PR217 head；本记录的本地通过不代替新的 Actions 结果，线上状态见 [PR #217 checks](https://github.com/CarefreeSongs712/mohobot/pull/217/checks)。本轮未单独重跑独立表情包套件，推送后由该 PR CI 执行。
- 本轮按授权只修复、验证并推送原 PR 分支；不发审核评论、不自动解决讨论、不合并、不改 PR base、不关闭 #210、不部署。PR215 合入 dev 后，PR217 的 base 与组合验收仍需按原交付约定处理。
- 主工作树保持 `feat/webui-polish-20261208@92f18891f7db22be922b40485a5a8caf73217e65`，tracked/index 干净；已有工作树、报告、归档、截图和未跟踪文件保留。没有访问生产、启动真实 Bot、运行迁移或更改业务配置数据。
