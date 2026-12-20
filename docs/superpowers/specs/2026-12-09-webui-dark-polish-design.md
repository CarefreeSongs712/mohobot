# WebUI 深色主题精修设计（2026-12-09）

## 目标

对 `mohobot/web_panel/static/index.html`（单文件面板，15 个页面）做一次**深色主题视觉精修与无业务逻辑 UX 小优化**，统一观感、层次与交互状态，并把改动作为 PR 提交到 `dev`。

## 用户已确认的边界（2026-12-09 问答）

1. **基准分支**：`origin/dev@1bd570316d7d8d7aead84dc0e08359967b71f283` 新建 `feat/webui-polish-20261208`；与 PR215（同样大改 index.html）的合并冲突留到 PR215 合并后统一解决，本 PR 不基于未合并分支。
2. **程度**：精修现有深色主题，不改布局结构、不做亮色主题、不做移动端适配、不替换 emoji 图标。
3. **UX 小优化**：允许统一加载/空态/错误提示样式、按钮禁用与 focus 态等；**不碰任何 API 调用与业务逻辑**。
4. **截图验收**：允许本地静态服务 + 假 fetch + headless Firefox 自截图（不启动真实机器人、不碰生产数据）。

## 硬约束（来自 AGENTS.md 与现有测试）

- `tests/test_plugin_config_webui.py`、`test_usage_health_webui.py`、`test_persona_webui.py` 会提取 index.html 内联 JS 用 node 执行并断言行为（toast classList、插件表单无 img/script、无 on* 属性等）。**JS 逻辑零改动**；JS 模板字符串仅允许"内联样式→等价 class"的机械替换，且不触碰被 harness 断言的输出结构。
- 主面板 JS 改动须 `node --check`（AGENTS §5）；DOM 测试、compileall 照常跑。
- 不提交密钥/运行数据；PR 提交到 `dev`（非 main，main 唯一发布线）。

## 设计体系

### 变量（:root 扩展，不删除旧变量名）

- 层次色：`--bg`、`--bg-panel`、`--bg-card`、`--bg-input` 保留名字并微调为更一致的蓝灰阶；新增 `--bg-hover`、`--bg-active`。
- 文字：新增 `--text-bright`（标题）、`--text-faint`（占位符）；保留 `--text`、`--text-dim`。
- 强调：保留 `--accent/--accent-hover`，新增 `--accent-soft`（12% 透明底）、`--accent-ring`（focus 环）。
- 几何：新增 `--radius-sm: 6px`、`--radius-lg: 14px`；保留 `--radius: 10px`。
- 阴影：新增 `--shadow-sm`、`--shadow-md`、`--shadow-lg`。
- 动效：新增 `--transition: 150ms ease`。

### 组件精修清单（全部 CSS，或机械 class 替换）

- 全局：字体渲染（antialiased）、`::selection`、webkit/Firefox 滚动条、`:focus-visible` 环、`prefers-reduced-motion` 降级、`<meta name="theme-color">`。
- 侧边栏：导航项改圆角悬浮态（hover/active 软底色），去掉生硬的 border-left 指示，logo 区与 footer 间距统一；宽度 132→176px（纯 CSS，flex 布局自适应）。
- 卡片：`--shadow-sm` + 边框微调；card-title 字重/字距统一。
- 统计卡：stat-value 用 `--text-bright`，stat-bar 高度与圆角微调。
- 表格：表头小写字距、行 hover 底色、空态单元格样式统一（`.empty-cell` class 替换重复内联样式）。
- 表单：输入 hover/focus 态（focus 环 + 边框变色）、placeholder 颜色、textarea 行高。
- 按钮：统一高度与圆角、`:active` 下沉、`:disabled` 弱化、primary 顶部微高光渐变、focus-visible 环。
- 开关：选中态用实色 accent + 柔和光晕。
- 徽章：统一内边距/字重，颜色保持现有语义。
- Toast：入场动画（右侧滑入）、左侧状态色条、`--shadow-md`。
- 登录页：径向光晕背景（`login-wrap::before`，纯 CSS）、卡片 `--shadow-lg`、输入 focus 环。
- 日志：条目 hover 高亮、时间戳颜色微调；容器圆角与内边距统一。
- 对话气泡：user/assistant 底色与边框微调，圆角统一。
- 空态/加载：`.loading`、`.conv-empty` 居中与留白统一。

## 验证计划

1. **截图 harness**（不提交，工作目录 `review/ui-shots-20261209/`）：临时目录复制 index.html + 注入脚本（预置 token、替换 fetch/EventSource 为罐头数据、按 `?page=` 参数点击导航），`python3 -m http.server` 起本地服务，`firefox --headless --screenshot --window-size=1600,900` 对 login/dashboard/usage/plugins/logs/settings（及至少一个人设/配置页）截图；改动前后各截一轮对比。
2. **门禁**：`node --check`（提取内联 JS）、`tests/test_plugin_config_webui.py`、`tests/test_usage_health_webui.py`、`tests/test_persona_webui.py`、`.venv/bin/python -m compileall`、`tests/_run_all.py` 相关子集（panel 相关）。
3. **PR**：提交到 `dev`，附前后截图（存 `docs/validation/`，PR215 先例）与改动/验证说明。

## 非目标

- 不改任何 API/业务逻辑/数据结构；不加新依赖；不做亮色主题与移动端；不解决与 PR215 的合并（后续单独处理）。

## 实施记录（2026-12-09，v1 已落地）

实际实现与上述设计稿的偏差（均为收敛性决定）：

- **侧边栏宽度保持 132px、保留 border-left 指示条**：设计稿曾考虑 132→176px 与圆角悬浮态，实施时为把改动严格限制在"布局零变化"而放弃；仅重绘了 hover/active 的底色与渐变。
- **JS 零字节改动**：设计稿允许"内联样式→class 的机械替换"，实施时直接不做——所有精修通过重写 `<style>` 块达成，JS 模板字符串未动，最大限度降低与 PR215 的冲突面。
- 变量集更精简：新增 `--border-strong`、`--accent-soft`、`--shadow-card`、`--font-mono` 四个，未引入设计稿中的 `--bg-hover/--text-bright/--radius-sm/--radius-lg/--shadow-sm/md/lg/--transition`。
- 未做 `<meta name="theme-color">` 与 toast 入场动画（toast 显隐由 JS 的 `.hidden` 切换控制，动画无收益）。

已落地内容：变量体系微调（更深的蓝灰层次）、body/login 双径向光晕、卡片顶部高光+投影、stat-value 渐变文字+tabular-nums、进度条渐变+柔光、表格行 hover/表头字距、徽章描边、表单 focus 环、按钮渐变+active 下沉+focus-visible、开关光晕、日志级别药丸+行 hover、对话气泡与列表态、原生 checkbox `accent-color`、细滚动条、`::selection`、`prefers-reduced-motion` 降级、loading 脉冲动画。

截图验收（harness 留在 `review/ui-shots-20261209/`，不入库）：before/after-v1 各 8+3 页（login/dashboard/usage/plugins/logs/settings/personas/contexts/ban/emotion/models），headless Firefox 1600×900，罐头数据注入 fetch/EventSource。
