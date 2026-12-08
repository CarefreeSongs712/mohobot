# 私聊主动聊天 (proactive_chat)

bot 在私聊中按随机窗口主动发起消息的插件。机制与默认提示词移植自
[AstrBot 插件 astrbot_plugin_proactive_chat](https://github.com/Pancakes-Labs/astrbot_plugin_proactive_chat)
(v1.2.6, DBJD-CR), 适配 mohobot 的消息管线与插件体系。

## 许可证

由于移植了上游插件的机制与提示词文案, 本插件遵循 **AGPL-3.0** 许可发布
(见本目录 [LICENSE](LICENSE))。若 mohobot 对外分发或仅提供网络服务,
本插件部分（含对其的修改）需按 AGPL-3.0 公开对应源码。

## 行为模型

- **自动跟踪**: 用户与 bot 的每条私聊都会登记会话并重排调度; `exclude_users` 名单内的用户不参与, 已跟踪会话随之移除。
- **随机窗口**: 用户发言 → 未回复计数归零 → 在 `[min_interval_minutes, max_interval_minutes]` 内随机取点排下一次主动消息; 发送成功后计数 +1 并排下一窗口。
- **打扰控制**:
  - 免打扰时段 `quiet_hours`(如 `23-7`, 支持跨天): 到期任务跳过并重排;
  - 连续 `max_unanswered_times` 次未回复: 暂停, 用户回复后归零恢复;
  - LLM 生成期间用户来新消息: 丢弃本次生成结果(用户已在对话, 不抢话)。
- **LLM 自主决策**(`enable_llm_choice`, 默认开): 到期触发时模型结合上下文/时间/未回复状态自主判断——
  只输出 `[SKIP]` 表示"此刻不合适"(本次不发、不计数、正常重排);
  只输出 `[PAUSE]` 表示"对方不希望被打扰"(暂停该会话, 对方回复后自动恢复)。
  判断指令为服务端固定段, 自定义提示词不影响协议; 固定次数上限仍作硬保底。
- **LLM 自主排期**(`enable_llm_schedule`, 默认开): 模型可在回复末尾输出
  `[SCHEDULE: YYYY-MM-DD HH:MM]`(北京时间), 把下一次主动消息安排到未来某天/某个时刻
  (例如明天 18:00), 最远 `max_schedule_days` 天。只有标记时本轮不发正文; 标记前有正文时
  先发正文、再按标记时间排期。排期不能早于 `min_interval_minutes`（更早会顺延到下限），
  自动避开免打扰时段；标记支持括号内补充说明和同种括号嵌套，非法/过期/超期标记忽略。
  协议同时提示"同一次主动任务尽量不超过 2 条消息", 仅作提示词参考, 不硬性限制条数。
- **冷启动**: `enable_auto_trigger` 开启时, 启动后静默 `auto_trigger_after_minutes` 分钟且无消息的已跟踪会话自动补建一次任务。
- **封禁检查**: 确认已封禁的会话移出跟踪；查询暂时失败时本轮不生成/不发送，保留会话并延后一个轮询间隔重试，不覆盖期间用户来信产生的新排程。
- **重启恢复**: 调度状态持久化于 `data/proactive_chat/state.sqlite3`; 重启后到期任务照常触发, 停机期间已过期(>60s)的任务清理不补发, 交由自动触发或用户下一条消息重建。
- **增量状态**: 普通私聊与单任务只读写对应 `(bot_id, user_id)` 行，轮询通过到期时间索引取任务；SQLite 和 JSON 编解码放在线程中执行。启动/停用维护可以遍历全部会话。每次状态变更有递增修订号，即使新来信时间戳相同、会话删除后重建，旧生成任务也不能覆盖新排程或增加其未回复计数。
- **配置与并发一致性**: 同一会话的读改写按消息到达顺序串行提交，生成后/发送前的所有权读取也等待此前接收的来信写入提交，不能从 WAL 旧快照误判用户尚未回复；不同会话可独立读取。配置变化后丢弃旧生成内容，仍被允许的会话按新配置重新排期；为其他用户修改排除名单，不会丢失本用户的来信登记或后续排期。目标用户资格在事务内重验，真正被排除的用户不重排，旧删除不会移除恢复名单后新建的会话；全局停用后重新启用也不复活停用前的任务。框架重试启动已关闭的插件时重建状态库，不复用已关闭实例。

### 旧状态兼容与备份

首次访问数据库时，在同一事务中导入旧 `data/proactive_chat/state.json` 并写入初始化标志；旧文件保留原样，之后不再读写，也不双写。删除的会话不会因重启再次从旧文件导入。旧 JSON 损坏、格式/版本不支持或导入失败时报告错误并回滚，不会静默清空或标记导入成功；修复原文件后可重试。此导入只涉及插件自己的调度状态，不涉及 history、contexts 或对话轮次数据库。

备份与恢复应先停用插件并等待关闭完成，再复制 `state.sqlite3`；在线备份须使用 SQLite 备份接口，不能只复制活跃数据库主文件并遗漏 WAL。不要把保留的旧 JSON 当作实时备份，也不要手工删除数据库来触发重新导入；如需回退或修复，先另行确认操作和备份。关闭插件会等待在途数据库工作完成。

## 与被动回复的关系

主动消息的 LLM 就绪检查与普通聊天共用 provider 解析，支持全局 provider、Bot 覆盖及旧配置回退。

主动消息生成走 `llm_service.chat`(合成私聊事件, 人设/上下文/工具与被动回复一致);
发送走 `MessageHandler.send_proactive_reply`, 分段、段间延迟、TTS 标注与语音合成
完全跟随 bot 现有配置; 上下文回写只追加 assistant 一条, 主动提示词当轮生效、不落盘。

## 配置

全部配置见 Web 面板 → 插件 → proactive_chat → ⚙️ 配置(schema 驱动, 保存即热生效):

| 配置 | 默认 | 说明 |
|---|---|---|
| `enable` | true | 总开关 |
| `min_interval_minutes` / `max_interval_minutes` | 30 / 600 | 随机触发窗口(分钟) |
| `quiet_hours` | `1-7` | 免打扰时段(24h, 支持跨天) |
| `max_unanswered_times` | 4 | 连续未回复上限(0 不限制, 作硬保底) |
| `enable_llm_choice` | true | 触发时允许 LLM 自主决定发送([SKIP]/[PAUSE]) |
| `enable_llm_schedule` / `max_schedule_days` | true / 7 | 允许 LLM 用 `[SCHEDULE: YYYY-MM-DD HH:MM]` 排期下次主动消息, 最远 7 天 |
| `proactive_prompt` | (内置模板) | 主动开口提示词, 占位符 `{{unanswered_count}}` / `{{current_time}}` |
| `exclude_users` | [] | 排除用户 QQ 列表 |
| `enable_auto_trigger` / `auto_trigger_after_minutes` | false / 5 | 启动后静默自动补建任务 |

## 结构

```
proactive_chat/
├── main.py                  # 插件装配: 钩子转发 + 服务注入
├── _conf_schema.json        # 配置 schema(面板表单)
├── LICENSE                  # AGPL-3.0
└── proactive_chat_core/
    ├── engine.py            # 引擎: 调度/生成/发送/收尾
    ├── state_store.py       # 单会话 SQLite 事务/只读旧状态导入/修订号
    └── schedule.py          # 纯函数: 免打扰判断/随机窗口/提示词渲染
```
