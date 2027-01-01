# UI 设计令牌与样式约定

> **事实源**：本文件直接提取自 `siwx/ui/app.css`、`siwx/ui/pages/shared.css` 与 `siwx/ui/index.html` 的当前生效定义。修改样式前请以源码为准，新增页面/组件一律复用下列 CSS 变量，**禁止自造色值**。

## 1. 主题与架构规则

- **单一主题事实源**：`[data-theme="dark"]`（由 `siwx/ui/index.html` 首帧内联脚本读取 `localStorage['siwx-theme']` 与 `prefers-color-scheme` 设置，同步更新 `meta[name="color-scheme"]` 与 `meta[name="theme-color"]`）。
- **侧栏折叠态**：`html[data-side="collapsed"]`（`localStorage['siwx-side-collapsed'] === '1'`），仅桌面宽度 `min-width: 901px` 生效；`<900px` 切换为横向顶栏。
- **样式分层**：
  1. `siwx/ui/app.css`：设计令牌、基础重置、滚动条、壳布局（侧栏 / 账号卡 / 导航 / 命令面板 / 导览 / 免责声明 / 引导向导）、共享组件（按钮 / 卡片 / 徽章 / 控制台 / 进度条 / 自绘控件 `.sxw-*` / 原生 `<dialog>`）。
  2. `siwx/ui/pages/shared.css`：内置页面间**逐字重复**的规则收敛层（模态框骨架、会话行头像与时间戳、空态/加载提示、导出与 MCP 日志控制台尺寸、`.chip` 公共底座）。由 `app.js` 的 `ensureCss()` 在加载页面主样式前注入带 `?v=${SX.uiVersion}` 的 `<link>`，页面 CSS **禁止使用 `@import`**。
  3. `siwx/ui/pages/*.css`：页面私有样式与层叠覆盖。
- **第三方依赖**：`siwx/ui/vendor/` 为内置生产版资源（Vue 3 等），**禁止手改**。
- **缓存戳**：改动任何前端 CSS/JS 资源须同步更新 `siwx/ui/common.js` 的 `UI_VERSION` 与引用处 `?v=` 戳。

## 2. 颜色令牌（Light / Dark）

### 表面与兼容别名

| Token | Light (`:root`) | Dark (`[data-theme="dark"]`) | 说明 |
|---|---|---|---|
| `--surface-side` | `#f2f3f0` | `#161815` | 左侧栏雾灰底 |
| `--surface-0` / `--bg` | `#fafaf8` | `#111310` | 主画布底 |
| `--surface-1` / `--card` | `#ffffff` | `#1a1c19` | 卡片 / 浮层底 |
| `--surface-2` / `--card-alt` | `#f1f2ee` | `#222521` | 次级块 / 分段槽 |
| `--surface-sunken` / `--chat-canvas` | `#f3f4f1` | `#0e100d` | 下沉区（聊天画布等） |
| `--surface-hover` | `#eaece7` | `#252824` | 悬停底 |
| `--surface-selected` | `#e6f4ec` | `#173023` | 选中底 |
| `--overlay-glass` | `rgba(255, 255, 255, .94)` | `rgba(26, 28, 25, .94)` | 半透明浮层 |
| `--chip-bg` | `#eff0ec` | `rgba(255, 255, 255, .07)` | 标签底 |
| `--sk-overlay` | `rgba(29, 33, 30, .06)` | `rgba(255, 255, 255, .055)` | 骨架屏呼吸高光 |

### 文本与边框

| Token | Light | Dark | 说明 |
|---|---|---|---|
| `--text` | `#1d211e` | `#e8eae5` | 主文本 |
| `--muted` | `#585f59` | `#a4aba5` | 次级文本 |
| `--faint` | `#6c736d` | `#868d87` | 弱化文本 / 占位 |
| `--on-accent` / `--on-danger` / `--on-media` | `#ffffff` | `#ffffff` | 实底反白前景 |
| `--border-subtle` / `--line-soft` | `#eff0ec` | `#232622` | 极弱分割线 |
| `--border-base` / `--line` | `#e5e6e1` | `#2d302b` | 默认发丝边框 |
| `--border-strong` / `--line-strong` | `#d3d5cf` | `#3c403a` | 强化边框 / 滚动条 |
| `--border-control` | `#c9ccc5` | `#4a4f48` | 表单 / 按钮描边 |

### 强调色（双角色）与语义色

> `--accent` 仅用于圆点、进度条、图表等**图形**；实底按钮、选中日、头像使用 `--accent-solid` + `--on-accent`。

