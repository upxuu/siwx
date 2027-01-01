# SIWX 前端全量审查与优化清单（2026-12-06）

> **审查范围**：`siwx/ui/` 全量前端页面（壳层、引导向导、自绘控件、聊天、朋友圈、统计、导出、加密备份、MCP、日志、设置）及配套后端接口（`server.py`、`api_*.py`）。
> **审查依据**：源码走读、前后端契约核对，以及 **Modern Web Guidance**（含 `legacy-scan` 38 组规则扫描与性能/无障碍/交互专项指引）与产品经理视角复核。
> **行号口径**：以当前工作区源码为准；修改后若行号偏移，请按函数名与符号定位。
> **隐私声明**：本文不含任何真实账号标识、聊天内容或本地路径用户名段。

---

## 总览

| 级别 | 条目数 | 核心议题 | 建议处理节奏 |
| :--- | :---: | :--- | :--- |
| **P0** | 7 | 主链路 Bug 与前后端状态失同步（任务状态残留、结果被隐藏、恢复流程静默、跨页重试失效） | 第一批立即修复 |
| **P1** | 5 | ES 模块泄漏、轮询/接口请求冗余、图片 404 双发、跨页重复逻辑、CSP 残留 | 第二批收敛架构 |
| **P2** | 7 | `esc()` DOM 开销、长列表缺少渲染隔离、搜索无防抖、CSS `@import` 瀑布流、IME 回车误触 | 第三批性能优化 |
| **P3** | 5 | 暗色防闪烁、原生 `<dialog>` + 焦点隔离、无障碍补齐、交互一致性、现代 JS API 收敛 | 第四批体验打磨 |

---

## 一、P0：功能缺陷与前后端交互问题

### P0-1 朋友圈导出未重置全局任务槽字段，历史错误会污染本次成功状态

- **位置**：`siwx/api_sns.py:452-457`（对比 `siwx/server.py:945-949` 与 `siwx/server.py:360-364`）；前端判定在 `siwx/ui/app.js:427-450`
- **根因**：
  1. `api_sns.py` 启动 `sns_export` 时只更新了 `running`、`mode`、`done`、`ok`、`logs`、`report`，**遗漏清零 `error`、`export_dir`、`progress`**，也未调用 `_cancel_event.clear()` 和生成 `jid`。
  2. `_run_job()` 成功分支（`server.py:360-364`）只写 `ok=True` 与 `report`，不会清除上一轮残留的 `error`。
  3. 壳层侧栏 `sideJob()`（`app.js:442`）以 `!!j.ok && !j.error && !cancelled` 判定成功，且 `L431` 直接读取 `j.progress.pct`。
- **影响**：若此前任意 `/api/run` 任务失败过，紧接着执行朋友圈导出即便成功，侧栏仍显示**「朋友圈导出 · 已失败」**；运行期间侧栏还会显示上一次导出的进度百分比。
- **修法**：
  - 将 `api_sns.py` 的 `/api/sns/export` 对 `_server._job` 的重置字段补全为与 `server.py` `/api/run` 完全一致（含 `_cancel_event.clear()`、`error: None`、`export_dir: None`、`progress: {"pct": 0, "msg": ""}` 与 `jid`），或抽成 `server.try_acquire_job(...)` 共用原语。
- **验收**：先人为制造一次普通导出失败，紧接着在朋友圈页成功导出；验证运行中侧栏不显示旧百分比，完成后侧栏显示「已完成」而非「已失败」。

### P0-2 设置页「重新提取」结束后立即隐藏结果与 macOS 提示容器

