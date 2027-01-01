"""stories-in-wx 回归测试共享夹具与合成数据构造器。

从原 tests/test_regressions.py 拆分出来，供 tests/test_reg_*.py 及
test_audit_a1_a4 / test_fix_b4_mcp / test_fix_media_log_mcp_20261227 复用。
导入本模块时会自动把 SIWX_ROOT 所在仓库加入 sys.path 并设置零插件模式。
"""
import hashlib
import os
import sqlite3
import sys
from pathlib import Path

try:
    import tomllib            # Python 3.11+；3.10 无标准库 TOML 解析器
except ModuleNotFoundError:   # pragma: no cover
    tomllib = None

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# 宿主回归测试必须与"用户装了什么插件"解耦：插件可以（合法地）改写会话列表、
# 消息形状与导出产物，若参与本套件会让宿主行为断言变得不确定。
# 故在导入 siwx 之前强制零插件模式；插件自身的测试见 tests/test_plugins.py。
os.environ["SIWX_NO_PLUGINS"] = "1"

from tests._base import IsolatedRootCase
from tests import fixtures as fx


def _msg_table(chat):
    return "Msg_" + hashlib.md5(chat.encode()).hexdigest()


def make_shard(path: Path, chat, texts, start_ts=1_700_000_000,
               include_images=False, origin=0):
    """建一个含 Msg_ 表 + Name2Id 的分片库。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    t = _msg_table(chat)
    conn.execute(f"""CREATE TABLE [{t}] (
        local_id INTEGER PRIMARY KEY, server_id INTEGER, local_type INTEGER,
        create_time INTEGER, origin_source INTEGER, real_sender_id INTEGER,
        message_content BLOB, packed_info_data BLOB)""")
    conn.execute("CREATE TABLE Name2Id (user_name TEXT)")
    conn.execute("INSERT INTO Name2Id(rowid, user_name) VALUES (1, ?)", (chat,))
    for i, txt in enumerate(texts):
        ts = start_ts + i
        if include_images and i % 5 == 0:
            content = ('<msg><img aeskey="x" md5="'
                       + hashlib.md5(f"img{i}".encode()).hexdigest()
                       + '"/></msg>').encode("utf-8")
            ltype = 3
        else:
            content = txt.encode("utf-8")
            ltype = 1
        conn.execute(f"INSERT INTO [{t}] VALUES (?,?,?,?,?,?,?,?)",
                     (i + 1, 1000 + i, ltype, ts, origin, 1, content, None))
    conn.commit()
    conn.close()
    return path


def make_empty_shard(path: Path):
    """建一个不含 Msg_ 表的分片（模拟 media_*/fts/resource 等）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE unrelated (x INTEGER)")
    conn.commit()
    conn.close()
    return path


def make_account(root: Path, account=fx.DEMO_SELF, chat=fx.DEMO_IDS[0],
                 n_texts=12, include_images=False):
    """构造一个最小可用的解密产物目录。"""
    acc = root / "output" / account
    msg_dir = acc / "message"
    # 两个分片：一个含目标会话，一个不含（验证索引会跳过它）
    make_shard(msg_dir / "message_0.db", chat,
               [f"第 {i} 条消息" for i in range(n_texts)],
               include_images=include_images)
    make_empty_shard(msg_dir / "media_0.db")
    make_empty_shard(msg_dir / "message_fts.db")

    (acc / "contact").mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(acc / "contact" / "contact.db")
    c.execute("CREATE TABLE contact (username TEXT, remark TEXT, "
              "nick_name TEXT, alias TEXT)")
    c.execute("INSERT INTO contact VALUES (?,?,?,?)", (chat, "联系人B", "", ""))
    c.commit()
    c.close()

    (acc / "session").mkdir(parents=True, exist_ok=True)
    s = sqlite3.connect(acc / "session" / "session.db")
    s.execute("CREATE TABLE SessionTable (username TEXT, summary TEXT, "
              "sort_timestamp INTEGER)")
    s.execute("INSERT INTO SessionTable VALUES (?,?,?)", (chat, "预览", 1_700_000_010))
    s.commit()
    s.close()
    return acc, account, chat


class TempRootCase(IsolatedRootCase):
    """兼容别名：隔离实现统一到 tests/_base.IsolatedRootCase。

    SIWX_ROOT → 临时目录 + 清空 api_chat/paths 缓存 + 零插件。强制零插件的
    原因：本套件断言宿主默认行为，`unittest discover` 若先跑了
    tests/test_plugins.py，模块级 registry 单例会残留合成 hook
    （会话过滤器剔公众号、渲染器改写 kind），必须清空。
    """

    pass


class _TempAppDirsCase(TempRootCase):
    """P3-25：SIWX_ROOT 之外，把 siwx.log 的文件 handler 也临时指向 tmp/logs。

    logging_setup 在 server 首次导入时就把 app_root()/logs/siwx.log 固化进
    RotatingFileHandler（全量套件里早于本用例），只切 SIWX_ROOT 不够——日志
    仍会写进真实安装目录。这里就地改路径、用例结束还原，不重建 server 单例。
    """

    def setUp(self):
        super().setUp()
        from siwx import server
        self._log_handlers = []
        log_dir = self.tmp / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        for h in server._siwx_logger.handlers:
            base = getattr(h, "baseFilename", None)
            if not base:
                continue
            self._log_handlers.append((h, base))
            self._retarget(h, str(log_dir / Path(base).name))

    @staticmethod
    def _retarget(handler, path: str) -> None:
        """就地换文件：关旧流 → 改 baseFilename → 重开（handler 不摘除）。"""
        handler.acquire()
        try:
            if getattr(handler, "stream", None) is not None:
                handler.stream.close()
                handler.stream = None
            handler.baseFilename = path
            handler.stream = handler._open()
        finally:
            handler.release()

    def tearDown(self):
        for handler, original in getattr(self, "_log_handlers", []):
            try:
                self._retarget(handler, original)
            except OSError:
                pass
        super().tearDown()


MSG_DDL = (
    "CREATE TABLE Msg_{tag}(local_id INTEGER PRIMARY KEY AUTOINCREMENT, "
    "server_id INTEGER, local_type INTEGER, sort_seq INTEGER, "
    "real_sender_id INTEGER, create_time INTEGER, status INTEGER, "
    "upload_status INTEGER, download_status INTEGER, server_seq INTEGER, "
    "origin_source INTEGER, source TEXT, message_content TEXT, "
    "compress_content TEXT, packed_info_data BLOB, "
    "WCDB_CT_message_content INTEGER DEFAULT NULL, "
    "WCDB_CT_source INTEGER DEFAULT NULL)"
)
