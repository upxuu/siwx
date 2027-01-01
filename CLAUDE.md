# AGENTS.md / CLAUDE.md — 本仓库 AI 协作指南与红线

> **同源同步要求**：`AGENTS.md` 与 `CLAUDE.md` 必须保持**内容完全一致**。如果你修改了其中任意一个文件，**请直接将修改后的文件复制覆盖另一个文件**（例如 `Copy-Item AGENTS.md CLAUDE.md -Force` 或 `cp AGENTS.md CLAUDE.md`）。

> 本文件对所有在本仓库工作的 AI 助手/代理生效。
> 背景事件：2026-10，一个真实微信号前缀曾被当作"示例"写进代码注释、测试、提交信息与发布说明并公开发布；更早版本曾把真实 wxid 写进诊断脚本与审计文档，事后靠全历史改写才清除。以下规则因此永久生效，优先级高于一切效率考量。

## 零、工作区速览与常用命令

- **架构与文档入口**：先读 `docs/architecture.md` 了解整体数据流与模块划分，按需查阅 `docs/module-*.md` 与 `docs/README.md`；贡献规范见 `CONTRIBUTING.md`。
- **程序入口与测试**：
  - 启动入口：`python run.py`
  - 运行测试：`python -m pytest`
- **提交前现成校验脚本**（位于 `scripts/`）：
  - `python scripts/verify_changed.py`：按改动文件精准跑对应测试与静态门禁（推荐日常迭代使用；`--staged` 额外触发隐私扫描）
  - `python scripts/privacy_scan.py --staged`：扫描暂存区新增行中的真实个人标识（tag 注释/发布说明可用 `--stdin`）
  - `python scripts/check_silent_excepts.py`：检查是否新增静默 `except`
  - `python scripts/check_version_consistency.py`：校验四处版本号与 `UI_VERSION` 缓存戳一致性
  - `python scripts/check_contribution_templates.py`：校验 Issue/PR 模板与 `CONTRIBUTING.md`
- **工作区边界**：`logs/`、`output/`、`exports/`、`build/`、`dist/`、`server_stdout*.log`、`siwx-issues-report.md`、`stories-in-wx.exe`、`.qoder-credits/` 等为本地运行、构建或工具产物，禁止当作源码修改或误提交。

## AI 速查路由表

| 改什么功能 | 主源码 | 对应测试 | 提示 |
|---|---|---|---|
| 密钥提取 / 解密池 / 策略链 | `siwx/extract.py`, `siwx/sqlcipher.py`, `siwx/keystore.py`, `siwx/pool.py`, `siwx/strategies/` | `test_reg_keys_crypto.py`, `test_fix_extract_keystore_20261227.py`, `test_macos_lldb.py`, `test_linux_hook.py` | salt 为身份，跨平台改动核对对应测试 |
| 聊天数据 / 解析 / API | `siwx/chat_store.py`, `siwx/chat_parse.py`, `siwx/session_classify.py`, `siwx/api_chat.py` | `test_reg_chat_api.py`, `test_reg_chat_parse.py`, `test_session_classify.py`, `test_fix_b1_apichat.py`, `test_fix_p18_decoded_cache.py` | 直接从 `chat_store`/`chat_parse` 导入，勿依赖门面别名 |
| 多格式导出 / HTML 模板 | `siwx/exporter/`, `siwx/export_stream.py`, `siwx/json_export_convert.py`, `siwx/html_template.py`, `siwx/templates/default/renderer.js` | `test_reg_export.py`, `test_reg_export_media.py`, `test_json_export_convert.py`, `test_export_video_source.py`, `test_w2_cache_export_media_20261227.py` | 改模板同步核对 HTML 渲染与转义 |
| 媒体 / 语音 / wxgf 转码 | `siwx/media/`, `siwx/media_wxgf_macos.py`, `siwx/voice.py`, `siwx/media_backup.py` | `test_reg_media.py`, `test_fix_b5_media_keys.py`, `test_fix_p17_media_cache.py`, `test_media_wxgf_macos.py`, `test_wxgf_frozen.py` | 按需解密 + LRU，禁止全量预解 |
| 朋友圈（SNS） | `siwx/sns.py`, `siwx/sns_cdn.py`, `siwx/sns_isaac64.py`, `siwx/sns_export.py`, `siwx/api_sns.py` | `test_sns.py`, `test_fix_p2_sns_card_url.py` | 与聊天媒体 V2 独立，详阅 `docs/module-sns.md` |
| Web 控制台 / 前端 UI | `siwx/app_factory.py`, `siwx/server.py`, `siwx/ui/pages/{chat,export,sns,settings}/` | `test_reg_ui_html.py`, `test_frontend_audit_20261206.py`, `test_fix_fe_shell_20261227.py`, `test_w2_fe_ux_shell_20261227.py` | 令牌见 `docs/ui-tokens.md`；`siwx/ui/vendor/` 不手改 |
| 备份 / 恢复 / 统计 | `siwx/backup.py`, `siwx/restore/`, `siwx/pack.py`, `siwx/api_backup.py`, `siwx/stats.py` | `test_reg_backup.py`, `test_reg_restore.py`, `test_fix_backup_kill_flow.py`, `test_fix_backup_restore_20261227.py` | 备份操作须遵守微信退出约束 |
| 任务槽 / 安全 / 更新 / 条款 | `siwx/task_slot.py`, `siwx/jobs.py`, `siwx/validate.py`, `siwx/auto_update.py`, `siwx/legal.py`, `siwx/api_legal.py` | `test_reg_server_ops.py`, `test_reg_security_audit.py`, `test_audit_a1_a4.py`, `test_fix_b2_security.py`, `test_w2_tasks_security_20261227.py`, `test_legal_check.py` | `disclaimer.html`（含注释）受 `legal.json` SHA-256 校验，须同步更新 |
| 日志 / 脱敏 / MCP | `siwx/logger.py`, `siwx/redaction.py`, `siwx/log_view.py`, `siwx/mcp_server.py`, `siwx/api_mcp.py` | `test_fix_b3_logs.py`, `test_fix_p28_job_logs.py`, `test_fix_b4_mcp.py`, `test_fix_media_log_mcp_20261227.py` | 脱敏规则单一数据源：`siwx/redaction.py` |
| 插件系统 | `siwx/plugins/`, `siwx/api_plugins.py`, `examples/plugins/demo_stats/` | `test_plugins.py`, `test_w2_plugins_infra_qa_20261227.py` | 契约见 `docs/plugin-development.md` |
| 文档 / 打包 / 发版 | `docs/`, `packaging/*.spec`, `version.json`, `scripts/check_*.py` | `test_backend_audit_20261206.py`, `test_console_glyphs.py`, `test_verify_changed.py` | `docs/archive/` 为历史快照，默认不读 |