- **位置**：`siwx/ui/pages/settings.html:93-98`、`siwx/ui/pages/settings.js:456-517`
- **根因**：`#s-ds-result` 与 `#s-ds-log` 均嵌套在 `#s-ds-run` 内部；`runExtract()` 在 `finally`（`settings.js:512`）无条件执行 `runBox.hidden = true` 与 `bar.style.width = '0'`，且 `#s-ds-bar` 全程未接入进度更新（始终为 `0`）。
- **影响**：虽然 `toast()` 会给出简短结果提示，但写入 `#s-ds-result` 的**密钥 `X/Y` 徽章、部分命中告警 `ds-partial-warn`、`appendMacWindowHint()` 的 macOS 60 秒登录窗口提示、以及 `#s-ds-log` 日志**在完成瞬间即被整体隐藏，用户无法查看。
- **修法**：
  - 将 `#s-ds-result`（以及需要保留查看的日志折叠区）移出 `#s-ds-run`，或 `finally` 中仅隐藏进度条/标题，保留 `#s-ds-result` 与错误态日志可见；同时决定 `#s-ds-bar` 是否接入真实进度或改为不确定态脉冲条。
- **验收**：在设置页点击「重新提取」，完成后页面内持久展示密钥命中徽章、部分命中/失败说明与（macOS 下）60 秒窗口提示。

### P0-3 加密备份恢复流程存在二次 `needKill` 静默、缺 `started` 校验与切页丢结果

- **位置**：`siwx/ui/pages/backup.js:408-474`、`backup.js:599-612`
- **根因**：
  1. `startRestoreApply(allowKill)`（形参 `allowKill` 未被使用）与 `onApply()` 重复发起 `POST /api/backup/restore/apply`；当用户点击弹窗「允许终止并继续」调用 `startRestoreApply(true)` 后，若期间微信拉起新进程再次返回 `needKill`，`L419` 只执行 `rPendingApply = body; return;`，既未重新弹出 `#b-kill-mask` 也无任何提示，界面完全无反应。
  2. `startRestoreApply` 缺少 `onApply` 中的 `if (!r.started) throw new Error(r.error || '启动失败')` 校验，返回异常状态时会直接进入进度卡并空转轮询。
  3. `init()`（`L599-612`）只检查 `if (st && st.running)`，未像 `settings.js:823` 或 `export.js:487` 那样在 `st.done` 时渲染结果，切页后回来丢失备份/恢复完成状态。
- **修法**：
  - 将 `onApply()` 与 `startRestoreApply()` 合并为统一请求函数，规范使用 `allowKill` 参数；若二次遇到 `needKill` 重新弹出确认框（更新最新 `pids`）；补齐 `!r.started` 异常抛出；在 `init()` 中补充 `else if (st && st.done)` 结果回显分支。
- **验收**：恢复到微信源库期间重新拉起微信进程，确认弹窗可再次正确出现；备份/恢复完成后切走再切回页面，仍可看到最终统计结果。

### P0-4 聊天页筛选模式点击视频/重试触发误跳转，且 `jumpToTime` 全局锁存在跨会话竞态

- **位置**：`siwx/ui/pages/chat.js:273-294`、`chat.js:344-350`、`chat.js:1205-1220`
- **根因**：
  1. `#c-msgs` 上挂有三个独立的 `click` 监听：第 2 个处理 `.m-video` 播放（未 `stopPropagation`），第 3 个处理筛选结果跳转上下文，但 `L347` 只排除了 `button, a, img, .m-copy`，未排除 `.m-video` 与 `.m-retry`（`common.js:136` 创建的 `<span>`）。
  2. `jumpToTime()` 修改模块级 `loading = true`，并在 `finally` 无条件置 `false`，未绑定 `loadSeq` 守卫。
- **影响**：在消息搜索结果中点击播放视频或点击图片重试占位符时，会同时触发 `jumpToTs()` 退出搜索视图；快速切换会话时正在收尾的 `jumpToTime` 会把新会话的 `loading` 锁提前解开。
- **修法**：
  - 在 `L347` 的排除选择器中补全 `.m-video, .m-retry`（或统一合并 `#c-msgs` 的 `click` 委托分支）；`jumpToTime` 中记录 `seq` 并在 `finally` 判断 `seq === loadSeq` 后再复位 `loading`。
