# Issue #228 后续：封禁事务恢复与取消安全

> 状态：已实现·已合入（dev） · 日期：2026-12-29 · 交付：[PR #246](https://github.com/CarefreeSongs712/mohobot/pull/246)（2026-12-31 合入并关闭 #228）

## 背景与目标

PR #246 首轮修复了封禁名单损坏时的 fail-closed、条件写入、事务意图标记、恢复校验与串行化。维护者随后在当前 head `865752251b6104aa7bc75c8df7a1950367fa71af` 报告 1 项 P1、4 项 P2、1 项 P3。本设计只闭环这些反馈：在恢复失败、任务取消、外部并发改写和 Windows 持久化边界下，不静默丢封禁数据，不把状态不确定的名单标成健康，也不让新增测试在 Windows 假绿/假红。

不在范围内：重构封禁数据格式、改变封禁优先级或命令语义、跨进程事务协调、改变生产配置/数据、合并 PR 或部署。

## 事务与恢复设计

### 1. 恢复最终提交与目录补偿同属一个事务

- 现有 `restore_transaction()` 在 `_restore_persona_data()` 完成目录替换、`post_restore` 校验后，才在外层调用 `_finish_transaction()`；最终 journal/active-marker 收尾失败会返回 500，却已丢失旧目录。
- 将封禁事务最终提交作为 `_restore_persona_data(..., post_restore=...)` 保护区内的最终回调/提交回调执行。只有恢复目录已替换、名单 schema/缓存已校验、最终健康记录写入且活动标记清除均成功，函数才返回成功。
- 最终提交失败时，沿用该函数已经保存的目录快照恢复原 `data/ban` 树并同步目录/普通文件；保留 active/degraded 标记并返回失败。若目录补偿自身失败，明确记录双重失败并继续 fail-closed。不得让旧状态快照把磁盘 active 标记清掉。
- 正常恢复仍只在全部步骤成功后返回 200；模拟 `_finish_transaction() == False` 与底层健康写/活动标记清理 `OSError`，断言旧的四份名单字节/缺失状态均恢复、响应非 200、重启 fail-closed。

### 2. 单文件取消与事务标记

- `BanStore._write_payload()` 的 `json_write_if_unchanged()` 会排空不可取消的线程写入；收到 `asyncio.CancelledError` 后，应核对目标路径版本是否仍等于写入开始时的 `expected`。
- 若事务由该单文件调用创建（`owns_transaction`）、旧文件未变且 durable marker 可成功收尾，则更新/保留原可信状态、写 healthy 并清除 active marker，然后重新抛出取消。这样普通取消不遗留下一次重启才发现的悬空事务。
- 如果目标签名变化、成为符号链接、无法确认状态，或 marker 收尾失败，则写入/保留 fail-closed 降级标记，再重新抛出取消。若该方法处于外层多文件事务（`owns_transaction=False`），由外层 `_write_many()` 负责补偿和最终收尾，不得提前结束外层事务。
- 使用真实临时文件条件写 API 的阻塞线程/fsync 栅栏测试 `upsert` 和 `delete` 取消；验证取消传播、文件字节不变、healthy 与 active 标记状态正确、当前实例及新建实例均可继续写入。另覆盖签名不确定/marker 失败时重启 fail-closed。

### 3. 多文件回滚保护事务期间的外部创建/替换

- `_write_many()` 在事务开始时记录路径是否存在；对原本缺失文件，前向写入成功后保留它实际生成的完整签名。
- 回滚删除该新建文件前，获取与 `file_store.json_write_if_unchanged()` 共用的同路径进程内锁，并再次计算完整签名（含 SHA-256）；仅当它仍等于本事务写入的候选签名且目标不是符号链接时，执行 unlink 并同步父目录。
- 若内容被外部改写、路径被替换为符号链接、读取/删除/同步失败，保留该路径，标记回滚失败并进入持久 fail-closed 降级；不得以健康状态结束事务。此保证仍限单进程锁契约，不宣称跨进程互斥。
- 新增原本缺失的路径在回滚前被外部创建合法名单、同长度替换、符号链接替换的用例，断言外部对象保留且进入降级；无外部变更时仍能删除本事务新建文件并恢复 healthy。覆盖 `reset_user()` 与 cleanup 至少各一条可达路径。

## 备份输入与 Windows 持久化

### 4. 拒绝备份携带旧事务标记

- `_validate_restore_payload()` 对 `ban/` 目录拒绝 `.transaction-degraded` 与 `.transaction-degraded.tmp`（以及当前实现识别为事务状态的其他内部标记）；返回 400，现有运行目录字节不变、原降级状态保留。
- 这些事务标记不作为“向前兼容的辅助文件”恢复，不计入 `restored` 文件数。只对名单和非保留辅助文件维持现有规则。
- 分别构造合法名单加 `.transaction-degraded`/`.transaction-degraded.tmp` 的 zip 用例，断言恢复被拒绝且未替换旧名单；正常合法恢复后应不降级、文件状态健康并允许后续写入。

### 5. Windows 恢复树持久化

- `_fsync_tree()` 在所有平台跳过符号链接，但逐个打开并 `os.fsync()` 每个普通文件；目录 fsync 继续只在支持的 POSIX 平台执行。
- 任一普通文件 fsync 失败必须抛出，使恢复事务走目录补偿并保持 fail-closed marker；不得把未完成文件同步的树提交为 healthy。
- 用跨平台 spy 断言 N 个普通文件至少 N 次文件 fsync；用文件级 fsync 注入失败验证恢复未成功、旧目录恢复、事务保持 fail-closed。真实掉电/内核崩溃不作为本地可验证条件，作为剩余环境风险如实记录。

## 回归测试修正

- `test_directory_fsync_failure_restores_original_and_propagates`：POSIX 分支继续验证目录 fsync 失败、恢复旧字节并抛补偿异常；Windows 分支不模拟不存在的目录 fsync，改验证文件 fsync/替换顺序与成功结果。平台差异需显式断言，不能 skip 整个相关文件。
- `test_uncertain_single_file_rollback_marks_store_degraded`：不要按全局 fsync 调用序号注入错误（会在事务 marker 阶段提前失败）。在 `json_write_if_unchanged()` 的真实写入/回滚阶段设置局部故障栅栏，显式断言 JSON 写入器已进入且产生 `JsonWriteRollbackError`，随后验证 active marker、重启降级和写入拒绝。
- 所有测试只用临时目录和合成名单；不启动机器人、不访问生产、不改真实 `data/`。

## 验收标准

1. 维护者列出的 P1、4 项 P2 与 P3 测试问题均有明确回归用例。
2. 定向封禁测试（`test_ban_corruption.py`、`test_ban_restore.py`、`test_ban.py`、`test_ban_pipeline.py`、`test_concurrency.py`、`test_data_management.py`、`test_panel_restore_lifetime.py`）在 Linux/WSL 通过；Windows 实际环境运行可用的封禁存储/恢复回归，尤其验证 fsync 和取消分支。
3. 改动文件 Ruff、相关文件 compileall、`git diff --check` 全通过；失败必须调查，不能把环境故障报作代码通过。
4. PR #246 更新后的 CI 全绿；随后于 2026-12-31 合入 `dev` 并关闭 #228。该交付未表示生产部署；当前目标分支状态以 GitHub 为准。
5. 每个最终报告列出实际命令、退出码、未执行的平台/场景和剩余风险。

## 失败语义与关键决策

- 只有数据写入、名单校验、健康记录持久化与活动标记清理都成功，才报告恢复成功。
- 对外部更新/符号链接/无法确认的回滚状态，优先保留外部文件并 fail-closed；不得为追求“回滚成功”无条件删除未知版本。
- 取消始终向调用者传播；先完成必要的线程排空和受保护补偿，不能吞掉取消。
- 不扩展 `file_store` 为通用事务系统；只复用其已有路径锁和签名机制，以满足封禁单进程并发契约。
