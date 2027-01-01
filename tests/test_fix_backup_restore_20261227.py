"""备份/恢复与数据完整性回归（Wave 1-3 修复）。

覆盖：
  - apply_wechat 跨分片 Name2Id 行级绑定（同 rowid 不串）与未映射显式落 0；
  - 真库重写对残留 -wal/-shm 边车的冷备、移走与结果记录；
  - 目标分片缺 Msg_* 表时的 DDL 重建（表 + 索引 + created_tables）；
  - server_id=0/NULL 稳定指纹幂等（微信源库与缓存库重跑均不重复插入）；
  - pack.check_rel/read_pack 拦 `a/C:/evil.db` 等 Zip Slip 路径；
  - checkpoint busy 时 _finish 返回 False 且不清理 -wal/-shm；
  - chats=[] 返回 400；
  - 杀微信 PID 快照变化时拒绝强杀并重新返回 needKill；allowKill 严格 bool。

全部使用合成占位符（wxid_example_01 等）与临时目录，不依赖本机微信。
"""
import hashlib
import json
import shutil
import sqlite3
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from unittest import mock

from tests._base import IsolatedRootCase

PW = "restore-test-pass"
ACC = "wxid_example_backup_acc"
CHAT = "wxid_example_chat_a"
SENDER_A = "wxid_example_sender_a"
SENDER_B = "wxid_example_sender_b"
BASE = 1900000000


def _md5(s: str) -> str:
    return hashlib.md5(s.encode()).hexdigest()


TABLE = "Msg_" + _md5(CHAT)


def _msg_ddl(tbl: str) -> str:
    return (
        f"CREATE TABLE [{tbl}](local_id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "server_id INTEGER, local_type INTEGER, sort_seq INTEGER, "
        "real_sender_id INTEGER, create_time INTEGER, status INTEGER, "
        "upload_status INTEGER, download_status INTEGER, server_seq INTEGER, "
        "origin_source INTEGER, source TEXT, message_content TEXT, "
        "compress_content TEXT, packed_info_data BLOB, "
        "WCDB_CT_message_content INTEGER DEFAULT NULL, "
        "WCDB_CT_source INTEGER DEFAULT NULL)")


def _reserved80_empty(dest: Path) -> None:
    """构造 reserved=80 的合法空 SQLite 库（SQLCipher 解密产物形态）。"""
    b = bytearray(4096)
    b[0:16] = b"SQLite format 3\x00"
    b[16:18] = (4096).to_bytes(2, "big")
    b[18] = 1
    b[19] = 1
    b[20] = 80
    b[21] = 64
    b[22] = 32
    b[23] = 32
    b[24:28] = (1).to_bytes(4, "big")
    b[28:32] = (1).to_bytes(4, "big")
    b[40:44] = (1).to_bytes(4, "big")
    b[44:48] = (4).to_bytes(4, "big")
    b[56:60] = (1).to_bytes(4, "big")
    b[92:96] = (3045001).to_bytes(4, "big")
    b[100] = 0x0D
    b[103:105] = (0).to_bytes(2, "big")
    b[105:107] = (4016).to_bytes(2, "big")
    dest.write_bytes(bytes(b))


def _insert_msg(conn, tbl: str, server_id, sender_rid: int,
                ctime: int, content: str) -> None:
    conn.execute(
        f"INSERT INTO [{tbl}] (server_id, local_type, sort_seq, "
        "real_sender_id, create_time, status, upload_status, "
        "download_status, server_seq, origin_source, source, "
        "message_content, compress_content, packed_info_data) "
        "VALUES(?,1,?,?,?,3,0,0,?,2,'s',?,'',NULL)",
        (server_id, ctime * 1000, sender_rid, ctime,
         server_id if server_id else 0, content))


def _make_name2id(conn, pairs) -> None:
    conn.execute("CREATE TABLE IF NOT EXISTS Name2Id("
                 "user_name TEXT, is_session INTEGER)")
    for rowid, user, is_session in pairs:
        conn.execute("INSERT INTO Name2Id(rowid, user_name, is_session) "
                     "VALUES(?,?,?)", (rowid, user, is_session))