- **验收**：在聊天筛选视图点击视频卡片或图片重试占位，留在筛选结果内正常播放/重试，不发生误跳转。

### P0-5 导出页切页恢复失败任务后「重试」失效，且配置记忆漏掉 HTML 模板

- **位置**：`siwx/ui/pages/export.js:312-336`、`export.js:487-494`、`export.js:695`
- **根因**：
  1. 切页回来由 `restoreJob()` 恢复已失败的 `export` 任务时，`selected` 集合为空，点击结果面板中的「↻ 重试」会进入 `run()` 并在 `L695` 被 `if (!selected.size)` 拦截提示「请先勾选要导出的会话」。
  2. `saveCfg()` / `restoreCfg()` 持久化了格式、打包方式与消息/媒体/语音/头像勾选，唯独遗漏了 `tplDrop.value`（HTML 模板）。
- **修法**：
  - 后端 `_job` 在启动 `export` 时或前端在 `sessionStorage` 保留最近一次导出的 `chats` 摘要（仅当次会话），`restoreJob` 恢复失败态时回填 `selected`（或由「重试」优先使用上次参数）；`saveCfg()` / `restoreCfg()` 补齐 `template` 字段（并在 `loadTemplates()` 异步列表到达后再校准一次选中值）。
- **验收**：导出失败后切去其他页面再回到导出页，点「↻ 重试」可直接重跑；切换自定义 HTML 模板并导出后刷新页面，模板选择保持不变。

### P0-6 侧栏任务跳转表遗漏设置页任务，且首启条款版本存在竞态

- **位置**：`siwx/ui/app.js:391`、`app.js:480`、`app.js:914-926`
- **根因**：
  1. `JOB_MODE_PAGE` 只登记了 `export`/`convert`/`sync`/`sns_export`，缺少 `keys`/`decrypt`/`auto`，导致从设置页发起提取解密后点击侧栏任务提示「查看」会错跳到导出页。
  2. `openOnboarding('first')` 传入的是静态常量 `DISCLAIMER_VERSION`（`L480`），而 `disclaimerAcked()`（`L570`）比对的是 `effectiveLegalVersion()`；若异步 `checkLegalUpdate()` 在向导确认前写入了新远端版本 `LEGAL_REMOTE_KEY`，用户同意条款后下次刷新仍会被再次拦截确认。
- **修法**：
  - `JOB_MODE_PAGE` 补充 `keys: 'settings', decrypt: 'settings', auto: 'settings'`；向导确认时（或传参时）改为动态读取 `effectiveLegalVersion()`。
- **验收**：设置页运行提取时点击侧栏任务指示跳转到设置页；存在远端更新条款版本时完成首启向导后，刷新页面不重复弹出免责声明门禁。

### P0-7 MCP 页初次拉取失败或切页时的生命周期与事件绑定缺陷

- **位置**：`siwx/ui/pages/mcp.js:18-49`
- **根因**：`load()` 在 `await fetchJSON('/api/mcp/info')` 后未检查 `if (destroyed) return;`，切页后继续写 DOM 会抛出空指针；且 `fetchJSON` 失败进 `catch` 后函数未提前返回，仍执行 `L40-48` 绑定保存/全选按钮事件并启动 `pollLogs()`。
- **修法**：在 `await fetchJSON('/api/mcp/info')` 返回后立即检查 `if (destroyed) return;`；将成功后的事件绑定与 `pollLogs()` 纳入正常分支或在 `catch` 中合理收口。
- **验收**：在 `/api/mcp/info` 慢响应期间切离 MCP 页，控制台无未捕获异常；接口失败时不误触发日志轮询。

---

## 二、P1：冗余逻辑与架构债务

### P1-1 路由动态 `import` 使用 `Date.now()` 导致 ES 模块永久内存泄漏

