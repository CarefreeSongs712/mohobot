# #210 关键词编辑器本地验收记录

> 日期：2026-12-07（Asia/Shanghai） · 本记录描述提交 PR 前的本地验收。
> 分支：`feat/issue210-keyword-editor` · 验收时 HEAD/基线：`1bd570316d7d8d7aead84dc0e08359967b71f283`。
> 交付更新：维护者追加授权后，已提交 [PR #215](https://github.com/CarefreeSongs712/mohobot/pull/215) 至 `dev`，状态为待评审；下列本地测试数据与基线保持原口径。

## 1. 交付范围

本次完成 #210 的独立 S1 关键词编辑单元：Bot 配置页使用可新增、改名、删除、清空及上下排序的表格；回复可多行编辑，数字形关键词保持显示顺序。通过既有 Bot 配置接口增加有序 entries 和同 Bot 基线，在共享 PersonaService 的 service → file 锁内重读、比较并整体替换关键词字典；磁盘继续使用原有配置布局及临时文件原子替换。

其他 Bot 字段按补丁合并，未提交或未知字段保留；关键词内容或顺序冲突时整次拒绝写入。草稿、错误定位、未知结果回读、保存中继续输入和 Bot 身份隔离均有回归。缺少协议、共享服务或历史字段类型不兼容时明确只读，不用空表格覆盖原配置。

**K1 关键词运行时仍未接通，整个 #210 尚未完成。** 插件通用 schema、敏感字段协议、插件私有配置、消息主链与业务数据未在本单元中修改。本地验收阶段没有提交、推送、创建 PR、合并或部署；此后仅按维护者授权提交了上述 PR，未合入或部署。

规格见[有序关键词编辑规格](../superpowers/specs/2026-12-07-issue210-keyword-editor-design.md)，操作见[管理员参考](../ADMIN.md#在面板逐条编辑-bot-关键词)，插件作者边界见[作者要求](../PLUGIN-AUTHORING.md#51-bot-关键词编辑与插件配置的边界)。完整命令参数、源码 SHA256、逐项浏览器结论、选定请求正文和截图哈希保存在[机器可读证据](2026-12-07-issue210-keyword-editor.json)。

## 2. 审查修复与回归

| 发现 | 修复和证据 |
|---|---|
| Bot1 PUT 挂起，切到 Bot2 又切回 Bot1，完成后保存按钮仍不可用 | 最终刷新按当前草稿身份判断；DOM 覆盖成功、409 和未知回读三个结果。真实鼠标操作确认不能重复提交，返回后可继续保存，Bot2 草稿与服务端值不受影响 |
| PersonaService 在文件锁前读取 Bot 配置，可能遇到合法同文件 writer 的半截 JSON | 锁前只做路径组件校验，身份、人设与配置读取留在锁内。真实 `_get_lock` 屏障覆盖关键词提交、陈旧基线和普通补丁三个场景；不以 sleep 猜测竞态 |
| HTML textarea 解析会吞掉开头 LF，普通 input 也无法保留多行历史关键词 | 生成空控件后用 `.value` 回填，多行关键词使用 textarea；真实 Firefox 验证首 LF 与 HTML 样文本保持文字。原始 CR/CRLF 存于草稿，未编辑字段在重排或无关编辑时原样提交；主动编辑字段按浏览器 LF 保存并提示 |

前两项均先新增回归，观察旧实现失败后修复；没有放宽断言或绕过写入服务。首轮完整检查另发现一处 `typing.Any` 未使用导入，移除后在最终源码上重新跑完全部 12 项检查。

[服务/API 回归](../../tests/test_keyword_editor.py)包含 29 个独立 unittest 方法和 1 个 legacy runner 桥；[DOM 回归](../../tests/test_keyword_editor_webui.py)执行实际面板脚本及 Node 语法检查，覆盖保存快照、晚到响应、无改动不提交、错误焦点和原文保真。没有修改共享 DOM 模型来让所有页面改变行为。

## 3. 隔离方式和最终检查

使用 Python **3.12.3**、pytest **8.4.2**、pytest-xdist **3.8.0**、Ruff **0.17.0**、Node **v22.23.5**；浏览器依赖 websockets **17.2**。

最终运行冻结了 **622 个输入文件**：已跟踪文件的当前工作区字节，加显式列出的新 helper、两份测试和规格。排除真实配置、data、logs、虚拟环境、Git 元数据和旧审查工作树。每一检查使用独立副本及 HOME/TMP/cache，环境采用白名单，不继承代理变量；pytest 使用四个 worker。结束时全部被冻结的 Python/JS/HTML/CJS 与工作区逐一比较，无源码漂移。622 是当时冻结输入数，不是最终交付或已跟踪文件数；最终文档与证据在此后整理。

四文件专项命令：

```bash
PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -B -m pytest -q -p no:cacheprovider \
  tests/test_keyword_editor.py tests/test_keyword_editor_webui.py \
  tests/test_persona_service.py tests/test_persona_webui.py
```

结果：**68 passed，1 warning，退出 0**。该专项在移除未使用导入前运行，最终完整 pytest 随后覆盖了清理后的源码。专项、完整 pytest 与 legacy runner 有重叠，不相加为独立用例数。

以下为最终隔离检查，**12/12 退出 0**；耗时为驱动测得的墙钟秒，不是性能基准。

| 检查 | 结果 | 秒 |
|---|---|---:|
| 根 pytest（单独排除并发文件，随后补跑） | 1658 passed，7 warnings | 73.148 |
| 并发专项 | 退出 0 | 3.423 |
| 封禁主链 | 14 tests，OK | 0.566 |
| 插件重载脚本 | 退出 0 | 0.716 |
| mock 启停 | 退出 0，无真实服务/机器人启动 | 2.723 |
| 实际 legacy runner | 180 个文件通过，0 失败 | 211.569 |
| meme 独立 pytest | 654 passed，2 skipped，11 warnings | 15.302 |
| 修改文件 Ruff（E4/E7/E9/F，忽略既有 E402 约定） | 通过 | 0.065 |
| 仓库 Ruff（E9/F63/F7） | 通过 | 0.115 |
| meme 独立 Ruff | 通过 | 0.115 |
| compileall | 退出 0 | 1.618 |
| 提取实际面板内联脚本后 node --check | 退出 0 | 0.115 |

完整命令数组在机器证据中保留。本机原始运行目录是 `/tmp/mohobot-issue210-final-zi40t67y`；完整驱动的绝对位置及 SHA256 同时记在机器证据中。临时目录可能被系统清理，仓库内证据只保留紧凑结果、选定正文及截图，不承诺永久保存原始日志或临时脚本。

legacy 使用真实 `runpy.run_path("tests/_run_all.py", run_name="__main__")`，仅将非回环 DNS 解析结果置空；回环解析与本地 mock 通信保留。未替换业务方法，未省略 runner，也未连接真实外部服务。复跑完整套件应先建立无业务数据副本，并清除继承的代理环境；不要直接让历史测试使用工作区的相对 `./data`。

meme 的两个跳过项明确不算通过：

- `tests/test_workflow_redesign.py:163`：隔离副本无 Git 历史，`git history unavailable`。
- `tests/test_workflow_redesign.py:247`：未安装可选 `umap`，`No module named 'umap'`。

根 pytest 的七条警告来自既有 Pydantic class Config 与 websockets 关闭状态属性弃用；meme 的十一条来自既有 Pillow `getdata` 弃用。本次没有升级依赖或屏蔽这些警告。

## 4. 真实 Firefox 验收

使用已安装 Firefox **160.0.1** 的原生二进制和 WebDriver BiDi，运行实际面板 HTML；1280×900 桌面与 390×844 窄屏均有截图。每次运行使用临时 profile、HOME 和 XDG 目录；监听临时回环 HTTP/BiDi 端口，结束后验证端口关闭及专属进程组回收。

**34/34 项通过，退出 0**。只替换全局 `api` 为内存假响应，保留实际 `apiJSON`、`personaReadJSON`。真实指针、键盘、Tab 与按钮操作覆盖：

- 数字键顺序、多行回复、新增/移动/删除/清空，未编辑时不发 PUT。
- 空白和重复行校验、服务端行错误焦点、HTML 样文本不执行、390px 控件不横向越界。
- 409 保留草稿、只读对照和显式采用最新基线；晚到 GET、保存期间后续输入、未知结果只回读不重复写。
- Bot1 PUT 挂起后切走再切回，完成后恢复按钮；继续编辑并保存，Bot2 草稿和服务端状态独立。
- 实测原生控件的 LF/CR/CRLF 行为；首 LF 加字、重排与保存的请求正文精确相等；历史 CR 与多行关键词在无改动、重排和无关编辑时保留原始值。

源码 SHA256 在读取、浏览器实际使用及结束时一致：

```text
aca503fd8d1899cec770bc4a9c4821366000e459d3470780443f1aef7458d4fc
```

本机原始报告为 `/tmp/mohobot-issue210-real-firefox-zABYyf1o/final/report.json`，两段实际 harness 的位置与哈希记录于机器证据。网络记录没有真实 API HTTP 请求；没有使用真实凭据、OneBot、LLM 或业务文件。此次只实测 Firefox，没有将结果外推为 Chromium/WebKit 已通过。

[桌面截图](2026-12-07-issue210-desktop.png) · [窄屏截图](2026-12-07-issue210-narrow.png)

## 5. 尚未覆盖及后续

- K1 接线、通用插件控件、插件字段冲突协议与敏感字段交互仍由 #210 后续单元处理，不能据此关闭整张 issue。
- 草稿只在当前页面内存中保留，不提供刷新后恢复或跨浏览器持久化；主动编辑含 CR 的字段遵循浏览器 LF 规则。
- 文件锁仅协调同一进程内遵守同一锁协议的写入者，不能替代外部进程写配置的协调措施。
- 本记录的本地验收未运行生产验收、真实账号消息、远程 CI 或部署测试；PR 的远程 CI 另行查看评审平台，不能把本地结果当作远程结果。未合入或部署。
