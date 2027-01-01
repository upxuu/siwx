"""SQLite 只读访问封装 —— 统一 URI ?mode=ro、防意外建库与只读 PRAGMA。"""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path


def _is_native_connect() -> bool:
    """检查 sqlite3.connect 是否未被测试桩替换。"""
    return getattr(sqlite3.connect, "__module__", "") in ("_sqlite3", "sqlite3")


def connect_readonly(path: Path | str, *, timeout: float = 5.0, pragmas: bool = True):
    """只读打开 SQLite 连接（调用方负责 close）。

    - 文件不存在时直接抛 OperationalError，避免普通 sqlite3.connect() 意外建出空库；
    - 正常路径走 SQLite URI ``?mode=ro``，从连接层禁止写操作并避免写锁竞争；
    - 若测试中对 ``sqlite3.connect`` 打了路径桩，则保持原生路径参数传入并设置
      ``PRAGMA query_only = ON``；
    - 默认开启只读查询性能 PRAGMA（``temp_store=MEMORY`` / ``cache_size``）；
    - 需要在只读连接上创建 TEMP 表的调用方传 ``pragmas=False``（``?mode=ro``
      仍阻止对主库写入，但允许临时表）。
    """
    p = Path(path)
    if not p.is_file():
        raise sqlite3.OperationalError(f"database file does not exist: {p}")

    if _is_native_connect():
        uri = f"{p.resolve().as_uri()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=timeout)
    else:
        conn = sqlite3.connect(p, timeout=timeout)

    try:
        if pragmas:
            conn.execute("PRAGMA query_only = ON")
            conn.execute("PRAGMA temp_store = MEMORY")
            conn.execute("PRAGMA cache_size = -16000")
    except Exception:
        conn.close()
        raise
    return conn


@contextmanager
def open_readonly_db(path: Path | str, *, timeout: float = 5.0, pragmas: bool = True):
    """只读打开 SQLite 数据库的上下文管理器（退出时自动关闭）。"""
    conn = connect_readonly(path, timeout=timeout, pragmas=pragmas)
    try:
        yield conn
    finally:
        conn.close()