class _Base(IsolatedRootCase):
    def _seed_wechat(self, db_dir: Path, key: bytes, setup) -> None:
        (db_dir / "message").mkdir(parents=True, exist_ok=True)
        plain = db_dir / f"_plain_{uuid.uuid4().hex[:6]}.db"
        _reserved80_empty(plain)
        conn = sqlite3.connect(str(plain))
        try:
            setup(conn)
            conn.commit()
        finally:
            conn.close()
        from siwx.sqlcipher import encrypt_database
        encrypt_database(plain, db_dir / "message" / "message_0.db", key)
        plain.unlink()

    def _store_for(self, db_dir: Path, key: bytes) -> dict:
        from siwx.sqlcipher import collect_db_files
        return {e.salt_hex: {"key": key.hex(), "strategy": "test",
                             "updated": 0}
                for e in collect_db_files(db_dir)}

    def _write_pack(self, td: Path, setups) -> Path:
        from siwx.pack import write_pack
        src = td / f"pack_src_{uuid.uuid4().hex[:6]}"
        files = []
        for i, setup in enumerate(setups):
            d = src / f"shard_{i}"
            d.mkdir(parents=True, exist_ok=True)
            p = d / f"message_{i}.db"
            conn = sqlite3.connect(str(p))
            try:
                setup(conn)
                conn.commit()
            finally:
                conn.close()
            files.append((f"message/message_{i}.db", p))
        pack = td / f"p_{uuid.uuid4().hex[:6]}.siwxpack"
        write_pack(pack, PW, files, {
            "mode": "selective", "account": ACC,
            "created_at": "2026-12-27T00:00:00", "selection": {}})
        return pack

    def _stage(self, pack: Path) -> dict:
        from siwx import restore
        return restore.stage_pack(pack, PW, stage_root=self.tmp / "stages")

    def _apply_env(self, db_dir: Path, store: dict):
        return (
            mock.patch("siwx.discover.find_wechat_data_dirs",
                       return_value=[(ACC, db_dir)]),
            mock.patch("siwx.discover.find_wechat_pids", return_value=[]),
            mock.patch("siwx.keystore.load", return_value=store),
        )

    def _decrypt_fake(self, db_dir: Path, key: bytes) -> Path:
        from siwx.sqlcipher import decrypt_database
        out = self.tmp / f"dec_{uuid.uuid4().hex[:6]}.db"
        decrypt_database(db_dir / "message" / "message_0.db", out, key)
        return out