- **位置**：`siwx/ui/app.js:234`、`app.js:272`
- **问题**：
  1. `L272` 使用 ``import(`${base.js}?v=${Date.now()}`)`` 切页。浏览器模块映射表按完整 URL 索引且**永不 GC**，每次切换页面都会重新下载、解析、编译并永久滞留整份页面模块闭包（含 `sessions`、`loadedMessages` 等大数组引用）。
  2. 与此相反，`L234` 的 `fetch(base.html)` 却**没有任何 `?v=` 版本戳**，版本升级时有命中旧 HTML 缓存、与新 JS 骨架 ID 不匹配的隐患。
- **建议**：
  - `L272` 改为 ``import(`${base.js}?v=${SX.uiVersion}`)``，`L234` 改为 ``fetch(`${base.html}?v=${SX.uiVersion}`)``（内置页与插件页统一口径）。
  - 配合显式将各页面模块级可变状态（如 `chat.js` 的 `currentChat`/`loadedMessages`/`filterActive`、`export.js` 的 `selected`/`chatRange`、`sns.js` 的 `store` 字段、`logs.js` 的 `clearMark`/`paused`）收拢为 `resetState()`，在 `init()` / `destroy()` 中干净复位。

### P1-2 轮询重叠与初始化接口冗余

- **位置**：`siwx/ui/app.js:905`、`siwx/ui/pages/settings.js:126-127`、`settings.js:425`、`settings.js:754`、`siwx/api_update.py:17-24`
- **问题**：
  1. 壳层 `app.js` 每 5s 轮询 `/api/status` 与 `/api/job`；当用户位于导出页（600ms）、朋友圈导出（800ms）或向导提取（600ms）时，`/api/job` 被双通道并发轮询。
  2. `settings.js` `loadVersion()` 串行调用 `/api/update/current` 和 `/api/update/check`；`api_update.py` 的 `/check` 已返回 `current`/`frozen`/`platform`，且 `/check` 会在服务端发起远程网络请求——离线或 GitHub 较慢时整个「版本与更新」卡片长期卡在「加载中…」。
  3. `settings.js` 同一次初始化分别在 `loadDatasources()`（`L425`）与 `initBackupCard()`（`L754`）两次请求 `/api/status`。
- **建议**：
  - `loadVersion()` 先用 `/api/update/current` 立即渲染当前版本与运行模式，同时异步发起 `/api/update/check` 仅刷新「最新版本」行。
  - 设置页初始化共享同一次 `/api/status` 请求结果；壳层可在页面轮询器活跃时复用状态回调或跳过重复的 `/api/job` 轮询。

### P1-3 图片加载失败 `imgFallback` 触发双倍后端请求

- **位置**：`siwx/ui/common.js:134-154`
- **问题**：`<img src="/api/chat/media/image?...">` 返回 404 触发 `error` 后，`imgFallback()` 立即再次 `fetch(retrySrc)` 只为读取 404 JSON 中的 `reason`。在缺失图片较多的会话中，后端 `media.get_image()`（含多级目录查找与解密尝试）会被强制执行 2 倍次数。
- **建议**：短期内对已知 404 的 `retrySrc` 做同页内存缓存或并发限流，避免滚动回来重绘时二次请求；中长期可改为列表/按需接口只探测一次，或由点击重试时再拉取详细 `reason`。

### P1-4 跨页面高重复代码收拢

- **位置**：`chat.js` / `export.js` / `backup.js` / `settings.js` / `onboarding.js` / `sns.js`
- **具体重复点**：
  1. **会话列表与搜索/分组**：`chat.js`、`export.js`、`backup.js` 各自实现了一套 `avatarImg` / `avaFailed` / 搜索过滤 / 公众号折叠，且能力已出现分化（`backup.js` 缺少公众号折叠与类型筛选）。
  2. **平台判定 `serverSystem()`**：在 `onboarding.js:280` 与 `settings.js:13` 各自缓存一份。
  3. **任务轮询与 `failStreak` 熔断**：在 `common.js`、`chat.js`、`export.js`、`backup.js`、`sns.js` 五处重复实现（`logs.js` 无此逻辑）；日志级别着色也在 `export.js` 与 `logs.js` 各写一份。
  4. **CDN 域名白名单**：`sns.js:122` 的 `CDN_HOSTS` 与后端 `sns_cdn.py` `_CDN_SUFFIXES` 双端硬编码维护。