| Token | Light | Dark | 说明 |
|---|---|---|---|
| `--accent` | `#259e63` | `#31c47b` | 图形强调绿 |
| `--accent-solid` | `#1e6e48` | `#1e7a4f` | 实底按钮 / 激活底 |
| `--accent-solid-hover` / `--accent-hover` | `#195d3d` | `#1a6b45` | 实底悬停 |
| `--accent-solid-active` / `--accent-active` | `#144e32` | `#165c3b` | 实底按下 |
| `--accent-soft` | `#e6f4ec` | `#173023` | 浅绿高亮底 |
| `--accent-line` | `#c2e2d0` | `#29533d` | 浅绿边框 |
| `--accent-fg` / `--focus-ring` | `#196140` | `#6cdba2` | 绿底/白底强调文字与焦点环 |
| `--focus-halo` | `rgba(37, 158, 99, .18)` | `rgba(49, 196, 123, .22)` | 焦点外晕 |
| `--ok` / `--ok-soft` | `#259e63` / `#e6f4ec` | `#31c47b` / `#173023` | 成功 |
| `--warn` / `--warn-soft` / `--warn-line` | `#a35a12` / `#fbf3e4` / `#ead7b7` | `#dda04b` / `#2e2412` / `#49391c` | 警示 |
| `--danger` / `--danger-soft` / `--danger-line` | `#c94840` / `#fceceb` / `#efc9c6` | `#e87268` / `#362220` / `#54312e` | 危险 |
| `--hit-bg` | `#fae69a` | `#6a581c` | 搜索命中高亮 |

### 阴影与遮罩

| Token | 说明 |
|---|---|
| `--elevation-xs` / `--shadow-sm` | 卡片 / 按钮微浮（light `.04`, dark `.28`） |
| `--elevation-sm` | 轻度浮层 / skip-link |
| `--elevation-pop` / `--shadow-md` | 下拉 / 右键菜单 / toast |
| `--elevation-modal` | 弹层 / 对话框 / 命令面板 / 导览气泡 |
| `--scrim-soft` / `--scrim` / `--scrim-strong` | 遮罩（light `.24/.42/.78`, dark `.38/.58/.86`） |

## 3. 排版、间距、圆角、尺寸与层级

- **字体族**：
  - `--font-sans`: `"Inter", "PingFang SC", "Hiragino Sans GB", -apple-system, "Segoe UI", "Microsoft YaHei UI", "Microsoft YaHei", system-ui, sans-serif`
  - `--font-mono`: `"SF Mono", "Cascadia Code", Consolas, ui-monospace, monospace`（禁用连字）
- **字号阶梯**：`--fs-xs: 11px` · `--fs-sm: 12px` · `--fs-base: 13px` · `--fs-md: 14px` · `--fs-lg: 16px` · `--fs-xl: 18px` · `--fs-2xl: 22px`
- **圆角阶梯**：`--radius-xs: 4px` · `--radius-sm: 6px` · `--radius-md: 8px` · `--radius: 10px` · `--radius-lg: 12px` · `--radius-xl: 16px` · `--radius-pill: 999px` · `--radius-menu: 12px` · `--radius-menu-item: calc(var(--radius-menu) - 6px)`
- **间距阶梯**：`--space-1: 4px` · `--space-2: 8px` · `--space-3: 12px` · `--space-4: 16px` · `--space-5: 20px` · `--space-6: 24px`
- **壳层尺寸**：`--side-w: 228px` · `--side-w-collapsed: 56px`
- **动效**：`--dur-fast: 120ms` · `--dur-base: 160ms` · `--dur-slow: 240ms` · `--ease-out: cubic-bezier(.16, 1, .3, 1)`
- **层级 (`--z-*`)**：
  `base: 0` → `raised: 1` → `sticky: 10` → `header: 20` → `dropdown: 80` → `menu: 85` → `overlay: 90` → `popover: 95` → `dialog: 100` → `tour: 120` → `tour-bubble: 121` → `toast: 200`

## 4. 关键交互与无障碍约定

- **数字等宽**：时间、计数、进度统一使用 `.numeric` / `.tnum` / `.tabular-nums`（`tabular-nums`）。
- **无障碍隐藏**：窄窗或折叠态隐藏文字用 `.sr-only` 而非 `display: none`，保留可访问名称；`[hidden]` 强制 `display: none !important`；Vue 挂载前用 `[v-cloak]` 防闪现。
- **模态框**：使用原生 `<dialog>.showModal()`，基座设置 `overscroll-behavior: contain` 与 `--scrim` backdrop；确认框 `.sx-confirm-card`，灯箱 `dialog.sx-lightbox`，命令面板 `dialog.cmd-palette`。
- **反馈与加载**：轻反馈走 `SX.toast()`（右下角锚定 `#sx-toast-box`，最多 3 条）；加载占位走 `.sk` 纯平呼吸骨架屏。
- **切页与减动效**：仅对主画布 `#view` 施加 `view-transition-name: main-view`；`prefers-reduced-motion: reduce` 下统一降级动画、过渡与平滑滚动，`.progress.indet` 保留静态 38% 可见块。
