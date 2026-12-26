# Issue #137 剩余三项修复验收记录

> 日期：2026-12-06（Asia/Shanghai）
> 状态：本地实现、自查修正及验收完成，已提交 [PR #214](https://github.com/CarefreeSongs712/mohobot/pull/214)（评审中）；尚未合入或部署。
> 分支：`bugfix/issue137-runtime-bounds`；基线：`555db55c4e2776e55e08feb3808a0d7c05d04c39`。
> 设计：[已批准的修复规格](superpowers/specs/2026-12-06-issue137-runtime-bounds-design.md)。
>
> 后续复检：本文保留 2026-12-06 的源码与实测记录；PR 自审新发现的 N1–N3、修复及最终源码复验见 [2026-12-07 复验记录](PR-214-RECHECK-2026-12-07.md)，不应用本文旧摘要或测试数字替代本轮结果。

## 修复结果

| 剩余问题 | 实现与边界 |
|---|---|
| 主动聊天反复更新全局 JSON | 新增独立 SQLite 状态库，按 `(bot_id, user_id)` 事务读写；普通消息、单任务和发送后记账只访问目标会话，调度查询使用到期索引。全局读取只用于启动及明确的批量维护。 |
| 已发送消息 ID 无界增长 | 同一 Bot 的 Event/API 连接共享一个窗口：最近记录起最多 7 天、每会话 2,048 个、共享连接组总计 32,768 个唯一 ID；重复登记刷新记录顺序，查询不续期；过期、容量淘汰均同步回收索引及空桶。 |
| 冷群名长期滞留 | 缓存归插件实例所有，LRU 最多 4,096 项；成功 TTL 600 秒，空值/失败/异常 TTL 60 秒。访问时清理目标过期项，最多每 60 秒触发一次全缓存过期扫描；配置切换与 shutdown 清空，旧代请求不能回填。 |

实现入口：[主动聊天存储](../plugins/proactive_chat/proactive_chat_core/state_store.py)、[主动聊天引擎](../plugins/proactive_chat/proactive_chat_core/engine.py)、[插件关闭路径](../plugins/proactive_chat/main.py)、[消息 ID 窗口](../mohobot/services/sent_messages.py)、[BotInstance 接入](../mohobot/bot_manager.py)、[群名缓存](../plugins/perception/main.py)。

主动聊天首次初始化在一个事务内只读导入旧 JSON 并写入完成标志；旧文件不删除、不覆盖，后续不再作为实时状态读写。已删除会话不会因重启再次导入而复活。每次更新的持久化 revision 与插件代次共同防止旧任务覆盖新消息，即使时间戳相同或会话经历删除重建。阻塞 I/O 和 JSON 编解码位于工作线程，调用取消后仍跟踪在途操作；关闭等待全部工作完成，取消后的存储失败明确记日志。

行为与兼容边界已经写入[根说明](../README.md)、[开发说明](DEVELOPMENT.md)和[主动聊天说明](../plugins/proactive_chat/README.md)：

- TTL 或容量淘汰后的旧消息 ID 不再单独作为“引用本 Bot”触发凭据，其他合法触发仍走原群 gate；7 天是时间上限，不保证容量压力下保留满 7 天。
- 持续空闲的群名实例可保留最多 4,096 个已过期条目，下一次访问或生命周期清理才删除，不声称后台准点回收。
- 旧 JSON 是升级前副本，并非升级后实时备份；数据库备份需停止插件/进程或使用 SQLite backup API，不能在活跃写入时只复制主数据库文件。实际升级及生产数据导入未在本次执行。

## 自查修正（2026-12-06 复检）

首轮验收后按审查标准独立复检主动聊天改动，用临时 SQLite/JSON 数据和假时钟复现出 4 个回归缺陷；均已修正并补回归用例，而非只调整测试预期。

| 编号 | 缺陷与复现 | 修正 |
|---|---|---|
| R1 | 仅修改提示词等不影响资格的配置也推进配置代次，已认领会话后续重排全部被代次守卫拒绝：行上既无 `next_trigger_time` 也无 `auto_trigger_at`，模拟推进一天发送 0 次。 | 拆分配置代次：`_config_generation` 仅在启用开关/排除名单变化时推进，仅影响发送资格；其余配置内容变化推进 `_config_epoch`。内容变化时若会话仍在跟踪，按新配置 `rearm` 重新排期；资格变化仍放弃旧任务。发送完成后的计数回写改用修订号校验，不因代次变化丢失已发送事实。 |
| R2 | `on_private_message` 排除分支删除会话无修订号/事务内重验：恢复名单后新产生的允许会话可能被旧任务删除。 | 排除分支携带配置代次，并在目标行事务内重新校验排除名单，名单已恢复则不删除。 |
| R3 | 框架在同一实例上重试启动时，`on_startup` 复用已 close 的引擎，之后永久报“状态存储已关闭”。 | `_ensure_engine(reopen=True)`：仅在启动钩子重建已关闭的状态库和引擎；tick、消息钩子不会隐式重开。 |
| R4 | 同一会话并发消息在工作线程中按提交顺序而非到达顺序落库：实测 `last_message_time` 1050→1000、`next_trigger_time` 1110→1060。 | `state_store` 为每个 `(bot_id, user_id)` 维护弱引用 `asyncio.Lock`，同一会话的读改写按协程提交顺序串行进入线程；锁随键回收，不累积历史会话。 |

新增的 9 个回归用例覆盖：配置内容变更后各 LLM 结果仍能重排、发送期间禁用/上限变更、发送期间用户回复与计数、排除删除覆盖新会话、同时间戳消息按到达顺序落库、取消调用保持顺序、锁不残留历史键、框架启动重试重建引擎。复检还确认缓存路径与真实调用链：已发送 ID 仍由 Event/API 共享存储、perception 群名缓存仍在群 gate 之前按平台开关填充、主动聊天普通链路不再全量读写状态。

## 回归与静态检查

从当前工作树字节复制 627 个允许的源文件到仓库外的临时目录，包含本次未跟踪实现文件，不使用仅含已提交版本的归档。排除业务数据、日志、本地配置（仅保留公开示例）、虚拟环境、Git 元数据及历史审查工作树；拒绝符号链接。每个独立检查使用新的源码副本，显式白名单环境与临时 HOME/TMP/cache，解释器为原开发虚拟环境 Python 3.12.3。根 pytest 设置 `PYTEST_XDIST_AUTO_NUM_WORKERS=4`。

以下均为本次实际结果，不能简单相加：专项与根 pytest 存在重复覆盖。

| 检查 | 命令或范围 | 结果 / 退出码 |
|---|---|---|
| 三个新增测试文件 | `python -m pytest -q tests/test_proactive_state_store.py tests/test_perception_cache.py tests/test_sent_message_cache.py` | 60 passed / 0 |
| 根 pytest | `python -m pytest -q -n auto --dist loadfile -o faulthandler_timeout=120 -p no:cacheprovider --basetemp <临时目录> tests --ignore=tests/test_concurrency.py` | 1,687 passed，7 warnings，79.42 秒 / 0 |
| 并发专项 | `python tests/test_concurrency.py` | ALL CONCURRENCY TESTS PASSED / 0 |
| 封禁链 | `python tests/test_ban_pipeline.py` | 14 tests，OK / 0 |
| 插件重载 | `python tests/test_plugin_reload.py` | ALL PLUGIN HOT-RELOAD TESTS PASSED / 0 |
| mock 启停 | `python tests/smoke_startup.py` | startup/shutdown OK；临时数据、无真实 sockets / 0 |
| legacy runner | 实际运行 `tests/_run_all.py`，见下方 DNS 包装 | 181 个文件 passed，0 failed / 0 |
| 表情包独立 pytest | 从完整源码副本的插件目录执行 `python -m pytest -q -rs -p no:cacheprovider --basetemp <临时目录> tests` | 654 passed，2 skipped，11 warnings，15.05 秒 / 0 |
| 改动 Python Ruff | `--isolated --select E4,E7,E9,F --ignore E402`，显式列出本次 15 个 Python 文件 | All checks passed / 0 |
| 全仓语法规则 | `python -m ruff check --isolated --select E9,F63,F7 main.py mohobot plugins review scripts tests` | All checks passed / 0 |
| 表情包独立 Ruff | 插件目录：`python -m ruff check --isolated --select E4,E7,E9,F --ignore E402 main.py meme_stealer_core tests` | All checks passed / 0 |
| 编译 | `python -m compileall -q main.py mohobot plugins review scripts tests`，仅在临时源码副本产生 pyc | 0 |
| 空白与工作区 | `git diff --check`、最终 diff/状态核对 | 0；没有提交或暂存本次改动 |

新增测试位于[主动聊天存储与竞争回归](../tests/test_proactive_state_store.py)、[消息 ID 窗口回归](../tests/test_sent_message_cache.py)、[群名缓存回归](../tests/test_perception_cache.py)。覆盖一次性导入、损坏输入、导入中途回滚重试、重启、不复活已删会话、跨实例及同会话并发、持久化 revision、防相同时间戳及删除重建竞争、关闭清理失败重试、取消调用/重复取消关闭/并发关闭、取消后错误可见性、热配置变更保持排期、排除删除竞态、同会话到达顺序、框架启动重试重建，以及缓存容量、TTL、冷项回收、引用 gate、拆分连接共享与部分/完整重连、配置与 shutdown 后在途回填。

legacy runner 按文件计数，不保证运行 pytest fixture、unittest 类或脚本 main，因此另外执行根 pytest 和上述直接入口。其市场服务测试依赖的 pytest autouse DNS fixture 不生效，实际 runner 在以下包装中执行，保留 loopback 假服务、对外部主机返回空解析结果：

```python
import ipaddress, runpy, socket
from unittest.mock import patch
real = socket.getaddrinfo

def offline(host, *args, **kwargs):
    text = host.decode() if isinstance(host, bytes) else str(host)
    if text in {"localhost", "localhost.localdomain"}:
        return real("127.0.0.1", *args, **kwargs)
    try:
        local = ipaddress.ip_address(text.split("%", 1)[0]).is_loopback
    except ValueError:
        local = False
    return real(host, *args, **kwargs) if local else []

with patch("socket.getaddrinfo", offline):
    runpy.run_path("tests/_run_all.py", run_name="__main__")
```

表情包套件依赖仓库根 `pytest.ini` 的 `asyncio_mode = auto`：首次在仅插件目录的副本中运行，异步夹具未生效导致 39 个误报失败；随后在完整源码副本的插件目录重跑即为 654 passed，代码未改动，也不作为产品缺陷记录。

明确保留的覆盖限制：

- 表情包两项跳过分别是旧提示词所需历史提交 `fbbb8483` 不可用，以及未安装可选 `umap`。原工作树执行 `git cat-file -e fbbb8483:_conf_schema.json` 同样退出 128，确认并非本次修改导致测试断言失败；跳过不算通过。未安装与本次修复无关的可选依赖。
- 源码副本没有业务歌曲数据库，因此原有真实歌曲数据库可选路径未覆盖。
- 部分现有测试启动 loopback HTTP/WS 假服务；本次没有 OS 级网络隔离，不能把整套测试称为“完全禁止网络”。未使用生产配置、真实密钥或业务数据。
- 没有生产 RSS、长时间真实负载、真实 QQ/LLM、物理断电或进程强杀恢复实测。事务故障用可控异常和临时数据库验证，不代替实际部署验收。

## 规模基准

可重跑入口：[benchmark_issue137.py](../scripts/benchmark_issue137.py)；完整原始数据、源文件哈希与测量说明：[JSON 结果](benchmarks/2026-12-06-issue137-runtime-bounds.json)。

```bash
.venv/bin/python -B scripts/benchmark_issue137.py \
  --sessions 1000,5000,10000 --waves 10 --warmup 2 --progress
```

环境为 Linux x86_64、Python 3.12.3、SQLite 3.45.1、16 个逻辑 CPU。基线引擎来自提交 `555db55c4e2776e55e08feb3808a0d7c05d04c39` 的确切源码，依赖使用当前工作树，不宣称比较两个完整发行版。每档 8 并发，涉及 4 个 Bot、每 Bot 2 个用户；预热 2 轮、计时 10 轮，共 80 次更新，额外 8 次独立结构探针。计时期间源文件未变化（engine.py `9d6096c9…`、state_store.py `7497ba3e…`）。下表为修正完成后在与全量验证错开的独立时段重跑的结果；机器负载会影响绝对延迟（同代码在并发执行验证时重跑，旧实现基线会明显更高），因此只比较同一轮内的新旧相对关系，不做跨机或生产延迟承诺。

下表单位均为毫秒；p95 使用 nearest rank。心跳记录 1 ms sleep 之外的非负延迟，不做追赶计时。

| 总会话数 | 旧更新 median / p95 | 新更新 median / p95 | 旧心跳 p95 | 新心跳 p95 |
|---:|---:|---:|---:|---:|
| 1,000 | 58.219 / 119.242 | 23.334 / 109.211 | 10.401 | 0.548 |
| 5,000 | 208.481 / 372.094 | 23.389 / 109.071 | 32.585 | 0.695 |
| 10,000 | 379.650 / 678.888 | 23.442 / 109.378 | 60.526 | 0.510 |

| 总会话数 | 每次更新编解码的会话对象：旧 → 新 | `wchar` 字节/更新：旧 → 新 | `write_bytes` 字节/更新：旧 → 新 |
|---:|---:|---:|---:|
| 1,000 | 1,000 → 1 | 310,726 → 13,901 | 311,296 → 22,528 |
| 5,000 | 5,000 → 1 | 1,554,726 → 13,901 | 1,556,480 → 22,528 |
| 10,000 | 10,000 → 1 | 3,109,726 → 13,901 | 3,112,960 → 22,528 |

结构探针独立于计时与 I/O 采样：已存在目标会话的每次更新执行 1 次会话 SELECT、1 次会话 UPSERT，仅解码/编码该会话；另有 revision 元数据 SELECT/UPDATE 和事务 BEGIN/COMMIT，共 6 条语句、2 行逻辑变更（含元数据）。所有冷会话内容保持一致，当前实现的旧 JSON 内容、大小和 mtime 均未改变，探针的 target-only 断言通过；到期查询计划命中两项 partial index。查询计划还包含对已选中结果的临时排序，不宣称完全没有排序工作。

I/O 取自 Linux `/proc/self/io`，范围包括本进程工作线程；`wchar` 是系统调用记账，`write_bytes` 是内核存储 I/O 记账，受缓存、文件系统和延迟回写影响，都不是物理设备/生产指标。未强制额外 checkpoint；实际更新内部的提交、逐操作开关连接及隐式 checkpoint 包含在测量中。SQLite 使用 WAL，独立诊断连接看到 synchronous=2、页大小 4,096、wal_autocheckpoint=1,000；其持久性设置与旧 JSON 不同。

初始化、导入、预热、正确性读取、结构追踪、诊断连接和关闭不在计时范围。只重复更新固定的 8 个目标会话，未测 LLM 生成或真实消息投递；这些结果说明单会话持久化不再随全局会话 JSON 大小线性放大，不外推生产吞吐或固定延迟承诺。

## 交付状态

本次三项剩余问题均有实现、自查修正、专项回归和本地验收证据。历史已交付的五项优化未重写，history/contexts/完成轮次数据库未改动；保留原 AGPL 插件许可与发送管线。已有未跟踪审查文件及审查工作树未清理。

实现与验收记录已随 PR #214 提交评审；合入、发布、生产升级和生产数据迁移需另行授权，不能把本地通过等同于已经发布或生产数据已经迁移。Issue #137 状态未变更。