- **建议**：将 `serverSystem()`、日志级别判定/`renderLogLines`、通用 `pollUntil`（带 `document.hidden` 暂停与 `failStreak` 熔断）下沉至 `common.js`（`window.SX`）；`backup.js` 与 `export.js` 可共享同一个会话选择器模块。

### P1-5 设置页残留内联事件处理器（CSP `no-unsafe-inline` 不兼容）

- **位置**：`siwx/ui/pages/settings.js:440`
- **问题**：其余页面均已将 `<img onerror="...">` 迁移为容器级捕获事件委托，仅设置页数据源账号头像仍使用内联 `onerror="this.remove()"`。
- **建议**：在 `#s-ds-accounts` 上绑定捕获级 `error` 事件委托移除失败头像，消除全站最后一处内联事件。

---

## 三、P2：性能优化机会

### P2-1 `#c-sessions` 会话列表头像 `avaFailed` 失效

- **位置**：`siwx/ui/pages/chat.js:226-250`、`chat.js:384-400`、`chat.html:11-15`
- **问题**：`chat.js` 只在 `#c-msgs` 挂载了 `error` 捕获委托，而 `#c-sessions` 是 `#c-msgs` 所属 `.c-main` 的兄弟节点，导致会话列表头像 404 永不触发 `avaFailed.add()`，破图 `<img>` 保留且每次搜索/折叠重绘都重复请求后端 404。
- **修法**：在 `#c-sessions` 上补充同一套捕获级 `error` 委托（失败记入 `avaFailed` 并 `img.remove()` 露出底层的 `.ava` 首字母色块）。

### P2-2 `SX.esc()` 每次调用创建 DOM 节点

- **位置**：`siwx/ui/common.js:8-16`（被 `chat.js`、`export.js`、`sns.js`、`settings.js` 等高频调用）
- **问题**：每次调用都执行 `document.createElement('div')`、赋值 `textContent` 再读取 `innerHTML` 并正则替换引号。渲染 80 条消息或 20 条带 20 条评论的朋友圈动态时，单帧会分配并丢弃数百至上千个游离 `<div>` 节点。
- **修法**：改为纯字符串映射替换（`/[&<>"']/g` → `&amp;` / `&lt;` / `&gt;` / `&quot;` / `&#39;`），行为完全等价且零 DOM 分配。

### P2-3 长列表缺乏 CSS `content-visibility: auto` 渲染隔离

- **位置**：`siwx/ui/pages/chat.css`（`.sess`、`min-height: 66px`；`.m-row`）、`export.css`（`.e-sess`）、`sns.css`（`.sns-post`）
- **问题**：依据 Modern Web Guidance 的渲染优化指引，数百上千条会话列表项与长消息流全部参与视口外的布局与绘制，在筛选、切页和首次渲染时增加主线程 Layout/Paint 耗时。
- **修法**：为折叠或视口外的列表项增加：
  ```css
  content-visibility: auto;
  contain-intrinsic-size: auto 66px; /* .sess / .e-sess 按实际 min-height 匹配；.m-row / .sns-post 给估算高度 */
  ```
  并结合键盘焦点可达性做实测验证。

### P2-4 会话搜索无防抖与名单弹窗整表重绘

- **位置**：`siwx/ui/pages/chat.js:79`、`export.js:418`、`export.js:183-218`、`backup.js:567`
- **问题**：
  1. 三个页面的会话搜索框均为每次 `input` 立即全量拼接 HTML 并重绑整列表监听器（对比 `sns.js:641-644` 已做了 350ms 防抖）。
  2. `export.js` `renderRoster()` 每次勾选复选框都会重新赋值 `el('e-roster-list').innerHTML = ...`（`L215`），不仅产生整表 DOM 销毁重建开销，还会导致弹窗滚动条重置回顶部、键盘焦点丢失。