class TestApplyWechatCrossShard(_Base):
    KEY = bytes(range(32))

    def test_cross_shard_same_rowid_maps_per_shard_and_unmapped_zero(self):
        """两个包分片 Name2Id rowid 2 分别是不同 sender：必须按源分片映射；
        shard 内查不到的 rowid 不得沿用源 rowid，显式落 0 并记入统计。"""
        from siwx import restore
        db_dir = self.tmp / "wechat" / ACC / "db_storage"

        def live_setup(c):
            _make_name2id(c, [(1, CHAT, 1), (2, SENDER_B, 0)])
            c.execute(_msg_ddl(TABLE))

        self._seed_wechat(db_dir, self.KEY, live_setup)

        def shard_a(c):
            _make_name2id(c, [(1, CHAT, 1), (2, SENDER_A, 0)])
            c.execute(_msg_ddl(TABLE))
            _insert_msg(c, TABLE, 501, 2, BASE + 1, "from-a")

        def shard_b(c):
            _make_name2id(c, [(1, CHAT, 1), (2, SENDER_B, 0)])
            c.execute(_msg_ddl(TABLE))
            _insert_msg(c, TABLE, 502, 2, BASE + 2, "from-b")
            _insert_msg(c, TABLE, 503, 99, BASE + 3, "from-unknown")

        pack = self._write_pack(self.tmp, [shard_a, shard_b])
        stage = self._stage(pack)
        store = self._store_for(db_dir, self.KEY)
        p1, p2, p3 = self._apply_env(db_dir, store)
        with p1, p2, p3:
            res = restore.apply_wechat(stage, log=lambda *_a: None)

        self.assertEqual(res["inserted"], 3)
        self.assertEqual(res["sender_unmapped"], 1)
        self.assertTrue(any("real_sender_id" in w for w in res["warnings"]))

        back = self._decrypt_fake(db_dir, self.KEY)
        c = sqlite3.connect(str(back))
        try:
            rows = c.execute(
                f"SELECT m.message_content, m.real_sender_id, n.user_name "
                f"FROM [{TABLE}] m LEFT JOIN Name2Id n "
                f"ON m.real_sender_id = n.rowid ORDER BY m.server_id").fetchall()
        finally:
            c.close()
        mapped = {content: user for content, _rid, user in rows}
        self.assertEqual(mapped, {
            "from-a": SENDER_A,
            "from-b": SENDER_B,
            "from-unknown": None,
        })
        unknown = [r for r in rows if r[0] == "from-unknown"][0]
        self.assertEqual(unknown[1], 0)

    def test_sidecars_backed_up_moved_and_recorded(self):
        """目标库同目录残留 -wal/-shm：替换前冷备并移走，结果可追溯。"""
        from siwx import restore
        db_dir = self.tmp / "wechat" / ACC / "db_storage"

        def live_setup(c):
            _make_name2id(c, [(1, CHAT, 1)])
            c.execute(_msg_ddl(TABLE))

        self._seed_wechat(db_dir, self.KEY, live_setup)
        main_db = db_dir / "message" / "message_0.db"
        wal = Path(str(main_db) + "-wal")
        shm = Path(str(main_db) + "-shm")
        wal.write_bytes(b"stale-wal-payload")
        shm.write_bytes(b"stale-shm")

        def shard(c):
            _make_name2id(c, [(1, CHAT, 1)])
            c.execute(_msg_ddl(TABLE))
            _insert_msg(c, TABLE, 601, 1, BASE + 1, "sidecar-row")

        stage = self._stage(self._write_pack(self.tmp, [shard]))
        store = self._store_for(db_dir, self.KEY)
        p1, p2, p3 = self._apply_env(db_dir, store)
        with p1, p2, p3:
            res = restore.apply_wechat(stage, log=lambda *_a: None)

        self.assertFalse(wal.exists())
        self.assertFalse(shm.exists())
        side = res["sidecars"][0]
        self.assertIn("message_0.db-wal", side["backed_up"])
        self.assertIn("message_0.db-wal", side["removed"])
        self.assertIn("message_0.db-shm", side["backed_up"])
        self.assertEqual(side["residual"], [])
        self.assertTrue(any("message_0.db-wal" in x
                            for x in res["sidecars_backed_up"]))
        bdir = Path(side["backup_dir"])
        self.assertTrue((bdir / "message_0.db-wal").is_file())
        self.assertEqual((bdir / "message_0.db-wal").read_bytes(),
                         b"stale-wal-payload")
        manifest = json.loads((bdir / "manifest.json").read_text("utf-8"))
        self.assertIn("message_0.db-wal", manifest["sidecars"])
        # 新库可正常解密且合并成功
        back = self._decrypt_fake(db_dir, self.KEY)
        c = sqlite3.connect(str(back))
        try:
            n = c.execute(f"SELECT COUNT(*) FROM [{TABLE}]").fetchone()[0]
        finally:
            c.close()
        self.assertEqual(n, 1)

    def test_missing_table_rebuilt_from_pack_ddl(self):
        """目标分片缺 Msg_* 表：按包内 DDL 建表+索引并更新 created_tables。"""
        from siwx import restore
        db_dir = self.tmp / "wechat" / ACC / "db_storage"

        def live_setup(c):
            # 只有 Name2Id，没有 Msg_* 表
            _make_name2id(c, [(1, CHAT, 1)])

        self._seed_wechat(db_dir, self.KEY, live_setup)

        def shard(c):
            _make_name2id(c, [(1, CHAT, 1)])
            c.execute(_msg_ddl(TABLE))
            c.execute(f"CREATE INDEX idx_{TABLE}_time ON [{TABLE}]"
                      "(create_time)")
            _insert_msg(c, TABLE, 701, 1, BASE + 1, "rebuilt")

        stage = self._stage(self._write_pack(self.tmp, [shard]))
        store = self._store_for(db_dir, self.KEY)
        p1, p2, p3 = self._apply_env(db_dir, store)
        with p1, p2, p3:
            res = restore.apply_wechat(stage, log=lambda *_a: None)

        self.assertIn(TABLE, res["created_tables"])
        self.assertEqual(res["inserted"], 1)
        back = self._decrypt_fake(db_dir, self.KEY)
        c = sqlite3.connect(str(back))
        try:
            n = c.execute(f"SELECT COUNT(*) FROM [{TABLE}]").fetchone()[0]
            idx = c.execute(
                "SELECT 1 FROM sqlite_master WHERE type='index' AND name=?",
                (f"idx_{TABLE}_time",)).fetchone()
        finally:
            c.close()
        self.assertEqual(n, 1)
        self.assertIsNotNone(idx)

    def test_zero_null_server_id_idempotent_rerun(self):
        """server_id=0/NULL 行按稳定指纹去重：重跑/重分析均不再重复插入。"""
        from siwx import restore
        db_dir = self.tmp / "wechat" / ACC / "db_storage"

        def live_setup(c):
            _make_name2id(c, [(1, CHAT, 1)])
            c.execute(_msg_ddl(TABLE))
            _insert_msg(c, TABLE, 700, 1, BASE, "existing")

        self._seed_wechat(db_dir, self.KEY, live_setup)

        def shard(c):
            _make_name2id(c, [(1, CHAT, 1), (2, SENDER_A, 0)])
            c.execute(_msg_ddl(TABLE))
            _insert_msg(c, TABLE, 0, 2, BASE + 1, "zero-1")
            _insert_msg(c, TABLE, 0, 2, BASE + 2, "zero-2")
            _insert_msg(c, TABLE, None, 2, BASE + 3, "null-1")
            _insert_msg(c, TABLE, 702, 2, BASE + 4, "normal")

        pack = self._write_pack(self.tmp, [shard])
        stage = self._stage(pack)
        store = self._store_for(db_dir, self.KEY)
        p1, p2, p3 = self._apply_env(db_dir, store)
        with p1, p2, p3:
            res1 = restore.apply_wechat(stage, log=lambda *_a: None)
        self.assertEqual(res1["inserted"], 4)
        self.assertEqual(res1["dup"], 0)

        # 重跑同一包：0 条新插入，不产生重复
        p1, p2, p3 = self._apply_env(db_dir, store)
        with p1, p2, p3:
            res2 = restore.apply_wechat(stage, log=lambda *_a: None)
        self.assertEqual(res2["inserted"], 0)
        self.assertEqual(res2["dup"], 4)

        # 重分析：全部判为重复
        stage2 = self._stage(pack)
        p1, p2, p3 = self._apply_env(db_dir, store)
        with p1, p2, p3:
            rep = restore.analyze_wechat(stage2)
        self.assertEqual(rep["total_insert"], 0)
        self.assertEqual(rep["total_dup"], 4)

        back = self._decrypt_fake(db_dir, self.KEY)
        c = sqlite3.connect(str(back))
        try:
            rows = c.execute(
                f"SELECT server_id, message_content FROM [{TABLE}] "
                "ORDER BY create_time").fetchall()
        finally:
            c.close()
        self.assertEqual([r[1] for r in rows],
                         ["existing", "zero-1", "zero-2", "null-1", "normal"])
        self.assertEqual(sum(1 for r in rows if r[0] == 0), 2)
        self.assertEqual(sum(1 for r in rows if r[0] is None), 1)

    def test_cache_merge_zero_rows_idempotent_rerun(self):
        """缓存合并路径（_MergeState）0/NULL 指纹去重：二次 apply 不重复。"""
        from siwx import restore

        def shard(c):
            _make_name2id(c, [(1, CHAT, 1), (2, SENDER_A, 0)])
            c.execute(_msg_ddl(TABLE))
            _insert_msg(c, TABLE, 0, 2, BASE + 1, "zero-1")
            _insert_msg(c, TABLE, None, 2, BASE + 2, "null-1")
            _insert_msg(c, TABLE, 801, 2, BASE + 3, "normal")

        stage = self._stage(self._write_pack(self.tmp, [shard]))
        out_root = self.tmp / "out"
        (out_root / ACC).mkdir(parents=True)     # 已存在 → 走合并分支
        res1 = restore.apply(stage, out_root=out_root, log=lambda *_a: None)
        self.assertEqual(res1["inserted"], 3)
        res2 = restore.apply(stage, out_root=out_root, log=lambda *_a: None)
        self.assertEqual(res2["inserted"], 0)
        self.assertEqual(res2["dup"], 3)
        rep = restore.analyze(self._stage(self._write_pack(self.tmp, [shard])),
                              out_root=out_root)
        self.assertEqual(rep["total_insert"], 0)


