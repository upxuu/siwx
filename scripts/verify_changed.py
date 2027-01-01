#!/usr/bin/env python3
"""按变更文件运行定向验证门禁（pytest + 仓库静态检查脚本）。

用法：
    python scripts/verify_changed.py
    python scripts/verify_changed.py --staged
    python scripts/verify_changed.py --all
    python scripts/verify_changed.py --dry-run
    python scripts/verify_changed.py siwx/chat_parse.py tests/test_export_issues_20261231.py

只依赖 Python stdlib，兼容 Windows cp936/UTF-8 控制台。
新增或拆分模块/测试文件后，只需更新下方 `PATH_TO_TESTS` 映射表。
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass, field
import fnmatch
from pathlib import Path
import subprocess
import sys

REPO_ROOT = Path(__file__).resolve().parents[1]

# 共享测试基础设施变更时，退回全量 pytest。
FULL_PYTEST_FILES = frozenset({
    "tests/fixtures.py",
    "tests/_base.py",
    "tests/_reg_helpers.py",
})

# ── 数据驱动映射表：(POSIX 路径或 glob 模式, 目标测试文件元组) ──────────────
# 维护提示：按模块职责维护；新增或拆分模块/测试文件后同步增删此处条目。
PATH_TO_TESTS: dict[str, tuple[str, ...]] = {
    # 导出 / HTML 模板 / 语音 / 消息解析
    "siwx/chat_parse.py": (
        "tests/test_export_issues_20261231.py",
        "tests/test_backend_audit_20261206.py",
    ),
    "siwx/export_stream.py": (
        "tests/test_export_issues_20261231.py",
        "tests/test_backend_audit_20261206.py",
        "tests/test_w2_cache_export_media_20261227.py",
        "tests/test_reg_export.py",
        "tests/test_reg_chat_parse.py",
    ),
    "siwx/exporter/*": (
        "tests/test_export_issues_20261231.py",
        "tests/test_export_video_source.py",
        "tests/test_backend_audit_20261206.py",
        "tests/test_w2_cache_export_media_20261227.py",
        "tests/test_fix_b5_pipeline.py",
        "tests/test_fix_media_log_mcp_20261227.py",
        "tests/test_fix_p2_smoke_endpoints.py",
        "tests/test_reg_export.py",
        "tests/test_reg_export_media.py",
    ),
    "siwx/html_template.py": (
        "tests/test_w2_cache_export_media_20261227.py",
        "tests/test_reg_ui_html.py",
    ),
    "siwx/json_export_convert.py": (
        "tests/test_json_export_convert.py",
        "tests/test_w2_cache_export_media_20261227.py",
        "tests/test_fix_b5_pipeline.py",
        "tests/test_reg_export.py",
    ),
    "siwx/voice.py": (
        "tests/test_export_issues_20261231.py",
        "tests/test_w2_cache_export_media_20261227.py",
        "tests/test_reg_media.py",
        "tests/test_reg_export_media.py",
    ),
    "siwx/templates/default/*": (
        "tests/test_w2_cache_export_media_20261227.py",
        "tests/test_reg_ui_html.py",
    ),
    # 媒体 / 缓存 / 统计
    "siwx/media/*": (
        "tests/test_export_video_source.py",
        "tests/test_fix_p17_media_cache.py",
        "tests/test_wxgf_frozen.py",
        "tests/test_fix_b5_media_keys.py",
        "tests/test_fix_b5_pipeline.py",
        "tests/test_fix_b1_pipeline.py",
        "tests/test_fix_media_log_mcp_20261227.py",
        "tests/test_media_wxgf_macos.py",
        "tests/test_backend_audit_20261206.py",
        "tests/test_reg_media.py",
        "tests/test_reg_export_media.py",
    ),
    "siwx/media_backup.py": (
        "tests/test_fix_b1_pipeline.py",
        "tests/test_media_wxgf_macos.py",
        "tests/test_reg_media.py",
    ),
    "siwx/media_worker.py": (
        "tests/test_backend_audit_20261206.py",
    ),
    "siwx/media_wxgf_macos.py": (
        "tests/test_media_wxgf_macos.py",
        "tests/test_fix_b1_pipeline.py",
    ),
    "siwx/stats.py": (
        "tests/test_w2_cache_export_media_20261227.py",
        "tests/test_fix_b5_pipeline.py",
        "tests/test_reg_chat_api.py",
    ),
    "siwx/wx_faces.py": (
        "tests/test_w2_cache_export_media_20261227.py",
        "tests/test_sns.py",
        "tests/test_reg_ui_html.py",
    ),
    "siwx/wx_maps.py": (
        "tests/test_w2_cache_export_media_20261227.py",
        "tests/test_reg_ui_html.py",
    ),
    # 备份 / 恢复 / 打包
    "siwx/backup.py": (
        "tests/test_fix_backup_restore_20261227.py",
        "tests/test_w2_tasks_security_20261227.py",
        "tests/test_reg_backup.py",
    ),
    "siwx/restore/*": (
        "tests/test_fix_backup_kill_flow.py",
        "tests/test_fix_backup_restore_20261227.py",
        "tests/test_reg_restore.py",
    ),
    "siwx/pack.py": (
        "tests/test_fix_backup_restore_20261227.py",
        "tests/test_reg_backup.py",
    ),
    "siwx/api_backup.py": (
        "tests/test_fix_backup_kill_flow.py",
        "tests/test_fix_backup_restore_20261227.py",
        "tests/test_fix_p28_job_logs.py",
        "tests/test_w2_tasks_security_20261227.py",
        "tests/test_backend_audit_20261206.py",
        "tests/test_reg_backup.py",
    ),
    # 提取 / 密钥 / 数据库 / 平台策略
    "siwx/discover.py": (
        "tests/test_fix_b2_paths.py",
        "tests/test_fix_extract_keystore_20261227.py",
        "tests/test_fix_backup_restore_20261227.py",
        "tests/test_w2_plugins_infra_qa_20261227.py",
        "tests/test_reg_keys_crypto.py",
    ),
    "siwx/extract.py": (
        "tests/test_fix_extract_keystore_20261227.py",
        "tests/test_fix_b1_pipeline.py",
        "tests/test_fix_b5_pipeline.py",
        "tests/test_reg_keys_crypto.py",
    ),
    "siwx/keystore.py": (
        "tests/test_keystore_macos_m1.py",
        "tests/test_fix_extract_keystore_20261227.py",
        "tests/test_fix_b4_core.py",
        "tests/test_fix_b5_media_keys.py",
        "tests/test_reg_keys_crypto.py",
    ),
    "siwx/keystore_macos.py": (
        "tests/test_keystore_macos_m1.py",
        "tests/test_fix_extract_keystore_20261227.py",
    ),
    "siwx/sqlcipher.py": (
        "tests/test_fix_b1_pipeline.py",
        "tests/test_fix_b4_core.py",
        "tests/test_fix_b5_pipeline.py",
        "tests/test_fix_backup_restore_20261227.py",
        "tests/test_fix_extract_keystore_20261227.py",
        "tests/test_linux_hook.py",
        "tests/test_reg_keys_crypto.py",
    ),
    "siwx/pool.py": (
        "tests/test_fix_b4_core.py",
        "tests/test_fix_b5_pipeline.py",
        "tests/test_fix_extract_keystore_20261227.py",
        "tests/test_reg_keys_crypto.py",
    ),
    "siwx/db_utils.py": (
        "tests/test_backend_audit_20261206.py",
    ),
    "siwx/winproc.py": (
        "tests/test_fix_b4_core.py",
        "tests/test_fix_extract_keystore_20261227.py",
    ),
    "siwx/linux_hook/*": (
        "tests/test_linux_hook.py",
    ),
    "siwx/strategies/linux_hook.py": (
        "tests/test_linux_hook.py",
    ),
    "siwx/strategies/macos_lldb.py": (
        "tests/test_macos_lldb.py",
    ),
    "siwx/strategies/*": (
        "tests/test_fix_b4_core.py",
        "tests/test_fix_b5_media_keys.py",
        "tests/test_fix_extract_keystore_20261227.py",
    ),
    # 聊天 / 朋友圈 / 服务 / API
    "siwx/session_classify.py": (
        "tests/test_session_classify.py",
        "tests/test_reg_chat_api.py",
        "tests/test_fix_b1_apichat.py",
        "tests/test_w2_cache_export_media_20261227.py",
    ),
    "siwx/chat_store.py": (
        "tests/test_fix_p18_decoded_cache.py",
        "tests/test_fix_b5_pipeline.py",
        "tests/test_w2_cache_export_media_20261227.py",
        "tests/test_backend_audit_20261206.py",
    ),
    "siwx/api_chat.py": (
        "tests/test_fix_b1_apichat.py",
        "tests/test_fix_b5_pipeline.py",
        "tests/test_backend_audit_20261206.py",
        "tests/test_reg_chat_api.py",
        "tests/test_reg_chat_parse.py",
    ),
    "siwx/api_export.py": (
        "tests/test_fix_b5_pipeline.py",
        "tests/test_plugins.py",
    ),
    "siwx/api_legal.py": (
        "tests/test_w2_tasks_security_20261227.py",
    ),
    "siwx/api_mcp.py": (
        "tests/test_fix_media_log_mcp_20261227.py",
    ),
    "siwx/api_media_backup.py": (
        "tests/test_backend_audit_20261206.py",
        "tests/test_w2_tasks_security_20261227.py",
    ),
    "siwx/api_plugins.py": (
        "tests/test_audit_a1_a4.py",
        "tests/test_w2_plugins_infra_qa_20261227.py",
    ),
    "siwx/api_settings.py": (
        "tests/test_backend_audit_20261206.py",
        "tests/test_reg_server_ops.py",
    ),
    "siwx/api_sns.py": (
        "tests/test_backend_audit_20261206.py",
        "tests/test_sns.py",
    ),
    "siwx/api_update.py": (
        "tests/test_fix_b2_security.py",
        "tests/test_w2_tasks_security_20261227.py",
        "tests/test_reg_server_ops.py",
    ),
    "siwx/app_factory.py": (
        "tests/test_backend_audit_20261206.py",
        "tests/test_w2_tasks_security_20261227.py",
    ),
    "siwx/server.py": (
        "tests/test_fix_b1_apichat.py",
        "tests/test_fix_b2_security.py",
        "tests/test_fix_p2_smoke_endpoints.py",
        "tests/test_fix_p18_decoded_cache.py",
        "tests/test_fix_p28_job_logs.py",
        "tests/test_backend_audit_20261206.py",
        "tests/test_w2_tasks_security_20261227.py",
    ),
    "siwx/sns.py": (
        "tests/test_sns.py",
        "tests/test_w2_cache_export_media_20261227.py",
    ),
    "siwx/sns_cdn.py": (
        "tests/test_sns.py",
        "tests/test_frontend_audit_20261206.py",
        "tests/test_w2_cache_export_media_20261227.py",
    ),
    "siwx/sns_export.py": (
        "tests/test_sns.py",
        "tests/test_fix_p2_sns_card_url.py",
        "tests/test_reg_export.py",
    ),
    "siwx/sns_isaac64.py": (
        "tests/test_sns.py",
    ),
    # 插件 / MCP / 日志 / 通用基础设施
    "siwx/plugins/*": (
        "tests/test_plugins.py",
        "tests/test_audit_a1_a4.py",
        "tests/test_fix_p2_smoke_endpoints.py",
        "tests/test_w2_plugins_infra_qa_20261227.py",
    ),
    "siwx/mcp_server.py": (
        "tests/test_fix_b4_mcp.py",
        "tests/test_fix_media_log_mcp_20261227.py",
        "tests/test_plugins.py",
        "tests/test_audit_a1_a4.py",
    ),
    "siwx/logger.py": (
        "tests/test_audit_a1_a4.py",
        "tests/test_fix_b3_logs.py",
        "tests/test_fix_media_log_mcp_20261227.py",
        "tests/test_console_glyphs.py",
        "tests/test_w2_cache_export_media_20261227.py",
    ),
    "siwx/logging_setup.py": (
        "tests/test_fix_media_log_mcp_20261227.py",
    ),
    "siwx/loglevel.py": (
        "tests/test_fix_media_log_mcp_20261227.py",
    ),
    "siwx/log_view.py": (
        "tests/test_backend_audit_20261206.py",
    ),
    "siwx/redaction.py": (
        "tests/test_audit_a1_a4.py",
        "tests/test_w2_plugins_infra_qa_20261227.py",
    ),
    "siwx/auto_update.py": (
        "tests/test_fix_b2_security.py",
        "tests/test_fix_update_legal_20261227.py",
        "tests/test_reg_server_ops.py",
    ),
    "siwx/legal.py": (
        "tests/test_legal_check.py",
        "tests/test_fix_update_legal_20261227.py",
        "tests/test_w2_tasks_security_20261227.py",
    ),
    "siwx/cli.py": (
        "tests/test_w2_plugins_infra_qa_20261227.py",
        "tests/test_reg_server_ops.py",
    ),
    "siwx/console_glyphs.py": (
        "tests/test_console_glyphs.py",
    ),
    "siwx/tui.py": (
        "tests/test_console_glyphs.py",
        "tests/test_w2_plugins_infra_qa_20261227.py",
    ),
    "siwx/env_info.py": (
        "tests/test_w2_plugins_infra_qa_20261227.py",
        "tests/test_reg_server_ops.py",
    ),
    "siwx/jobs.py": (
        "tests/test_backend_audit_20261206.py",
        "tests/test_w2_tasks_security_20261227.py",
    ),
    "siwx/task_slot.py": (
        "tests/test_backend_audit_20261206.py",
        "tests/test_w2_tasks_security_20261227.py",
    ),
    "siwx/paths.py": (
        "tests/test_fix_b2_paths.py",
        "tests/test_fix_extract_keystore_20261227.py",
        "tests/test_fix_update_legal_20261227.py",
        "tests/test_w2_plugins_infra_qa_20261227.py",
        "tests/test_w2_tasks_security_20261227.py",
    ),
    "siwx/validate.py": (
        "tests/test_fix_b5_pipeline.py",
        "tests/test_reg_security_audit.py",
    ),
    # 前端 UI
    "siwx/ui/pages/chat/*": (
        "tests/test_frontend_audit_20261206.py",
        "tests/test_backend_audit_20261206.py",
        "tests/test_fix_p2_sns_card_url.py",
    ),
    "siwx/ui/pages/chat.*": (
        "tests/test_frontend_audit_20261206.py",
        "tests/test_backend_audit_20261206.py",
        "tests/test_fix_p2_sns_card_url.py",
    ),
    "siwx/ui/pages/backup.*": (
        "tests/test_fix_backup_kill_flow.py",
        "tests/test_frontend_audit_20261206.py",
    ),
    "siwx/ui/pages/export/*": (
        "tests/test_fix_backup_kill_flow.py",
        "tests/test_frontend_audit_20261206.py",
        "tests/test_w2_tasks_security_20261227.py",
    ),
    "siwx/ui/pages/export.*": (
        "tests/test_fix_backup_kill_flow.py",
        "tests/test_frontend_audit_20261206.py",
        "tests/test_w2_tasks_security_20261227.py",
    ),
    "siwx/ui/pages/sns/*": (
        "tests/test_frontend_audit_20261206.py",
        "tests/test_fix_p2_sns_card_url.py",
    ),
    "siwx/ui/pages/sns.*": (
        "tests/test_frontend_audit_20261206.py",
        "tests/test_fix_p2_sns_card_url.py",
    ),
    "siwx/ui/pages/disclaimer.html": (
        "tests/test_legal_check.py",
        "tests/test_fix_update_legal_20261227.py",
        "tests/test_fix_fe_shell_20261227.py",
    ),
    "siwx/ui/pages/logs.*": (
        "tests/test_fix_fe_shell_20261227.py",
        "tests/test_frontend_audit_20261206.py",
    ),
    "siwx/ui/pages/mcp.*": (
        "tests/test_fix_fe_shell_20261227.py",
    ),
    "siwx/ui/pages/stats.*": (
        "tests/test_fix_fe_shell_20261227.py",
    ),
    "siwx/ui/pages/settings/*": (
        "tests/test_fix_fe_shell_20261227.py",
        "tests/test_w2_fe_ux_shell_20261227.py",
    ),
    "siwx/ui/pages/settings.*": (
        "tests/test_fix_fe_shell_20261227.py",
        "tests/test_w2_fe_ux_shell_20261227.py",
    ),
    "siwx/ui/pages/shared.css": (
        "tests/test_fix_fe_shell_20261227.py",
    ),
    "siwx/ui/index.html": (
        "tests/test_fix_fe_shell_20261227.py",
        "tests/test_w2_fe_ux_shell_20261227.py",
        "tests/test_frontend_audit_20261206.py",
        "tests/test_plugins.py",
    ),
    "siwx/ui/common.js": (
        "tests/test_fix_fe_shell_20261227.py",
        "tests/test_w2_fe_ux_shell_20261227.py",
        "tests/test_fix_p2_sns_card_url.py",
        "tests/test_plugins.py",
    ),
    "siwx/ui/app.js": (
        "tests/test_fix_fe_shell_20261227.py",
        "tests/test_w2_fe_ux_shell_20261227.py",
        "tests/test_legal_check.py",
        "tests/test_w2_plugins_infra_qa_20261227.py",
    ),
    "siwx/ui/app.css": (
        "tests/test_fix_fe_shell_20261227.py",
        "tests/test_w2_fe_ux_shell_20261227.py",
        "tests/test_frontend_audit_20261206.py",
    ),
    "siwx/ui/commands.js": (
        "tests/test_w2_fe_ux_shell_20261227.py",
    ),
    "siwx/ui/widgets.js": (
        "tests/test_w2_fe_ux_shell_20261227.py",
    ),
    "siwx/ui/onboarding.js": (
        "tests/test_fix_fe_shell_20261227.py",
    ),
    # 仓库元信息 / 脚本
    "README.md": (
        "tests/test_w2_plugins_infra_qa_20261227.py",
    ),
    "version.json": (
        "tests/test_w2_plugins_infra_qa_20261227.py",
    ),
    "scripts/verify_changed.py": (
        "tests/test_verify_changed.py",
    ),
    "tests/_reg_helpers.py": (
        "tests/test_reg_backup.py",
        "tests/test_reg_chat_api.py",
        "tests/test_reg_chat_parse.py",
        "tests/test_reg_export.py",
        "tests/test_reg_export_media.py",
        "tests/test_reg_keys_crypto.py",
        "tests/test_reg_media.py",
        "tests/test_reg_restore.py",
        "tests/test_reg_security_audit.py",
        "tests/test_reg_server_ops.py",
        "tests/test_reg_ui_html.py",
    ),
    "docs/*": (),
}

VERSION_TRIGGER_PATTERNS = (
    "siwx/__init__.py",
    "README.md",
    "docs/README.md",
    "version.json",
    "siwx/app_factory.py",
    "siwx/ui/*",
)

CONTRIB_TRIGGER_PATTERNS = (
    ".github/*",
    "CONTRIBUTING.md",
)


@dataclass
class VerificationPlan:
    changed_files: list[str]
    pytest_files: list[str] = field(default_factory=list)
    run_all_pytest: bool = False
    checks: list[tuple[str, list[str]]] = field(default_factory=list)
    missing_tests: list[str] = field(default_factory=list)
    unmapped_files: list[str] = field(default_factory=list)


def normalize_path(raw: str, repo_root: Path = REPO_ROOT) -> str:
    """将输入路径规整为仓库相对 POSIX 路径。"""
    cleaned = raw.strip().replace("\\", "/")
    if not cleaned:
        return ""
    candidate = Path(cleaned)
    if candidate.is_absolute():
        try:
            cleaned = candidate.resolve().relative_to(repo_root.resolve()).as_posix()
        except ValueError:
            cleaned = candidate.as_posix()
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned


def parse_porcelain_z(output: str) -> list[str]:
    """解析 `git status --porcelain -z` 输出，保留去重后的有序路径列表。"""
    files: list[str] = []
    seen: set[str] = set()
    entries = output.split("\0")
    idx = 0
    while idx < len(entries):
        entry = entries[idx]
        idx += 1
        if len(entry) < 4:
            continue
        status = entry[:2]
        path = normalize_path(entry[3:])
        if "R" in status or "C" in status:
            # porcelain -z 对重命名/复制额外附带一个旧路径字段，跳过它。
            idx += 1
        if path and path not in seen:
            seen.add(path)
            files.append(path)
    return files


def parse_name_only_z(output: str) -> list[str]:
    """解析 `git diff --name-only -z` 输出。"""
    files: list[str] = []
    seen: set[str] = set()
    for raw in output.split("\0"):
        path = normalize_path(raw)
        if path and path not in seen:
            seen.add(path)
            files.append(path)
    return files


def _git_output(*args: str, repo_root: Path = REPO_ROOT) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo_root),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )
    return proc.stdout


def detect_changed_files(*, staged: bool, repo_root: Path = REPO_ROOT) -> list[str]:
    if staged:
        return parse_name_only_z(
            _git_output("diff", "--cached", "--name-only", "--diff-filter=ACMR", "-z", repo_root=repo_root)
        )
    return parse_porcelain_z(
        _git_output("status", "--porcelain", "-z", "--untracked-files=all", repo_root=repo_root)
    )


def _matches_any(path: str, patterns: tuple[str, ...]) -> bool:
    return any(fnmatch.fnmatchcase(path, pat) for pat in patterns)


def build_plan(
    changed_files: list[str],
    *,
    staged: bool = False,
    run_all: bool = False,
    repo_root: Path = REPO_ROOT,
) -> VerificationPlan:
    normalized: list[str] = []
    seen_changed: set[str] = set()
    for raw in changed_files:
        p = normalize_path(raw, repo_root=repo_root)
        if p and p not in seen_changed:
            seen_changed.add(p)
            normalized.append(p)

    plan = VerificationPlan(changed_files=normalized)
    if run_all:
        plan.run_all_pytest = True
        plan.checks = [
            ("check_silent_excepts", [sys.executable, "scripts/check_silent_excepts.py"]),
            ("check_version_consistency", [sys.executable, "scripts/check_version_consistency.py"]),
            ("check_contribution_templates", [sys.executable, "scripts/check_contribution_templates.py"]),
        ]
        if staged:
            plan.checks.append(("privacy_scan", [sys.executable, "scripts/privacy_scan.py", "--staged"]))
        return plan

    selected_tests: set[str] = set()
    missing_tests: set[str] = set()

    for path in normalized:
        if path in FULL_PYTEST_FILES:
            plan.run_all_pytest = True
            continue

        matched = False
        if path.startswith("tests/test_") and path.endswith(".py"):
            matched = True
            if (repo_root / path).is_file():
                selected_tests.add(path)
            else:
                missing_tests.add(path)

        for pattern, tests in PATH_TO_TESTS.items():
            has_glob = any(ch in pattern for ch in "*?[")
            hit = fnmatch.fnmatchcase(path, pattern) if has_glob else (path == pattern)
            if not hit:
                continue
            matched = True
            for test_path in tests:
                if (repo_root / test_path).is_file():
                    selected_tests.add(test_path)
                else:
                    missing_tests.add(test_path)

        if not matched:
            plan.unmapped_files.append(path)

    if not plan.run_all_pytest:
        plan.pytest_files = sorted(selected_tests)
    plan.missing_tests = sorted(missing_tests)

    if any(p.startswith("siwx/") and p.endswith(".py") for p in normalized):
        plan.checks.append(("check_silent_excepts", [sys.executable, "scripts/check_silent_excepts.py"]))
    if any(_matches_any(p, VERSION_TRIGGER_PATTERNS) for p in normalized):
        plan.checks.append(("check_version_consistency", [sys.executable, "scripts/check_version_consistency.py"]))
    if any(_matches_any(p, CONTRIB_TRIGGER_PATTERNS) for p in normalized):
        plan.checks.append(("check_contribution_templates", [sys.executable, "scripts/check_contribution_templates.py"]))
    if staged:
        plan.checks.append(("privacy_scan", [sys.executable, "scripts/privacy_scan.py", "--staged"]))

    return plan


def _format_cmd(cmd: list[str]) -> str:
    shown = list(cmd)
    if shown and shown[0] == sys.executable:
        shown[0] = "python"
    return " ".join(shown)


def _run_step(name: str, cmd: list[str], repo_root: Path) -> bool:
    print(f"\n==> [{name}] {_format_cmd(cmd)}")
    proc = subprocess.run(
        cmd,
        cwd=str(repo_root),
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    return proc.returncode == 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="按变更文件运行定向验证门禁")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--staged", action="store_true", help="仅检查暂存区文件，并额外运行 privacy_scan.py --staged")
    mode.add_argument("--all", action="store_true", help="运行全量 pytest 与全部静态检查脚本")
    ap.add_argument("--dry-run", action="store_true", help="仅打印计划执行的检查，不实际运行")
    ap.add_argument("paths", nargs="*", help="显式指定要验证的文件路径（默认读取 git status --porcelain）")
    return ap


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")

    args = build_parser().parse_args(argv)
    if args.paths and (args.staged or args.all):
        print("✗ 显式文件路径不能与 --staged 或 --all 同时使用", file=sys.stderr)
        return 2

    if args.all:
        changed = []
    elif args.paths:
        changed = list(args.paths)
    else:
        try:
            changed = detect_changed_files(staged=args.staged, repo_root=REPO_ROOT)
        except (OSError, subprocess.CalledProcessError) as exc:
            print(f"✗ 无法读取 git 变更列表：{exc}", file=sys.stderr)
            return 2

    plan = build_plan(changed, staged=args.staged, run_all=args.all, repo_root=REPO_ROOT)

    print("变更文件：")
    if args.all:
        print("  (全量模式 --all)")
    elif plan.changed_files:
        for p in plan.changed_files:
            print(f"  - {p}")
    else:
        print("  (无变更文件)")

    steps: list[tuple[str, list[str]]] = []
    if plan.run_all_pytest:
        steps.append(("pytest", [sys.executable, "-m", "pytest", "-q"]))
    elif plan.pytest_files:
        steps.append(("pytest", [sys.executable, "-m", "pytest", "-q", *plan.pytest_files]))
    steps.extend(plan.checks)

    if plan.missing_tests:
        print("⚠ 映射表中以下测试文件不存在（已跳过）：")
        for p in plan.missing_tests:
            print(f"  - {p}")

    if plan.unmapped_files:
        print("ℹ 以下文件未命中定向 pytest 映射：")
        for p in plan.unmapped_files:
            print(f"  - {p}")

    if not steps:
        print("✓ 无需运行任何检查")
        return 0

    if args.dry_run:
        print("\n计划执行（--dry-run）：")
        for name, cmd in steps:
            print(f"  [{name}] {_format_cmd(cmd)}")
        return 0

    results: list[tuple[str, bool]] = []
    for name, cmd in steps:
        ok = _run_step(name, cmd, REPO_ROOT)
        results.append((name, ok))

    print("\n── 验证汇总 ──")
    failed = 0
    for name, ok in results:
        mark = "✓ PASS" if ok else "✗ FAIL"
        if not ok:
            failed += 1
        print(f"  {mark}  {name}")

    if failed:
        print(f"\n✗ 共 {failed}/{len(results)} 项失败")
        return 1
    print(f"\n✓ 全部 {len(results)} 项通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
