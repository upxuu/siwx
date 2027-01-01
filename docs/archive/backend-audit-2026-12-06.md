# SIWX 后端架构审查与优化清单（2026-12-06）

> **审查范围**：`siwx/` 全量后端模块（Web 服务与蓝图 `server.py` / `api_*.py`、编排与解密 `extract.py` / `pool.py` / `sqlcipher.py` / `strategies/`、数据与解析 `chat_store.py` / `chat_parse.py` / `stats.py`、导出引擎 `exporter.py` / `export_stream.py`、媒体与语音 `media.py` / `voice.py` / `sns*.py`、备份恢复 `backup.py` / `restore.py`、MCP 服务 `mcp_server.py`、插件体系 `plugins/`、路径与日志 `paths.py` / `discover.py` / `logger.py` / `logging_setup.py` / `tui.py`）。
> **审查方式**：静态源码走读、AST 导入/锁/SQLite 调用点全包分析，并结合人工复核校准口径（纯报告，不修改代码）。
> **行号口径**：以当前工作区源码为准；修改后若行号偏移，请按函数名与符号定位。
> **隐私声明**：本文不含任何真实账号标识、聊天内容或本地路径用户名段。

---

## 总览

| 级别 | 条目数 | 核心议题 | 建议处理节奏 |
| :--- | :---: | :--- | :--- |
| **P0** | 4 | 缓存永久失真 bug、无锁并发读写竞态、配置写入 TOCTOU、`paths.data_dir()` 旁路导致只读目录风险 | 第一批优先修复 |
| **P1** | 5 | 非 Web 核心层反向耦合 Flask、`server.py` 单体过重、四套任务槽碎片化、TUI 每秒裸扫盘 + DPAPI、导出池与多格式重复回放 | 第二批收敛架构 |
| **P2** | 5 | SQLite 只读访问与冗余扫描、单会话统计 4 趟扫表、`media` 元数据重复加载、MCP 全量构建切片、日志/任务轮询重算 | 第三批性能优化 |
| **P3** | 4 | 发送者归一化三处重复、账号/会话/日志读取重复、跨平台小瑕疵与死代码清理 | 第四批收尾清理 |

---

## 一、P0：并发安全、缓存正确性与路径可靠性

### P0-1 `media._BACKUP_INDEX` 永久缓存且无失效机制（真 Bug）

- **位置**：`siwx/media.py:97-117`（`_BACKUP_INDEX`、`_backup_index_for()`）
- **根因**：`_backup_index_for(backup_root)` 将 `backup_root -> {md5: [Path]}` 永久写入进程级字典 `_BACKUP_INDEX`，既没有文件/目录签名，也没有 TTL 或主动失效入口。
- **影响**：若用户在进程内先浏览过聊天图片（使 `from_backup()` 初始化了 `_BACKUP_INDEX`，哪怕当时为空 `{}`），随后再执行设置页的“全量媒体备份”写入新图，在服务重启前后续看图与导出均无法命中新备份的媒体文件。
- **修法**：
  - 为 `_BACKUP_INDEX` 增加目录/文件签名（或短 TTL + 备份任务完成时主动调用失效函数），并在写入与读取路径统一持有 `_BACKUP_INDEX_LOCK`。

### P0-2 `chat_store` 与 `media` 进程内缓存缺少线程锁或淘汰上限

- **位置**：
  - `siwx/chat_store.py:238-266`（`_CONTACT_EXISTS_CACHE`）
  - `siwx/chat_store.py:35, 366-403`（`_CONTACT_CACHE`）
  - `siwx/media.py:120-121, 548-568`（`_CACHE_ROOTS_MEMO`）
- **根因**：
  1. `_CONTACT_EXISTS_CACHE` 在 `_contact_exists()` 中读写**完全无锁**，且无容量上限。
  2. `_CONTACT_CACHE` 在 `_contact_names_for()` 中以 `(str(p), tuple(wanted))` 为键缓存子集结果（虽受 `_CACHE_LOCK` 保护），但没有任何淘汰策略；不同会话列表/查询组合会持续累积，形成无界内存增长。
  3. `_CACHE_ROOTS_MEMO` 在 `_wechat_cache_roots()` 中虽有 60 秒 TTL（`_CACHE_ROOTS_TTL = 60.0`），但跨多线程（Flask `threaded=True`）读写无锁。