class TestPackSecurity(unittest.TestCase):
    def test_check_rel_rejects_windows_and_traversal_paths(self):
        from siwx.pack import PackError, check_rel
        bad = [
            "a/C:/evil.db", "C:/evil.db", "a//b", "a/./b", "a/../b",
            "../evil.db", "a/b.", "a/b ", "CON", "a/nul.txt",
            "a/COM1", "a/LPT9.db", "/etc/passwd", "", "a\x00b",
        ]
        for rel in bad:
            with self.subTest(rel=rel):
                with self.assertRaises(PackError):
                    check_rel(rel)
        self.assertEqual(check_rel("message/message_0.db"),
                         "message/message_0.db")
        self.assertEqual(check_rel("a\\b.json"), "a/b.json")

    def test_read_pack_rejects_zip_slip_even_if_manifest_tampered(self):
        from siwx import pack as pack_mod
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            f = td / "x.db"
            f.write_bytes(b"hello")
            p = td / "evil.siwxpack"
            with mock.patch.object(pack_mod, "check_rel",
                                   side_effect=lambda r: r):
                pack_mod.write_pack(p, "long-enough-pw",
                                    [("a/C:/evil.db", f)], {"mode": "t"})
            with self.assertRaises(pack_mod.PackError):
                pack_mod.read_pack(p, "long-enough-pw", td / "out")
            self.assertFalse((td / "out").exists()
                             and any((td / "out").rglob("*")))

    def test_read_pack_rejects_bad_frame_size_in_header(self):
        from siwx import pack as pack_mod
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            f = td / "x.bin"
            f.write_bytes(b"payload")
            p = td / "p.siwxpack"
            pack_mod.write_pack(p, "long-enough-pw", [("a.bin", f)], {})
            raw = bytearray(p.read_bytes())
            hlen = int.from_bytes(raw[10:14], "little")
            header = json.loads(bytes(raw[14:14 + hlen]).decode("utf-8"))
            header["cipher"]["frame_size"] = 0
            hb = json.dumps(header, ensure_ascii=False).encode("utf-8")
            hb = hb + b" " * (hlen - len(hb))
            self.assertEqual(len(hb), hlen)
            raw[14:14 + hlen] = hb
            p.write_bytes(bytes(raw))
            with self.assertRaises(pack_mod.PackError):
                pack_mod.read_pack(p, "long-enough-pw", td / "out")


