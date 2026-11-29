# 插件市场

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
- 索引请求优先走全局配置 `plugin_market_proxy` 指定的代理，默认 `https://v4.gh-proxy.org/`；设为空字符串即直连。该值在进程启动时读取，修改后需重启生效。代理只用于 raw、归档与 git，不用于 GitHub API。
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
6. 重载插件系统，按本次安装的插件报告激活结果。HTTP 200 的 `activation` 为 `active`（已启动）或 `disabled`（沿用原有停用设置）。若文件和安装记录已落盘而激活失败，接口返回 HTTP 400 并注明文件已安装及失败原因；请到已安装列表查看错误，修复后重载，无需重复安装。

市场安装记录包含 `install_method=market`、`registry_id`、`plugin_id`、`repo`、`download_url`、`version`、`installed_at`。非市场安装不允许按市场源更新。

## 事务与崩溃恢复

替换与卸载由单写者文件事务承载（`mohobot/plugin_market/journal.py`，记录位于 `data/plugins/.market-journal/`）：

- 未完成操作把新旧版本分别保存在专用槽位，rename 进度用于判定已完成前缀；进程在任一步退出后，下次启动会在插件发现之前恢复。
- 证据无法调和（路径越界、格式未知、记录互相矛盾）时**拒绝加载并报错**，保留现场供排查，不猜测、不静默删除；面板写接口映射为 409，需先处理待恢复状态。
- 事务只提供单进程串行化与启动磁盘恢复，不是掉电日志，也不与其他进程并发编辑同一安装协调。
- 更新替换成功后若插件重载失败，不自动回滚代码，需要在面板手动重载或重新安装（与上文一致）。

## 更新

`POST /api/plugins/market/update` 只允许 `install_method=market` 的插件，且市场版本必须高于已安装版本。更新包校验名称与 SHA256 后，先把旧目录复制到临时备份，再替换；文件操作失败时恢复旧目录。重载失败不会自动回滚，需在面板手动重载或重新安装。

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

每个插件一个公开仓库，仓库名 `mohobot-plugin-<slug>`。发布前补齐 `metadata.yaml`、README、LICENSE、测试与 CI。CI 检出主仓库并设置 `PYTHONPATH` 后运行插件测试；不要依赖 `pip install mohobot`（主仓库未提供可安装包）。

索引更新步骤：

1. 在插件仓库打 tag，附加 release 资产 `<name>-<version>.zip`；
2. 计算归档 SHA256；
3. 更新 `mohobot-plugin-index/index.json` 的 `version`、`download_url`、`sha256`、`updated_at`；
4. 提交并推送索引仓库。