- **修法**：会话搜索增加 120–150ms 防抖；`renderRoster()` 勾选时仅原地更新对应 `.e-rost` 行的 `excl` 类名、状态标签与底部计数，不重建整列表 DOM。

### P2-5 CSS `@import` 三级串行瀑布流与子文件缺少缓存版本戳

- **位置**：`siwx/ui/pages/backup.css:1` → `export.css:4` → `shared.css`；`chat.css:4` → `shared.css`
- **问题**：`app.js` 的 `ensureCss()` 对页面主 CSS 已带有 `?v=${SX.uiVersion}` 并做去重，但 CSS 内部 `@import` 引入的 `export.css` 与 `shared.css` 既绕过了 `?v=` 版本戳，又形成了最多 3 级串行请求链，阻塞 CSSOM 构建。
- **修法**：由 `app.js` 的 `ensureCss()` 在加载 `chat`/`export`/`backup` 样式前按依赖直接注入带 `?v=${SX.uiVersion}` 的 `shared.css`（以及 `backup` 所需的 `export.css`），移除 CSS 文件内的 `@import`。

### P2-6 日志页更新时全量重建最多 1000 行 DOM

- **位置**：`siwx/ui/pages/logs.js:43-65`
- **问题**：`logs.js` 有 `sig` 短路检查（无新日志时不重建），但一旦有新日志进入或切换筛选，都会将最多 1000 条日志通过 `box.innerHTML` 全量替换，重排整段滚动容器并可能引起高亮选区丢失。
- **修法**：维持现有 `sig` 判重不变；在仅追加新日志且未变更 `filter`/`kw`/`tsOn`/`clearMark` 时，按最后一条时间戳/索引做增量 `insertAdjacentHTML('beforeend', ...)` 并裁剪顶部超限旧节点，仅在筛选条件变更时全量重绘。

### P2-7 中文输入法（IME）回车误触与后台轮询细节

- **位置**：`siwx/ui/pages/chat.js:696`、`sns.js:843`、`settings.js:735`、`export.js:1093`、`backup.js:621`
- **问题**：
  1. `chat.js:696` 搜索框 `keydown` 监听 `Enter` 未判断 `e.isComposing || e.keyCode === 229`，中文拼音输入法按回车确认候选词或英文字符时会直接触发搜索。
  2. `sns.js:843` `pollExport()` 与 `settings.js:735` `pollBackup()` 未在后台标签页（`document.hidden`）暂停轮询，且 `pollBackup()` 缺少 `failStreak` 断连熔断。
  3. `export.js` 与 `backup.js` 的 `destroy()` 未调用各自 `createDropdown`/`createDatePicker` 实例的 `.destroy()`，若弹层开启状态下切页会留下 `document` 级监听直至下一次点击。

---

## 四、P3：Modern Web 规范与产品体验打磨

### P3-1 暗色主题首屏闪烁（FOUC）与三态缺失

- **位置**：`siwx/ui/index.html:7`、`siwx/ui/app.js:453-458`、`app.js:890-895`
- **问题**：
  1. `<head>` 缺少 `<meta name="color-scheme" content="light dark">` 及防闪烁内联引导脚本；`initTheme()` 在加载完 `vue.global.prod.js`、`common.js`、`app.js` 之后才执行（`L880`），暗色模式下首屏存在明显白屏闪烁。
  2. `<meta name="theme-color" content="#f6f6f4">` 未随主题同步切换。
  3. 点击切换主题只写入 `'light'` / `'dark'`，无法清除覆盖恢复为「跟随系统」。
- **建议**：在 `<head>` 中加入 `<meta name="color-scheme" content="light dark">` 与极简同步内联脚本读取 `localStorage` 并更新 `color-scheme`/`theme-color`；支持切回系统默认并监听 `storage` 跨标签页同步。