- **修法**：
  - `_CONTACT_EXISTS_CACHE` 与 `_CACHE_ROOTS_MEMO` 补齐锁保护；`_CONTACT_CACHE` 改为“每账号仅缓存全量映射或有界 LRU 子集”，避免组合键无限膨胀。

### P0-3 `_backup_job` 读写锁不对等，写侧普遍未持 `_backup_lock`

- **位置**：`siwx/server.py:1304-1386`（`_backup_job`、`_run_media_backup`、`api_media_backup_start`、`api_media_backup_cancel`、`api_media_backup_status`）
- **根因**：状态查询端点 `api_media_backup_status`（`L1383`）与启动/取消前置检查（`L1348`、`L1369`）均持有 `_backup_lock`，但后台线程 `_run_media_backup`（`L1310-L1335`）、日志回调 `jlog()`（`L1356-L1359`）以及 `api_media_backup_cancel` 追加日志（`L1373`）**均未持锁直接改写 `_backup_job` 与 `_backup_job["logs"]`**。
- **影响**：在 CPython GIL 下 `list.append` / 字典单键赋值本身不会引发解释器崩溃，但读侧在 `_backup_lock` 内迭代 `_backup_job["logs"]` 脱敏时，写侧可能并发执行 `del _backup_job["logs"][:100]`，导致日志快照漏行/错位，或读到 `ok` / `done` / `report` 跨字段更新不一致的中间态。
- **修法**：所有对 `_backup_job` 及其 `logs` 的读写统一纳入 `_backup_lock`（或迁移到统一的 `TaskSlot` 抽象）。

### P0-4 配置文件写锁缺失、固定 `.tmp` 竞态与 `paths.data_dir()` 旁路

- **位置**：
  - 锁/临时文件：`siwx/api_settings.py:56-75`（`save_auto_sync` / `mark_auto_sync_result`）、`siwx/mcp_server.py:83-88`（`save_config`）、`siwx/discover.py:147-151`（`save_manual_data_dirs`）
  - 根目录旁路：`siwx/plugins/loader.py:43-48`（`plugins_root`）、`siwx/plugins/config.py:21-25`（`config_root`）、`siwx/api_settings.py:32-33`（`_auto_sync_file`）、`siwx/logging_setup.py:18, 58`（`log_dir`）
- **根因**：
  1. `save_auto_sync()` 与后台同步调度线程调用的 `mark_auto_sync_result()` 均采用无锁“读-改-写”模式，且使用固定临时文件 `auto_sync.json.tmp`，并发时存在覆盖丢失与 `os.replace` 冲突风险；`mcp_server.save_config()` 与 `discover.save_manual_data_dirs()` 同样使用固定 `.tmp` 名。
  2. `plugins/loader.py` 与 `plugins/config.py` 直接硬编码拼接 `LOCALAPPDATA / USERPROFILE / "."`，绕过了 `paths.data_dir()`——导致 `SIWX_DATA_DIR` 环境变量无法隔离插件与插件配置，且 macOS/Linux 下路径不符合规范。
  3. `api_settings._auto_sync_file()` 将 `auto_sync.json` 放在 `paths.app_root()`、`logging_setup.py` 将日志目录放在 `paths.app_root() / "logs"`；当软件打包安装在只读目录（如 macOS `.app` bundle 或受限的 Program Files）时存在不可写风险。
- **修法**：
  - 收敛统一的 `atomic_write_json(path, data, lock=...)` 工具函数（使用 `tempfile.mkstemp` + `os.replace`）。
  - 将插件目录、插件配置与 `auto_sync.json` 统一迁至 `paths.data_dir()`（保留向后兼容读取与迁移）；评估将打包态日志目录也统一收敛或按可写回退到 `paths.data_dir() / "logs"`。

---

## 二、P1：架构分层、任务模型与关键性能瓶颈

