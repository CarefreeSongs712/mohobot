# 插件市场

> 读者入口：安装/更新/卸载/换源与排障的操作说明见[插件市场使用指南](PLUGIN-MARKET-GUIDE.md)；社区插件制作与上架要求见[社区插件制作与提交要求](PLUGIN-AUTHORING.md)。本文描述索引与来源、事务与恢复、面板接口等机制。

## 索引格式

官方索引仓库为 `mohobot-plugin-index`，入口 `index.json`：

```json
{
  "$meta": {"schema_version": 1, "name": "mohobot-plugin-index", "updated_at": "2026-11-21"},
  "plugins": {
    "CarefreeSongs712/demo": {
      "author": "CarefreeSongs712",
      "name": "demo",
      "display_name": "演示插件",
      "version": "1.0.0",
      "description": "一句话说明",
      "repo": "https://github.com/CarefreeSongs712/mohobot-plugin-demo",
      "download_url": "https://github.com/CarefreeSongs712/mohobot-plugin-demo/releases/download/v1.0.0/demo-1.0.0.zip",
      "sha256": "<64 位十六进制>",
      "api_version": 1,
      "mohobot_version": "",
      "license": "MIT",
      "tags": ["demo"],
      "updated_at": "2026-11-21"
    }
  }
}
```

`plugins` 的键必须等于 `author/name`；`sha256` 必填；`repo` 只允许 GitHub HTTPS。

## 来源

- 官方源固定为 `https://raw.githubusercontent.com/CarefreeSongs712/mohobot-plugin-index/main/index.json`，只读。
- 自定义源保存在 `data/plugin_registries.json`，可增删，禁止覆盖或删除官方源。
- 源新增/删除成功但领域审计无法写入时，接口仍返回成功并带 `audit: "not_written"`；面板显示“操作已完成，审计未记录”并刷新实际源列表。无需重复提交已完成的增删。业务校验失败仍返回 HTTP 400，失败审计记录认证账号、操作与目标；审计存储故障不覆盖原业务错误。
- 索引请求优先走全局配置 `plugin_market_proxy` 指定的代理，默认 `https://v4.gh-proxy.org/`；设为空字符串即直连。该值在进程启动时读取，修改后需重启生效。代理只用于索引 raw 与归档下载。
- 索引缓存写入 `data/cache/plugin_market/`，远端失败时回退最近缓存。
- 信任模型：代理是为网络可达性加入的便利通道，不是信任锚。当前索引没有签名或独立哈希校验；代理被劫持时可以同时篡改索引与归档。需要更强保证时，应改为直连 GitHub、对索引做签名，或把索引哈希固定在主仓库。

## 已安装优先级

`data/plugins/` 中的插件优先于主仓库 `plugins/` 中的同名内置副本：市场安装同名的外置插件后，运行时使用已安装版本，内置副本不再加载。系统插件不应通过市场安装同名仓库。

## 安装事务

1. 下载归档到临时目录，限制归档 50 MiB、解压 100 MiB；
2. 拒绝绝对路径、`..`、符号链接与超限解压；
3. 校验 `metadata.yaml`、名称、API 版本与 SHA256；
4. 目标目录已存在则拒绝安装；
5. 解压到 `data/plugins/{name}`，写入 `data/plugin_sources.json`；
6. 通过插件运行时事务激活候选版本。HTTP 200 的 `activation` 为 `active`（已启动）或 `disabled`（沿用原有停用设置）。首次安装且没有同名旧插件时，激活失败可保留已安装文件并返回 HTTP 400，面板会显示失败原因，修复后重载即可。若安装会覆盖同名内置插件，则激活失败进入旧版本恢复流程，规则与更新相同。

市场安装记录包含 `install_method=market`、`registry_id`、`plugin_id`、`repo`、`download_url`、`version`、`installed_at`。非市场安装不允许按市场源更新。

## 事务与崩溃恢复

替换与卸载由单写者文件事务承载（`mohobot/plugin_market/journal.py`，记录位于 `data/plugins/.market-journal/`）：