class _FakeCursor:
    def __init__(self, row):
        self._row = row

    def fetchone(self):
        return self._row


class _FakeConn:
    def __init__(self, row=None, raise_err=False):
        self._row = row
        self._raise = raise_err
        self.closed = False

    def execute(self, sql):
        if self._raise:
            raise sqlite3.OperationalError("busy")
        return _FakeCursor(self._row)

    def close(self):
        self.closed = True


class TestCheckpointBusy(unittest.TestCase):
    def test_finish_checks_busy_tuple(self):
        from siwx import restore
        busy = _FakeConn((1, 10, 5))
        self.assertFalse(restore._finish(busy))
        self.assertTrue(busy.closed)
        ok = _FakeConn((0, 0, 0))
        self.assertTrue(restore._finish(ok))
        self.assertTrue(ok.closed)
        err = _FakeConn(raise_err=True)
        self.assertFalse(restore._finish(err))
        self.assertTrue(err.closed)
        self.assertFalse(restore._finish(_FakeConn(None)))

    def test_busy_checkpoint_keeps_sidecars(self):
        """checkpoint busy：调用方不得调用 cleanup_sidecars（-wal 保留）。"""
        from siwx import restore
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            plain = td / "plain.db"
            conn = sqlite3.connect(str(plain))
            conn.execute("CREATE TABLE Name2Id(user_name TEXT, "
                         "is_session INTEGER)")
            conn.execute("INSERT INTO Name2Id VALUES(?, 1)", (CHAT,))
            conn.execute(_msg_ddl(TABLE))
            conn.execute("INSERT INTO Name2Id VALUES(?, 0)", (SENDER_A,))
            conn.commit()
            conn.close()

            row = (None, 1, 0, 0, 2, BASE, 3, 0, 0, 0, 2, "s",
                   "m", "", None, None, None)
            sender = {2: SENDER_A}

            cleaned = []

            def fake_finish_busy(c):
                c.close()
                return False

            with mock.patch.object(restore, "_finish",
                                   side_effect=fake_finish_busy), \
                    mock.patch.object(restore, "cleanup_sidecars",
                                      side_effect=lambda p: cleaned.append(p)):
                restore._merge_rows_into_plain(
                    plain, TABLE, [row], sender, CHAT, {"inserted": 0})

            with mock.patch.object(restore, "_finish",
                                   side_effect=lambda c: (c.close(), True)[1]), \
                    mock.patch.object(restore, "cleanup_sidecars",
                                      side_effect=lambda p: cleaned.append(p)):
                restore._merge_rows_into_plain(
                    plain, TABLE, [row], sender, CHAT, {"inserted": 0})

            # busy 那轮未清理；成功那轮才清理
            self.assertEqual(len(cleaned), 1)