### P1-1 非 Web 核心层反向依赖 `siwx.api_chat`，连带拉入 Flask 依赖链

- **位置**：
  - `siwx/exporter.py:23-25`（顶层 `from siwx.api_chat import ...`）
  - `siwx/export_stream.py:16-20`（顶层 `from siwx.api_chat import ...`）
  - `siwx/mcp_server.py:24-26`（顶层 `from siwx.api_chat import ...`）
  - `siwx/api_sns.py:379`（`friends()` 内延迟 `from siwx.api_chat import _contact_names`）
- **根因**：虽然底层的 `chat_store.py` 与 `chat_parse.py` 已经拆出，但 `exporter`、`export_stream`、`mcp_server` 仍通过 `api_chat.py` 的兼容再导出表获取符号；而 `api_chat.py:22-28` 在模块顶层导入了 `flask`、`media`、`sns_cdn`、`voice`、`plugins.chat_bridge`。
- **影响**：
  - MCP 服务进程（`python run.py mcp`）在无 Web 需求下完整加载 Flask/Werkzeug 及插件桥接层。
  - `exporter._decrypt_media_parallel` 的子进程入口 `_decrypt_one`（`exporter.py:523`）位于 `exporter.py` 顶层；在 Windows `spawn` 模式下，每次反序列化执行 `_decrypt_one` 都会在每个 worker 进程重演一次 `exporter` → `api_chat` → `flask` 的导入开销。
- **修法**：
  - 将 `exporter.py`、`export_stream.py`、`mcp_server.py` 与 `api_sns.py` 的导入全部改为直接指向 `siwx.chat_store` 与 `siwx.chat_parse`；同时将轻量的 `_decrypt_one` worker 移出 `exporter.py`（或放入无重依赖的 `media.py` / 专用 worker 模块）。

### P1-2 `siwx/server.py` 单体过重（1553 行）且具有重型导入期副作用

- **位置**：`siwx/server.py:1-1553`（尤其是 `L27-L45`、`L176-L213`）
- **根因**：单个文件承载了日志/崩溃钩子初始化、全局 `Flask` 实例化、`PLUGIN_REPORT = _load_plugins()` 与插件蓝图挂载、Host/Origin 安全中间件、静态页面与 `?v=` 改写路由、全局 `_job` 任务编排（7 种 `_job_*` handler）、4 源日志合并器、全量媒体备份 API、`/api/status` 缓存、auto-sync 调度线程以及 TUI `run_server()` 入口。
- **影响**：任何测试或工具只需 `import siwx.server` 就会在模块加载期触发文件日志创建、全局 `sys.excepthook` 覆写及插件扫描加载；职责边界模糊，不利于独立测试与模块维护。
- **修法**：
  - 拆分为 `app_factory.py`（`create_app()` + 中间件/蓝图注册）、`jobs.py`（任务槽与 7 个任务处理器）、`log_view.py`（4 源日志聚合）与 `api_media_backup.py`（媒体备份蓝图）。

### P1-3 四套雷同的全局单例任务槽，接口与能力不统一

- **位置**：
  - `siwx/server.py:217-293`（主任务槽 `_job` + `_lock` + `_cancel_event`）
  - `siwx/server.py:1304-1386`（媒体备份槽 `_backup_job` + `_backup_lock` + `_backup_cancel`）
  - `siwx/api_backup.py:23-26, 130-194`（加密备份槽 `_job` + `_lock`，无取消机制）
  - `siwx/api_backup.py:198-200, 273-354`（恢复任务槽 `_restore_job` + `_restore_lock`，无取消机制）
- **根因**：四处各自手写了一套几乎同构的状态字典、锁、日志截断（`del logs[:N]`）、后台线程启动与状态读取脱敏逻辑；其中两套有取消事件、两套无取消机制，且字段命名也不完全一致（`report` vs `result`、`progress: dict` vs `progress: int`）。
- **修法**：抽取通用的 `TaskSlot` / `JobRunner` 组件，统一锁保护、环形日志裁剪、脱敏输出、进度结构与可选的协作式取消支持。