- 未完成操作把新旧版本分别保存在专用槽位，rename 进度用于判定已完成前缀；进程在任一步退出后，下次启动会在插件发现之前恢复。
- 证据无法调和（路径越界、格式未知、记录互相矛盾）时**拒绝加载并报错**，保留现场供排查，不猜测、不静默删除；面板写接口映射为 409，需先处理待恢复状态。
- 事务只提供单进程串行化与启动磁盘恢复，不是掉电日志，也不与其他进程并发编辑同一安装协调。
- 面板更新或覆盖已有同名插件时，候选激活失败会回滚目录与安装记录，并恢复原插件；若失败候选尚有任务未排空，或原插件无法重新激活，则保留事务恢复状态并拒绝后续变更，待收尾成功后继续恢复。不能把这种状态当作更新成功或无条件立即回滚。首次安装且无旧插件的激活失败见上文。
- 运行时变更先关闭旧代事件与 LLM 工具准入，再排空已进入的调用，最后执行关闭钩子和后台任务收尾；开始退休后不重新开放该代。候选的启动钩子超时或取消并不代表已经退出，仍保留该实例与任务归属，退出前不回滚代码或加载旧版本。首次安装也遵循这一归属约束。
- 候选在提交前只持有私有工具注册集并预留工具名，磁盘事务提交后才同步发布工具与事件。提交失败时不向模型暴露候选工具。
- 配置是可变运行数据，不作为代码替换的移动证据，也不随代码回滚而恢复旧内容。候选启动时读取有效配置，宿主仅在代码提交后补建缺失的默认配置，不覆盖已有配置或候选自行保存的值。卸载选中的配置与数据在旧代完全退出后才记录最终文件身份，允许关闭钩子原子保存配置。

## 更新

`POST /api/plugins/market/update` 只允许 `install_method=market` 的插件，且市场版本必须高于已安装版本。更新包校验名称与 SHA256 后，文件事务把旧目录与来源记录保存在恢复槽位，再应用候选版本。面板通过运行时事务先排空旧实例、激活候选，成功后提交；应用或激活失败时恢复旧目录、来源记录与原插件。无法安全收尾时保留恢复现场并报错，下一次操作或启动继续恢复。直接调用市场服务但不传入插件运行时的路径只执行磁盘事务，不提供运行时激活验收。

## 删除

`DELETE /api/plugins/{name}` 把插件目录移入 `data/plugin_recycle/`，可选删除 `data/plugins_config/{name}.json` 与 `data/plugins_data/{name}/`。内置插件不允许通过该接口删除。

## 面板接口

- `GET /api/plugins/market?refresh=true`
- `POST /api/plugins/market/refresh`
- `POST /api/plugins/market/install` `{plugin_id, source_id}`
- `POST /api/plugins/market/update` `{plugin_id, source_id}`
- `POST /api/plugins/{name}/reload`
- `DELETE /api/plugins/{name}?delete_config=&delete_data=`
- `GET/POST /api/plugin-sources`
- `DELETE /api/plugin-sources/{id}`

插件全量/单项重载、启停、配置 GET/POST 与市场安装/更新/卸载，遇 `MarketRecoveryError`、`MarketSourceChanged`、`PluginNamespaceConflict`、`PluginSystemRetired` 或排空 `TimeoutError` 时统一返回 HTTP 409。先处理恢复证据、重新读取来源或等待旧任务退出，再核对当前状态后重试；超时不保证操作完全没有发生。插件不存在保留 404，输入/安装校验错误保留 400，意外错误保留 500；通用配置写入故障只返回“插件配置保存失败”。认证与显式 HTTP 错误保持原状态。

## 外部仓库发布

每个插件一个公开仓库，仓库名 `mohobot-plugin-<slug>`。发布前补齐 `metadata.yaml`、README、LICENSE、测试与 CI。CI 基线为 `ruff --select E9,F63,F7`、`compileall` 与 `pytest` 通过；主仓库包检查脚本（`scripts/check_plugin_package.py`）是推荐项，可在作者自行检出主仓库后运行。不要依赖 `pip install mohobot`（主仓库未提供可安装包）。脚本对包根 `requirements.txt` 会给出 `deps/requirements` 提示，因为宿主不会自动安装依赖；需要 `--strict` 通过时，应优先复用宿主依赖并在 README 声明版本，或保留文件并把该提示交给人工审核。完整要求、发布与索引提交流程见[社区插件制作与提交要求](PLUGIN-AUTHORING.md)。

索引更新步骤：

1. 在插件仓库打 tag，附加 release 资产 `<name>-<version>.zip`；
2. 下载实际 release 资产，计算 SHA256，并在临时目录解压，针对该资产执行插件回归；不能只测试内置副本或外仓工作树；
3. 更新 `mohobot-plugin-index/index.json` 的 `version`、`download_url`、`sha256`、`updated_at`；
4. 通过索引 PR 审查和验收后合并；资产尚未发布或实际下载哈希与测试对象不一致时，不合并索引更新。

外部包优先于内置副本。主仓修复同名插件并不代表已安装的市场包获得修复；必须完成外仓代码、release 资产、索引及实际资产验收的完整交付。