### P3-2 弹窗无障碍（`<dialog>` + `inert`）与键盘可达性补齐

- **位置**：`chat.html:67`、`export.html:61`（及 `export.js:259` 手写遮罩点击）、`backup.html:121`、`sns.html:172-174`、`chat.js:951/1048`、`backup.css:136`、`stats.js:323`
- **问题**：
  1. 4 处页面级弹层均用 `<div class="...-modal">` 模拟，未启用原生 `<dialog>` + `.showModal()`，也未像 `app.js`/`onboarding.js` 那样给背景添加 `inert`，键盘 `Tab` 可穿透遮罩进入底层页面；`export.js:259` 手写点击遮罩关闭（按 Modern Web Guidance 应使用原生 `<dialog closedby="any">` 并配 `overscroll-behavior: contain`）。
  2. `chat.js` 的视频气泡 `.m-video` 声明了 `tabindex="0" role="button"`，但无 `Enter`/`Space` 键盘激活处理。
  3. `backup.css:136` 整账号全量模式下只用 `pointer-events: none` 禁用 `#b-list`，键盘仍可 Tab 选中会话复选框，应配合 `inert` 属性。
  4. `stats.js:323-343` 的 `countUp` JS 动画未检测 `matchMedia('(prefers-reduced-motion: reduce)').matches`。

### P3-3 产品交互体验统一

- **确认弹窗统一**：`export.js:707`、`settings.js:152`、`settings.js:562`、`sns.js:810` 仍使用阻塞式原生 `window.confirm()`，建议与 `onboarding.js` / `backup.js` 统一改为页内或原生 `<dialog>` 确认框，保证深浅主题与视觉一致。
- **查看大图体验对齐**：`chat.js:211` 点击图片跳出新标签页，且 `img.src` 已含 `&hq=1`（`L1061`）又再拼接了一次 `&hq=1`；建议去除重复参数，并考虑复用朋友圈页的页内灯箱体验。
- **日志导出口径透明化**：`logs.html:14` 的「下载」按钮直接请求 `/api/logs/export`（默认脱敏全量，忽略页面筛选与「清空」水位），与旁边的「复制日志」（只复制当前筛选后展示行）行为不同；建议在文案/提示中明确标注「下载完整脱敏日志」。

### P3-4 样式 Token 一致性与现代 JS API 收敛

- **硬编码色值清理**：`backup.css:145`（`#e64340`）、`sns.css:340`（`#1db954`）、`sns.css:429`（`#4a6499`）、`chat.css:387/390`（`#ffe58f`/`#6e5b1a`）绕过了 `app.css` 设计 token，建议收敛至语义变量。
- **现代 JS API 替换**（`legacy-scan` 检出项）：
  - 全站 26 处 `el.innerHTML = ''` 清空操作（`app.js`×2、`common.js`×1、`onboarding.js`×2、`backup.js`×9、`export.js`×6、`logs.js`×1、`settings.js`×3、`stats.js`×2）建议收敛为 `el.replaceChildren()`，避免触发 HTML 解析器并兼容 Trusted Types。
  - `sns.js:101` 的 `list.slice().sort(cmp)` 建议替换为 `list.toSorted(cmp)`。

---

## 五、实施建议与验证基线

1. **分批落地**：建议严格按 **P0 → P1 → P2 → P3** 四批推进，避免单次 PR 混入大规模跨页重构。
2. **发版与缓存戳提醒**（依据 `AGENTS.md`）：修改 `siwx/ui/` 下任意 JS/CSS 后，务必同步递增 `siwx/ui/common.js` 中的 `UI_VERSION` 与 `siwx/ui/index.html` 的 `?v=` 戳，并运行：
   - `python scripts/check_version_consistency.py`
   - `python -m pytest`
   - `python scripts/privacy_scan.py --staged`