### P1-4 TUI 状态栏 `_status_getter()` 绕过 `/api/status` 缓存，每秒裸扫盘符与 DPAPI 解密

- **位置**：`siwx/server.py:1504-1527`（对比 `L869-L926`）与 `siwx/tui.py:282-291`
- **根因**：`/api/status` 已经为避开高频全盘扫描增加了 8 秒 TTL 缓存 `_status_scan_cache`；但 `run_server()` 交给 TUI 状态栏的 `_status_getter()` 由 `tui.py` **每 1 秒轮询一次**，每次均无缓存直接执行：
  1. `find_wechat_pids()`（枚举全部系统进程）
  2. `find_wechat_data_dirs()`（遍历 `A:\`–`Z:\` 盘符与 `Users/` 目录，并重读校验 `wechat_paths.json`）
  3. `keystore.load()`（读取 `keystore.bin` 并调用 Win32 `CryptUnprotectData` 解密）
- **影响**：只要 Web 控制台保持打开，后台每 1 秒就会产生一次磁盘/驱动器探测与 DPAPI 解密开销。
- **修法**：在 `_status_getter()` 中复用 `/api/status` 的短 TTL 快照缓存（或对 `find_wechat_data_dirs()` 与 `keystore.load()` 引入基于事件失效/更长 TTL 的进程内缓存）。

### P1-5 多会话导出逐会话重建进程池，且多格式导出重复重放 `message_stream`

- **位置**：
  - 进程池生命周期：`siwx/exporter.py:449-498`（`_decrypt_media_parallel`）与 `L1596-L1682`（`run_export_multi`）
  - 多遍扫描：`siwx/exporter.py:1177-1179`（`_collect_metadata`）与 `L989-L1046`（`_write_export_formats`）
- **根因**：
  1. `run_export_multi` 批量导出多个会话时，每个包含 >=2 张图片的会话都在 `_decrypt_media_parallel` 内新建并销毁一次 `multiprocessing.Pool(n)`。在 Windows `spawn` 模式下，批量导出上百个会话会反复冷启动数百个 Python 子进程。
  2. 先由 `_collect_metadata` 完整遍历一遍 `message_stream`（查库 + zstd 解压 + XML 解析），随后 `_write_export_formats` 对**每一种格式**再次完整重放一次 `message_stream`（导出 $N$ 种格式 = $1 + N$ 遍全量解析）。
- **修法**：
  - 由 `run_export_multi` 在批量任务外层按需创建并跨会话复用同一个进程池，结束后统一关闭。
  - 在 `_write_export_formats` 中将单次 `message_stream` 产出的消息在同一次迭代内扇出（fan-out）给所有目标格式的写入器，将 $1 + N$ 遍降为最多 $2$ 遍。

---

## 三、P2：SQLite 访问模式、局部性能与轮询优化

### P2-1 `siwx/` 包内 67 处 `sqlite3.connect` 缺乏统一只读封装

- **位置**：`siwx/` 包内共 67 处 `sqlite3.connect(...)` 调用（统计口径仅限 `siwx/` 包，不含 `tests/` 与 `scripts/`），其中仅 `api_sns.py`、`sns.py`、`stats.py`、`mcp_server.py` 部分使用了 `file:{db}?mode=ro, uri=True`，而 `api_chat.py`、`chat_store.py`、`chat_parse.py`、`export_stream.py`、`media.py`、`voice.py` 仍直接 `sqlite3.connect(db)`。
- **影响**：无法从连接层防止只读查询意外建库或写锁竞争，也缺少统一的 `busy_timeout` / 只读 `PRAGMA`（如 `temp_store=MEMORY`、`cache_size`）与连接上下文管理。
- **修法**：封装统一的 `open_readonly_db(path)` 上下文管理器，对 `output/<wxid>/` 下的静态解密库统一采用 `?mode=ro`（并按需配合只读优化 `PRAGMA`）。

### P2-2 `api_chat.messages()` 冗余复查分片与 `conversation_stats()` 4 趟全表扫描

- **位置**：
  - `siwx/api_chat.py:428-493`（`messages()`）
  - `siwx/api_chat.py:597-628`（`conversation_stats()`）
- **根因**：
  1. `messages()` 在传入 `before` 游标时，先循环打开各分片读取消息，随后在 `L482-L493` 为判定 `has_newer` **第二次重新打开所有分片**执行 `SELECT 1 ... WHERE create_time >= ? LIMIT 1`（此外 SQL 层只写 `ORDER BY create_time DESC` 未带 `local_id DESC`，同秒边界多条时依赖行序）。
  2. `conversation_stats()` 对每个分片依次执行 4 条独立 SQL 全表扫描（总览计数、`GROUP BY local_type`、`GROUP BY day`、`GROUP BY hour`），而同仓 `stats.py` 早已证明通过一次扫描物化 `TEMP TABLE` 或单趟聚合可以成倍提速。
- **修法**：`has_newer` 合并进首次分片连接的查询中；`conversation_stats()` 借鉴 `stats.py` 合并为单趟扫描。

### P2-3 `media.py` 高频热路径重复打开 `hardlink.db` 与重读 `media_key.json` / `kvcomm`

- **位置**：`siwx/media.py:472-493`（`candidate_keys`）与 `L498-L545`（`resolve_image_path`）
- **根因**：每次解密未命中图片内存缓存的图片时：
  - `resolve_image_path` 都要重新 `sqlite3.connect(hardlink.db)`，除查询图片外还重复读取几乎静态的 `dir2id` 映射表与 `db_info.uuid`。
  - `candidate_keys` 每次都要重读解析磁盘 JSON `media_key.json` 并执行多组 `glob` 扫描 `kvcomm` 目录。
- **修法**：按 `hardlink.db` 文件签名缓存 `dir2id` 与 `storage_root`；在内存中缓存 `media_key.json` 与 `kvcomm` code 列表（`remember_key` 写入时同步更新或设短 TTL）。

### P2-4 `mcp_server.tool_get_messages` 全量解码整段会话后切片 & `_write_sqlite_batch` 逐行提交

- **位置**：
  - `siwx/mcp_server.py:227-239, 250-258`（`tool_get_messages`、`tool_search_messages`）
  - `siwx/exporter.py:1497-1542`（`_write_sqlite_batch`）
- **根因**：
  1. `mcp_server` 的 `tool_get_messages` 调用 `chat_parse.build_messages()`，把会话所有分片的消息**全量加载、zstd 解压、XML 解析并构造双份字段字典**，最后只取 `msgs[-limit:]`（默认 100 条）；单会话数万条时延迟与内存开销极高。
  2. `_write_sqlite_batch` 使用逐条 `conn.execute("INSERT ...")` 写入导出 SQLite 文件，未利用 `executemany` 批量写入或对新建导出库设置 `PRAGMA synchronous = OFF`。
- **修法**：为 MCP 路径提供按游标/倒序 `LIMIT` 的分片查询接口（或流式早期终止）；`_write_sqlite_batch` 改用 500–1000 条批量的 `executemany`。

### P2-5 `/api/logs` 与 `/api/job` 轮询存在全量重读与重复正则脱敏开销

- **位置**：`siwx/server.py:1115-1158`（`_merged_logs`）与 `L1243-L1263`（`api_job`）
- **根因**：
  1. 每次前端轮询 `/api/logs` 都会从磁盘读取最多 256KB `siwx.log` + 64KB `mcp.log`、逐行 `datetime.strptime` 解析时间、与内存缓冲合并排序去重，再过一遍脱敏正则表。
  2. `/api/job` 每次返回完整 `_job["logs"]`（最多 1200 条），并在每次轮询时对全部历史日志重新执行 `_desensitize_item`。
- **修法**：`/api/job` 支持 `?since=<offset>` 增量游标返回（该项在 `docs/deferred-improvements-2026-10-11.md` §五 已登记待办）；`_merged_logs` 可缓存按文件 `(size, mtime_ns)` / 偏移增量 tail 的结果，避免静态时段反复解析磁盘文件。

---

## 四、P3：代码重复收敛与轻量清理

### P3-1 消息发送者判定与 `is_me` 归一化逻辑三处重复

- **位置**：`siwx/chat_parse.py:842-914`（`build_messages`）、`siwx/chat_parse.py:918-971`（`_enrich_chat_row`）、`siwx/export_stream.py:31-114`（`_enrich_row`）
- **现状**：`SENDER_PREFIX_RE` 仅在 `chat_parse.py:35` 定义一次并由 `export_stream.py` 导入，但紧随其后的约 25–30 行“剥离发送者前缀 → 查 `Name2Id` → 私聊/群聊 `origin == 1` 回退 → `self_ids` 判定 → 本人后缀归一到 `my_base`”逻辑在三处逐字重复。此前多次针对群聊/设备后缀的修复都必须三处同步修改。
- **修法**：下沉为 `chat_parse.resolve_sender(...)` 公共辅助函数。

### P3-2 账号列表、会话列表、本人别名与日志 tail 多处分叉实现

- **位置**：
  - 账号枚举重复：`siwx/api_chat.py:60-67` 与 `siwx/mcp_server.py:143-150`
  - 会话列表分叉：`siwx/api_chat.py:145-231` vs `siwx/mcp_server.py:166-189`（MCP 侧 `_session_list` 缺少 `_is_ghost_session` 过滤、`Name2Id` 降级与 `_SESSION_CACHE`）
  - 本人 wxid 别名推导分叉：`siwx/api_sns.py:119-128`（`_self_aliases`）vs `siwx/media.py:223-238`（`wxid_key_variants`，`api_chat.avatar` 已切换至此）
  - MCP 日志读取重复：`siwx/server.py:1030-1059`（`_tail_mcp_log`）vs `siwx/api_mcp.py:56-78`（`logs`）
- **修法**：账号/会话查询收口至 `chat_store.py` 供 Web 与 MCP 同源消费；`api_sns._self_aliases` 复用 `media.wxid_key_variants`；MCP 日志 tail 收口为一个辅助函数。

### P3-3 插件 `wechat_running` 条件硬编码仅限 Windows

- **位置**：`siwx/plugins/conditions.py:52-59`
- **现状**：`ConditionContext.build()` 在调用 `find_wechat_pids()` 前加了 `if _platform.system() == "Windows":` 门控，而 `discover.find_wechat_pids()` 已实现 macOS（`WeChat`）与 Linux（`wechat`）检测。去掉该平台分支即可让插件页 `wechat_running` 条件跨平台生效。

### P3-4 死代码与局部日志口径不一致

- **位置**：
  - `siwx/export_stream.py:23-25`：`_KEEP_FIELDS` 元组从未被引用（且 `docs/deferred-improvements-2026-10-11.md` §三 已指出若启用会破坏 JSON 无损转换前提，建议直接清理或加注释说明）。
  - `siwx/api_chat.py:115-121`：定义了局部 `_log()` 直接写标准库 `logging.getLogger("siwx").info`，与同模块顶层引入的 `_logger`（`siwx.logger`）口径混用，可统一收敛到 `_logger`。

---

## 五、建议重构路线

1. **第一阶段（止血与正确性，最小 diff）**：修复 `media._BACKUP_INDEX` 失效、补齐 `_backup_job` 与 `chat_store` 缓存锁/上限、统一配置文件写入锁与 `mkstemp`。
2. **第二阶段（解耦与减负）**：将 `exporter` / `export_stream` / `mcp_server` / `api_sns` 的导入从 `api_chat` 切回 `chat_store` / `chat_parse`，抽离轻量媒体解密 worker；下沉 `resolve_sender()` 与共享账号/会话查询。
3. **第三阶段（性能提速）**：复用 `_status_getter()` 缓存、在 `run_export_multi` 外层共享 `Pool`、合并 `conversation_stats()` 与 `messages()` 的重复扫描、改进 `mcp_server.tool_get_messages` 分片分页读取与 `/api/job` 增量游标。
4. **第四阶段（工程化整理）**：拆分 `server.py` 为应用工厂 + 统一 `TaskSlot`，并将插件目录/配置与 `auto_sync.json` 收口到 `paths.data_dir()`。
