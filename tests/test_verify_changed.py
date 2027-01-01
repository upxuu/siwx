"""tests/test_verify_changed.py — scripts/verify_changed.py 单元测试。"""
from __future__ import annotations

import importlib.util
from pathlib import Path
import sys

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = REPO_ROOT / "scripts" / "verify_changed.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("verify_changed", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


vc = _load_module()


def test_normalize_path_windows_and_relative():
    assert vc.normalize_path(r".\siwx\chat_parse.py") == "siwx/chat_parse.py"
    assert vc.normalize_path("./siwx/ui/pages/chat.js") == "siwx/ui/pages/chat.js"
    abs_target = REPO_ROOT / "siwx" / "voice.py"
    assert vc.normalize_path(str(abs_target), repo_root=REPO_ROOT) == "siwx/voice.py"


def test_parse_porcelain_z_handles_untracked_modified_and_rename():
    raw = (
        " M siwx/chat_parse.py\0"
        "?? tests/test_new_case.py\0"
        "R  siwx/new_mod.py\0siwx/old_mod.py\0"
        " M siwx/chat_parse.py\0"
    )
    assert vc.parse_porcelain_z(raw) == [
        "siwx/chat_parse.py",
        "tests/test_new_case.py",
        "siwx/new_mod.py",
    ]


def test_parse_name_only_z():
    raw = "siwx/exporter.py\0\0siwx/ui/common.js\0siwx/exporter.py\0"
    assert vc.parse_name_only_z(raw) == ["siwx/exporter.py", "siwx/ui/common.js"]


def test_build_plan_targeted_module_avoids_full_suite():
    plan = vc.build_plan(["siwx/console_glyphs.py"], repo_root=REPO_ROOT)
    assert not plan.run_all_pytest
    assert plan.pytest_files == ["tests/test_console_glyphs.py"]
    assert [name for name, _ in plan.checks] == ["check_silent_excepts"]


def test_build_plan_ui_version_and_staged_privacy():
    plan = vc.build_plan(["siwx/ui/common.js"], staged=True, repo_root=REPO_ROOT)
    assert not plan.run_all_pytest
    assert "tests/test_fix_fe_shell_20261227.py" in plan.pytest_files
    check_names = [name for name, _ in plan.checks]
    assert "check_version_consistency" in check_names
    assert "privacy_scan" in check_names
    assert "check_silent_excepts" not in check_names


def test_build_plan_contrib_and_docs_readme():
    plan = vc.build_plan(
        [".github/ISSUE_TEMPLATE/bug_report.yml", "docs/README.md"],
        repo_root=REPO_ROOT,
    )
    assert not plan.run_all_pytest
    assert plan.pytest_files == []
    check_names = [name for name, _ in plan.checks]
    assert "check_version_consistency" in check_names
    assert "check_contribution_templates" in check_names


def test_build_plan_shared_test_helper_triggers_full_pytest():
    plan = vc.build_plan(["tests/fixtures.py"], repo_root=REPO_ROOT)
    assert plan.run_all_pytest
    assert plan.pytest_files == []


def test_build_plan_all_mode():
    plan = vc.build_plan([], run_all=True, staged=True, repo_root=REPO_ROOT)
    assert plan.run_all_pytest
    assert [name for name, _ in plan.checks] == [
        "check_silent_excepts",
        "check_version_consistency",
        "check_contribution_templates",
        "privacy_scan",
    ]


def test_build_plan_direct_test_file_and_missing_warning(tmp_path: Path):
    existing = tmp_path / "tests" / "test_alpha.py"
    existing.parent.mkdir(parents=True)
    existing.write_text("", encoding="utf-8")
    plan = vc.build_plan(
        ["tests/test_alpha.py", "tests/test_removed.py"],
        repo_root=tmp_path,
    )
    assert plan.pytest_files == ["tests/test_alpha.py"]
    assert plan.missing_tests == ["tests/test_removed.py"]


def test_main_dry_run_explicit_paths(capsys: pytest.CaptureFixture[str]):
    rc = vc.main(["--dry-run", "siwx/console_glyphs.py", "CONTRIBUTING.md"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "计划执行（--dry-run）" in out
    assert "tests/test_console_glyphs.py" in out
    assert "check_silent_excepts" in out
    assert "check_contribution_templates" in out


def test_main_rejects_paths_with_staged(capsys: pytest.CaptureFixture[str]):
    rc = vc.main(["--staged", "siwx/console_glyphs.py"])
    err = capsys.readouterr().err
    assert rc == 2
    assert "不能与" in err