class TestApiBackupBoundaries(IsolatedRootCase):
    def setUp(self):
        super().setUp()
        from siwx import api_backup
        api_backup._snapshot_clear("backup")
        api_backup._snapshot_clear("restore")
        self._reset_slots()

    def tearDown(self):
        from siwx import api_backup
        api_backup._snapshot_clear("backup")
        api_backup._snapshot_clear("restore")
        self._reset_slots()
        super().tearDown()

    @staticmethod
    def _reset_slots():
        from siwx import api_backup
        reset = {"running": False, "done": False, "ok": False, "progress": 0,
                 "msg": "", "logs": [], "result": None, "error": None}
        api_backup._job.update(reset)
        api_backup._restore_job.update(reset)

    def _client(self):
        from siwx import server
        return server.app.test_client()

    def _wait_done(self, client, path="/api/backup/status"):
        for _ in range(200):
            st = client.get(path).get_json()
            if st["done"]:
                return st
            time.sleep(0.02)
        return client.get(path).get_json()

    def test_empty_chats_returns_400(self):
        c = self._client()
        r = c.post("/api/backup/start", json={
            "mode": "full", "password": "long-enough-pw", "chats": []})
        self.assertEqual(r.status_code, 400)
        r2 = c.post("/api/backup/restore/apply", json={
            "stage_id": "0123456789ab", "target": "cache", "chats": []})
        self.assertEqual(r2.status_code, 400)

    def test_pid_snapshot_change_rejects_force_kill_backup(self):
        c = self._client()
        fake = {"path": "x.siwxpack", "size": 1, "files": 1,
                "mode": "full", "stats": {}, "wal": []}
        seq = iter([[1111], [2222], [2222], [2222]])
        with mock.patch("siwx.discover.find_wechat_pids",
                        side_effect=lambda: next(seq)), \
                mock.patch("siwx.backup.run_backup",
                           return_value=fake) as rb:
            r1 = c.post("/api/backup/start", json={
                "mode": "full", "password": "long-enough-pw"})
            j1 = r1.get_json()
            self.assertTrue(j1.get("needKill"), j1)
            self.assertEqual(j1["pids"], [1111])
            # 微信用 PID 变化（重启）：带 allowKill 重发必须重新 needKill
            r2 = c.post("/api/backup/start", json={
                "mode": "full", "password": "long-enough-pw",
                "allowKill": True})
            j2 = r2.get_json()
            self.assertTrue(j2.get("needKill"), j2)
            self.assertEqual(j2["pids"], [2222])
            st = c.get("/api/backup/status").get_json()
            self.assertFalse(st["running"])
            rb.assert_not_called()
            # 字符串 "false" 不是 bool True → 依然拒绝
            r3 = c.post("/api/backup/start", json={
                "mode": "full", "password": "long-enough-pw",
                "allowKill": "false"})
            self.assertTrue(r3.get_json().get("needKill"))
            self.assertFalse(c.get("/api/backup/status").get_json()["running"])
            # 快照已更新为 [2222]：用户确认后允许启动
            r4 = c.post("/api/backup/start", json={
                "mode": "full", "password": "long-enough-pw",
                "allowKill": True})
            self.assertTrue(r4.get_json().get("started"), r4.get_json())
            st = self._wait_done(c)
            self.assertTrue(st["ok"], st.get("error"))
            rb.assert_called_once()

    def test_pid_snapshot_change_rejects_force_kill_restore(self):
        c = self._client()
        stage_dir = tempfile.mkdtemp(prefix="siwx_stage_")
        self.addCleanup(shutil.rmtree, stage_dir, True)
        fake_stage = {"dir": stage_dir}
        fake_result = {"mode": "merge", "inserted": 1, "dup": 0,
                       "rewrote": [], "session_fixed": 0}
        seq = iter([[3333], [4444], [4444], []])
        with mock.patch("siwx.discover.find_wechat_pids",
                        side_effect=lambda: next(seq)), \
                mock.patch("siwx.restore.load_stage",
                           return_value=fake_stage), \
                mock.patch("siwx.restore.apply_wechat",
                           return_value=fake_result) as aw:
            body = {"stage_id": "stage_example", "target": "wechat",
                    "chats": None}
            r1 = c.post("/api/backup/restore/apply", json=body)
            j1 = r1.get_json()
            self.assertTrue(j1.get("needKill"), j1)
            self.assertEqual(j1["pids"], [3333])
            r2 = c.post("/api/backup/restore/apply",
                        json={**body, "allowKill": True})
            j2 = r2.get_json()
            self.assertTrue(j2.get("needKill"), j2)
            self.assertEqual(j2["pids"], [4444])
            st = c.get("/api/backup/restore/status").get_json()
            self.assertFalse(st["running"])
            aw.assert_not_called()
            # 快照刷新为 [4444] 后才允许启动
            r3 = c.post("/api/backup/restore/apply",
                        json={**body, "allowKill": True})
            self.assertTrue(r3.get_json().get("started"), r3.get_json())
            st = self._wait_done(c, "/api/backup/restore/status")
            self.assertTrue(st["ok"], st.get("error"))
            aw.assert_called_once()

    def test_restore_non_windows_never_calls_taskkill(self):
        """非 Windows 强杀必须走 os.kill，绝不调用 taskkill。"""
        from siwx import backup
        killed = []
        seq = iter([[55555], []])
        with mock.patch("siwx.discover.find_wechat_pids",
                        side_effect=lambda: next(seq)), \
                mock.patch.object(backup.platform, "system",
                                  return_value="Linux"), \
                mock.patch.object(backup.subprocess, "run") as run, \
                mock.patch.object(backup.os, "kill",
                                  side_effect=lambda pid, sig:
                                  killed.append((pid, sig))):
            rep = backup.stop_wechat(lambda pids: True,
                                     log=lambda *_a: None, grace_timeout=1)
        self.assertTrue(rep["killed"])
        run.assert_not_called()
        self.assertTrue(killed and killed[0][0] == 55555)

    def test_thread_start_failure_releases_slot(self):
        c = self._client()
        with mock.patch("siwx.discover.find_wechat_pids", return_value=[]), \
                mock.patch("siwx.api_backup.threading.Thread.start",
                           side_effect=RuntimeError("can't start new thread")):
            r = c.post("/api/backup/start", json={
                "mode": "full", "password": "long-enough-pw"})
        self.assertEqual(r.status_code, 500)
        st = c.get("/api/backup/status").get_json()
        self.assertFalse(st["running"])
        self.assertTrue(st["done"])
        self.assertFalse(st["ok"])


if __name__ == "__main__":
    unittest.main()
