"""恢复引擎公共常量、异常、路径校验与 SQLite 基础工具。"""
import hashlib
import re
import shutil
import sqlite3
import uuid
from pathlib import Path

from siwx import paths as _paths
from siwx import validate as _validate

MSG_COLUMNS = [
    "local_id", "server_id", "local_type", "sort_seq", "real_sender_id",
    "create_time", "status", "upload_status", "download_status", "server_seq",
    "origin_source", "source", "message_content", "compress_content",
    "packed_info_data", "WCDB_CT_message_content", "WCDB_CT_source",
]

RESTORE_SHARD = "message_restore_0.db"
STAGE_TTL = 24 * 3600          # 暂存目录保留时长（未 apply 的分析产物）
INSERT_COLS = [c for c in MSG_COLUMNS if c != "local_id"]

# stage_id 只能是 stage_pack 生成的形态（uuid4().hex[:12]）。请求体原样
# 透传到这里，白名单钉死，防止 `../..` 之类拼到暂存根之外（P1-5）；
# resolve/relative_to 兜底与 siwx/validate 同一风格。
STAGE_ID_RE = re.compile(r"^[0-9a-f]{12}$")


class RestoreError(Exception):
    pass


def _stage_root(root: Path = None) -> Path:
    return Path(root) if root else _paths.data_dir() / "restore_stage"


def _out_root(root: Path = None) -> Path:
    return Path(root) if root else _paths.out_root()


def _validated_account(account) -> str:
    """manifest 自带的 account 来自备份包，制包者完全可控——`../..` 这类值
    拼上 out_root 会把写入落点送出输出根（P1-6）。规则与 siwx/validate 的
    account_dir 同源：单段路径分量、显式拒绝 "."/".."；调用方拼完路径后
    还须做 resolve/relative_to 兜底。"""
    if not _validate.valid_account(account) or account in (".", ".."):
        raise RestoreError(
            f"包 manifest 的 account 非法: {str(account)[:3]}***"
            "（重新备份一次）")
    return account


def _conn(p: Path):
    c = sqlite3.connect(str(p))
    c.isolation_level = None
    c.execute("PRAGMA busy_timeout=5000")
    return c


def _finish(c) -> bool:
    """执行 TRUNCATE checkpoint 并关闭连接。

    返回 True 仅当 checkpoint 成功（PRAGMA wal_checkpoint(TRUNCATE) 返回
    的 (busy, log, checkpointed) 中 busy == 0）——调用方只有拿到 True 才
    允许 unlink -wal/-shm。busy 或失败时强删边车会丢掉尚未刷回主库的
    已提交事务（丢最新消息），必须保留边车让下次打开时自动恢复。"""
    ok = False
    try:
        row = c.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        ok = row is not None and len(row) >= 1 and int(row[0] or 0) == 0
    except sqlite3.Error:
        ok = False    # checkpoint 失败：保守视为未完成，禁止清理边车
    try:
        c.close()
    except sqlite3.Error:
        ok = False    # 关闭失败同样保守处理
    return ok


def cleanup_sidecars(p: Path):
    for suffix in ("-wal", "-shm", "-journal"):
        Path(str(p) + suffix).unlink(missing_ok=True)


def _unique_dir(parent: Path, stem: str) -> Path:
    """在 parent 下创建唯一子目录：stem 已被占用则追加 _2/_3… 避免同秒覆盖。"""
    parent.mkdir(parents=True, exist_ok=True)
    for i in range(1, 1000):
        cand = parent / (stem if i == 1 else f"{stem}_{i}")
        try:
            cand.mkdir(parents=False, exist_ok=False)
            return cand
        except FileExistsError:
            continue
    cand = parent / f"{stem}_{uuid.uuid4().hex[:8]}"
    cand.mkdir(parents=True, exist_ok=False)
    return cand


def _ensure_backup(backup_dir: Path, target: Path) -> Path:
    backup_dir.mkdir(parents=True, exist_ok=True)
    dest = backup_dir / target.name
    shutil.copy2(target, dest)
    return dest


def msg_table_of(chat: str) -> str:
    return "Msg_" + hashlib.md5(chat.encode()).hexdigest()


def sid_i():
    return MSG_COLUMNS.index("server_id")


def _table_rows(conn, table) -> int:
    try:
        return conn.execute(f"SELECT COUNT(*) FROM [{table}]").fetchone()[0]
    except sqlite3.Error:
        return 0


def _table_exists(conn, tbl: str) -> bool:
    try:
        return conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (tbl,)).fetchone() is not None
    except sqlite3.Error:
        return False


def _clone_ddl(src: sqlite3.Connection, table: str, dst: sqlite3.Connection):
    rows = src.execute(
        "SELECT sql FROM sqlite_master WHERE tbl_name=? AND sql IS NOT NULL "
        "AND type IN ('table','index') "
        "ORDER BY CASE type WHEN 'table' THEN 0 ELSE 1 END", (table,)).fetchall()
    if not rows:
        raise ValueError(f"源库没有表 {table}")
    for (sql,) in rows:
        dst.execute(sql)
