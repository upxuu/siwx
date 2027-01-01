#!/usr/bin/env python3
"""静默 except 检查 —— 找出「吞掉异常却一句话都没说」的 except handler。

判定标准（AST 扫 siwx/ 全部 .py）：handler 的 body 是且仅是 `pass` 或 `...`
（Ellipsis），且 except 行尾与 body 行尾都没有 `#` 原因注释。逐处补上准确的
原因注释即可通过；个别值得留痕的应改用 log.detailed(...) 等既有日志调用，
确需显式放行的在行尾写 `# noqa: silent-except`。语法错误文件视为门禁失败
（不允许用"解析失败跳过"掩盖坏文件）。

基线机制：BASELINE 按文件记录存量静默 except 数量，**基线只许下降**——
当前计数 > 基线即失败（不许新增），≤ 基线通过。清一处就同步把基线 -1。

用法：
    python scripts/check_silent_excepts.py

只依赖 stdlib（ast），放在 CI 装依赖之前，命中时尽快失败。
"""
from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCAN_DIR = REPO_ROOT / "siwx"

# ── 存量基线（文件名: 静默 except 数）。基线只许下降：清理一处就把它 -1，
#    清到 0 就把该条目删掉；不许调高基线给新增的静默吞噬开口子。 ──────
BASELINE = {
    "api_backup.py": 1,
    "api_settings.py": 1,
    "auto_update.py": 1,
    "console_glyphs.py": 1,
    "discover.py": 5,
    "extract.py": 1,
    "json_export_convert.py": 1,
    "keystore.py": 1,
    "logger.py": 3,
    "logging_setup.py": 1,
    "loglevel.py": 1,
    "mcp_server.py": 2,
    "media_backup.py": 5,
    "media_wxgf_macos.py": 3,
    "pack.py": 2,
    "paths.py": 2,
    "plugins/loader.py": 1,
    "plugins/registry.py": 1,
    "sns.py": 1,
    "sns_export.py": 1,
    "sqlcipher.py": 3,
    "stats.py": 4,
    "strategies/linux_hook.py": 4,
    "strategies/macos_lldb.py": 1,
    "tui.py": 1,
    "voice.py": 5,
    "wx_maps.py": 1,
}


#: 显式放行标记（除普通 `# 原因` 注释外，明确的自愿静默写法）
NOQA_RE = re.compile(r"#\s*noqa:\s*silent-except\b", re.IGNORECASE)
#: 行尾注释（`#` 后有非空文字才算原因；裸 `#` 不算）
COMMENT_RE = re.compile(r"#\s*\S")


def _is_ellipsis_node(node: ast.stmt) -> bool:
    return (isinstance(node, ast.Expr)
            and isinstance(node.value, ast.Constant)
            and node.value.value is Ellipsis)


def _is_silent(handler: ast.ExceptHandler, lines: list[str]) -> bool:
    """handler 是裸 pass / ... 且没有任何原因注释或显式 noqa 放行。"""
    body = handler.body
    if len(body) != 1:
        return False
    if not (isinstance(body[0], ast.Pass) or _is_ellipsis_node(body[0])):
        return False
    exc_line = lines[handler.lineno - 1]
    body_line = lines[body[0].lineno - 1]
    for line in (exc_line, body_line):
        if NOQA_RE.search(line) or COMMENT_RE.search(line):
            return False
    return True


def scan_file(path: Path, errors: list | None = None) -> list[int]:
    """返回该文件的静默 except 行号列表。

    语法错误文件不再静默跳过：传入 errors 列表时记录 (path, error) 并返回
    空列表；未传 errors 时直接抛出 SyntaxError，绝不掩盖坏文件。
    """
    try:
        source = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as e:
        print(f"⚠ 无法读取 {path}（{e}），跳过", file=sys.stderr)
        return []
    try:
        tree = ast.parse(source, filename=str(path))
    except SyntaxError as e:
        if errors is not None:
            errors.append((path, e))
            return []
        raise
    lines = source.splitlines()
    return [h.lineno for h in ast.walk(tree)
            if isinstance(h, ast.ExceptHandler) and _is_silent(h, lines)]


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")

    # 按相对路径统计（含子目录，如 linux_hook/hook_main.py）
    counts: dict[str, list[int]] = {}
    syntax_errors: list = []
    for path in sorted(SCAN_DIR.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        rel = path.relative_to(REPO_ROOT).as_posix()
        key = rel[len("siwx/"):] if rel.startswith("siwx/") else rel
        hits = scan_file(path, errors=syntax_errors)
        if hits:
            counts[key] = hits

    if syntax_errors:
        print(f"✗ 语法错误 {len(syntax_errors)} 个文件（不允许跳过）：\n")
        for path, err in syntax_errors:
            try:
                rel = Path(path).relative_to(REPO_ROOT).as_posix()
            except ValueError:
                rel = str(path)
            print(f"  {rel}:{getattr(err, 'lineno', '?')}: {err}")
        return 1

    failures = []
    for key, lines in sorted(counts.items()):
        # 无基线的新文件视作基线 0：出现任何静默 except 都算新增
        base = BASELINE.get(key, 0)
        if len(lines) > base:
            failures.append((key, base, lines))

    if failures:
        print(f"✗ 静默 except 超出基线 {len(failures)} 个文件（基线只许下降，不许新增）：\n")
        for key, base, lines in failures:
            print(f"  siwx/{key}: 基线 {base}，当前 {len(lines)}  →  行 {sorted(lines)}")
        print("\n处理：在 except 行尾或 pass/... 行尾补一句准确的原因注释；"
              "值得留痕的改用 log.detailed(...) 等既有日志调用；"
              "确需静默放行请显式写 `# noqa: silent-except`。")
        return 1

    total = sum(len(v) for v in counts.values())
    print(f"✓ 静默 except 检查通过：无新增（存量 {total} 处，基线只许下降）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