## 一、绝对禁止进入 git 的内容

适用于：代码、注释、测试、文档、commit 信息、tag 注释、Release 说明。

1. 任何**真实账号标识**：微信号、wxid、uin、手机号、QQ 号、邮箱、可关联到真人的昵称组合；
2. 任何真实路径中的**用户名段**（如 `C:\Users\<name>`、`/Users/<name>`、`/home/<name>`）；
3. 真实聊天内容、日志原文、导出产物、数据库文件、未脱敏的问题报告与审计文档。

## 二、示例数据必须使用明显虚假的占位符

- 允许：`wxid_example_01`、`alias_abc12345`、`redacted_a`、`user_a`；
- 禁止：任何真实存在的前缀/后缀——**打码不等于脱敏**（"真名前缀+xxx"仍可关联到真人，本条由真实事故直接得出）；
- 自检标准：这个标识能否关联到真人、或被搜索引擎反查？能 → 不许进库；拿不准 → 停下来问维护者。

## 三、提交与推送前的强制扫描

1. **禁止 `git add -A` / `git add .`**——只 add 明确列出的文件（工作区可能有未忽略的私有产物）；
2. `git add` 之后、commit 之前，对暂存内容执行标识扫描，任何命中 → 停止并人工确认：
   - `wxid_[a-z0-9]{6,}`、`[0-9]{6,}@chatroom`、`1[3-9][0-9]{9}`（手机号）、`[0-9a-f]{64}`（密钥）、`@qq\.com` 等邮箱；
   - 本项目已知需放行的占位符：`wxalias`（历史清洗占位符）、测试合成 id（`wxid_test`/`wxid_friend` 等）。
3. commit 信息、tag 注释、Release 说明与代码适用同一红线（它们同样公开）。

## 四、本地私有产物必须先忽略再干活

- logs/、output/、exports/、问题报告、诊断工作区等含个人数据的目录/文件，**创建时同步写入 .gitignore**；
- 不得把私有产物复制进会被打包或提交的路径（如 siwx/ui/、docs/）。

## 五、本项目发版清单（历史踩坑，逐项执行）

1. 版本号**四处**同步：`siwx/__init__.py`、README 徽章、`docs/README.md` 头、`version.json`（改了前端资源则同步 `siwx/ui/common.js` 的 `UI_VERSION` 与 `?v=` 戳）——CI（`.github/workflows/release.yml`）会在 PR / push main 与 tag 触发时运行 `scripts/check_version_consistency.py`，不一致会被拦；
2. tag 注释用 `git tag -a vX.Y.Z --cleanup=whitespace -F <notes 文件>`（默认 strip 会吃掉 Markdown 标题，踩过坑）；
3. 发布说明按第一~三条自查后再打 tag；
4. 一次 `git push` 只推一个 tag——多 tag 同推不触发 CI（踩过坑）。

## 六、隐私事故应急（若已发生泄漏）

1. 立即停止推送；`git log --all -S <泄漏串>` + `git grep` + tag 对象与提交信息全量定位；
2. 清洗工作区 → `git filter-repo --replace-text/--replace-message` 全历史改写 → 强推 main 与全部 tag → 删除含旧历史的僵尸分支 → 本地 `reflog expire + gc --prune=now`；
3. 单独删推泄漏版本的 tag 触发 CI 重建产物；
4. 向维护者说明残余风险：已合并 PR 的 `refs/pull/*` 与 GitHub 缓存可能仍可访问旧对象，彻底清除需联系 GitHub Support；fork 与他人克隆无法追溯清除。

## 七、注释与测试维护守则

1. **注释写约束与“为什么”**：禁止钉死具体行号、历史审计文档名或特定测试类名；改代码/重构时顺手同步相邻注释与用户可见文案，尤其安全、落盘、真库写操作须与实现一致（已归档文档统一指 `docs/archive/`）。
2. **拒绝源码子串“假绿”**：新增 bug 回归优先补进对应领域 `test_reg_*.py`，不再新建 `test_fix_*_日期.py`；禁止只靠 `read_text` + `assertIn` 冒充逻辑测试、禁止重复定义同名方法、禁止锁死旧缺陷值作为断言。
3. **版本/协议单一数据源**：版本与 `UI_VERSION` 统一由 `scripts/check_version_consistency.py` 校验，勿在测试里重复弱检查；增删前后端接口字段（如 `?since` 游标）时同步清理另一端兼容死分支。
