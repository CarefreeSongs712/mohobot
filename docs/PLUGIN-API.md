# 插件 API 与清单

> 上架审核要求（清单之外的强制项、CI 基线、发布与索引流程）见[社区插件制作与提交要求](PLUGIN-AUTHORING.md)；市场操作见[插件市场使用指南](PLUGIN-MARKET-GUIDE.md)。

## 目录约定

内置插件放在主仓库 `plugins/`，从市场安装的插件放在 `data/plugins/{name}/`。内置插件支持单文件和目录两种形态；市场安装统一使用目录形态，包根必须包含 `metadata.yaml`（或 `metadata.yml`）。入口类字面名为 `Plugin`，默认入口是包根下的 `main.py`，也可在清单中指定 `entry: src/worker.py` 这样的包根相对路径。

目录插件从包根读取 `_conf_schema.json`，不会读取嵌套入口目录里的同名清单或 schema。插件自身模块的导入根仍是包根。内置单文件插件不读取同级清单；若有同级 `_conf_schema.json`，仍从同级读取。

外置插件仓库推荐结构：

```text
mohobot-plugin-demo/
  metadata.yaml
  main.py
  _conf_schema.json     # 可选
  requirements.txt      # 可选
  README.md
  LICENSE
  tests/
```

## metadata.yaml

```yaml
name: demo
author: CarefreeSongs712
display_name: 演示插件
version: 1.0.0
description: 一句话说明
repo: https://github.com/CarefreeSongs712/mohobot-plugin-demo
license: MIT
api_version: 1
mohobot_version: ">=0.1.0"   # 可选，PEP 440
entry: main.py                # 可选，默认 main.py
tags: [demo]                  # 可选
logo: logo.png                # 可选
```

- `name` 匹配 `^[a-z][a-z0-9_]{1,63}$`，安装目录使用该名称。
- `author` 必须是 GitHub 登录名；`plugin_id` 为 `author/name`。
- `api_version` 与宿主 `mohobot.api.api_version` 必须相同。
- `repo` 只接受 `https://github.com/{owner}/{repo}`。
- 已安装插件的包根缺少清单，或安装目录名与清单 `name` 不一致，都会在执行入口前拒绝加载。

## 导入边界

外置插件应只导入 `mohobot.api`，不要导入 `mohobot` 其他子模块。这是发布约定，当前加载器没有 import 守卫。`mohobot.api` 当前导出：

- 事件模型：`Event`、`MessageEvent`、`GroupMessageEvent`、`PrivateMessageEvent`、`NoticeEvent`、`MetaEvent`、`RequestEvent`、`MessageSegment`
- CQ 工具：`build_cq_code`、`parse_cq_code`、`extract_plain_text`、`extract_at_targets`
- 文件 I/O：`json_read`、`json_write`、`json_update`、`JSONLWriter`、`ensure_dir`。`json_write` 是就地截断写，不保证进程崩溃时的原子性；关键数据请自行使用临时文件加 `os.replace`。
- 消息归属：`Sender`、`SentMessageClaims`、`message_signature`
- 媒体与文本：`extract_image_urls`
- 封禁：`BanStore`、`UserDataList`、`UserDataModel`
- LLM：`LLMTool`、`registry`、`tool_schema`、`LLMDiagnostic`
- 渲染与时间：`render_info_card`、`render_help_card`、`find_cjk_font`、`format_duration`、`TZ_UTC8`、`now_utc8`、`format_utc8`
- 状态卡颜色：`status_card` 颜色常量与 `usage_color`
- `logger`

## 生命周期钩子

同步钩子按普通函数调用；以下钩子必须声明为 `async def`（加载时校验，错误声明会拒绝加载）：

`on_message`、`on_message_observed`、`on_notice`、`on_meta`、`on_request`、`on_perception`、`on_tick`。

`on_config_update(config)` 必须同步；`interval_sec` 必须是正数，配合 `on_tick` 使用。

群控策略钩子 `group_llm_excluded(group_id) -> bool` 与 `group_disabled(group_id) -> bool` 同样必须同步（加载时校验），读取插件最新 `plugin_config`。前者只让该群跳过 LLM 聊天链（含 ping），命令/插件仍可用；后者在入站归档后跳过该群全部事件并在传输层禁止向该群发送消息，查询与私聊不受影响。多个启用插件任意一个返回 `True` 即生效；未实现该钩子的插件不受影响。

`on_startup`、`on_shutdown` 的异步执行上限为 30 秒；超时会被取消并记录错误，不会阻塞其它插件加载或关闭。

## 注入

在插件类上声明以下 `@classmethod`。冷启动与热重载均在 `on_startup` 前注入宿主引用；冷启动在 WebSocket 开始监听前完成插件激活。未启用的可选服务不会注入，此时插件仍需处理缺失引用。有 WebSocket 服务的引用不代表已有 Bot 连接。`on_startup` 失败的候选不会接收事件或启动周期任务，错误会保留在插件状态中。

`inject_ws_server`、`inject_bot_manager`、`inject_data_dir`、`inject_plugin_data_dir`、`inject_anysearch_client`、`inject_llm_service`、`inject_emotion_manager`、`inject_context_manager`、`inject_persona_service`、`inject_message_handler`、`inject_task_supervisor`、`inject_song_matcher`、`inject_admin_ids`。

`inject_plugin_data_dir` 传入 `data/plugins_data/{name}/`，插件私有数据写这里。配置仍然通过 `plugin_config` 读取，存档在 `data/plugins_config/{name}.json`。

## 配置保存与热应用

面板只提交实际改动的字段。宿主按 schema 过滤和转换，再把明确提交的叶子合并到最新存档；省略的字段和存档中未声明的键保持不变。启动和面板读取使用同一份规则生成生效视图（schema 默认值加转换后的存档字段），普通读取不重写存档。

保存和重载、启停共用生命周期锁。写盘成功后，宿主原地更新活动插件的 `plugin_config` 顶层字典并将其传给同步的 `on_config_update(config)`；嵌套引用不保证保留。回调异常不会撤回已完成的磁盘写入。插件自行维护派生缓存时应在回调里刷新；插件自己的读改写使用 `json_update`，不要在持文件锁时调用宿主生命周期接口。

`POST /api/plugins/{name}/config` 仍接收 `{ "data": { ... } }`。成功响应包含 `status: "ok"`、生效快照 `config` 和应用状态 `application`：`applied` 已热应用，`not_running` 已保存但未热应用，`apply_failed` 已保存但回调失败，`unchanged` 无可写字段且未写盘。宿主停止接纳时返回 409。

## 热重载

`PluginSystem.reload_plugins()` 全量重载，`reload_plugin(name)` 只重载一个插件。重载会：

1. 停止该插件周期任务并调用 `on_shutdown`；
2. 从 `sys.modules` 移除插件模块与子模块；
3. 移除插件加入的 `sys.path` 并清理 `__pycache__`；
4. 重新导入、校验钩子、注入引用并启动周期任务。

插件不得在导入阶段启动不可取消的后台任务；需要后台任务时使用注入的 `TaskSupervisor`。

插件创建的任何任务都会被归一到 `plugin:{name}:{owner}`；不传 owner 时默认值为 `application`，实际归属为 `plugin:{name}:application`。插件重载和进程退出都会取消整个 `plugin:{name}` 命名空间下的任务，因此不要在插件任务之外依赖跨重载存活的后台协程。`cancel_owner`/`cancel_owner_prefix` 使用同一套映射。
