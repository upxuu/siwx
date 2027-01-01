"""回归测试（加密备份）：SIWXPAK1 容器、选择性载荷构建与 /api/backup/* 接口。"""
import json
import sqlite3
import tempfile
import time
import unittest
from unittest import mock
from pathlib import Path

from tests._reg_helpers import MSG_DDL


class TestSiwxPack(unittest.TestCase):
    """SIWXPAK1 加密备份容器：往返/错密码/截断/篡改/路径白名单。"""

    PW = "correct horse battery staple"

    @staticmethod
    def _mkfile(p: Path, size: int, seed=b"x") -> Path:
        import hashlib as _h
        buf = bytearray()
        while len(buf) < size:
            buf += _h.sha256(seed + bytes([len(buf) % 251])).digest()
        p.write_bytes(bytes(buf[:size]))
        return p

    def test_round_trip_multi_frame(self):
        from siwx.pack import read_pack, write_pack
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            f1 = self._mkfile(td / "a.db", 5 * 1024 * 1024 + 7)   # 跨多帧+尾帧
            f2 = self._mkfile(td / "b.json", 300, seed=b"y")
            rep = write_pack(td / "p.siwxpack", self.PW,
                             [("message/a.db", f1), ("meta/b.json", f2)],
                             {"mode": "test", "account": "wxid_test_pack"})
            self.assertEqual(rep["files"], 2)
            self.assertEqual(rep["payload_len"], f1.stat().st_size + f2.stat().st_size)
            out = td / "out"
            manifest = read_pack(td / "p.siwxpack", self.PW, out)
            self.assertEqual(manifest["account"], "wxid_test_pack")
            self.assertEqual((out / "message" / "a.db").read_bytes(), f1.read_bytes())
            self.assertEqual((out / "meta" / "b.json").read_bytes(), f2.read_bytes())

    def test_wrong_password_rejected_cleanly(self):
        from siwx.pack import PackPasswordError, read_pack, write_pack
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            f = self._mkfile(td / "a.db", 100)
            write_pack(td / "p.siwxpack", self.PW, [("a.db", f)], {})
            with self.assertRaises(PackPasswordError):
                read_pack(td / "p.siwxpack", "wrong password!", td / "out")

    def test_short_password_rejected(self):
        from siwx.pack import PackError, write_pack
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            f = self._mkfile(td / "a.db", 10)
            with self.assertRaises(PackError):
                write_pack(td / "p.siwxpack", "short", [("a.db", f)], {})

    def test_truncated_pack_fails(self):
        from siwx.pack import PackError, read_pack, write_pack
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            f = self._mkfile(td / "a.db", 10 * 1024 * 1024)
            pack = td / "p.siwxpack"
            write_pack(pack, self.PW, [("a.db", f)], {})
            raw = pack.read_bytes()
            pack.write_bytes(raw[:-20])       # 尾部截断
            with self.assertRaises(PackError):
                read_pack(pack, self.PW, td / "out")

    def test_tampered_frame_fails(self):
        from siwx.pack import PackError, read_pack, write_pack
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            f = self._mkfile(td / "a.db", 4096)
            pack = td / "p.siwxpack"
            write_pack(pack, self.PW, [("a.db", f)], {})
            raw = bytearray(pack.read_bytes())
            # 定位第一帧：magic(8) + ver/hlen(6) + header + iv(12) + mlen(4) + manifest
            import struct as _st
            hlen = _st.unpack("<I", bytes(raw[10:14]))[0]
            off = 8 + 6 + hlen
            (mlen,) = _st.unpack("<I", bytes(raw[off + 12:off + 16]))
            frame_start = off + 12 + 4 + mlen
            self.assertLess(frame_start + 30, len(raw))
            raw[frame_start + 30] ^= 0xFF       # 篡改第一帧密文
            pack.write_bytes(bytes(raw))
            with self.assertRaises(PackError):
                read_pack(pack, self.PW, td / "out")

    def test_traversal_rel_rejected(self):
        from siwx.pack import PackError, write_pack
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            f = self._mkfile(td / "a.db", 10)
            with self.assertRaises(PackError):
                write_pack(td / "p.siwxpack", self.PW,
                           [("../evil", f)], {})

    def test_peek_pack_needs_no_password(self):
        from siwx.pack import peek_pack, write_pack
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            f = self._mkfile(td / "a.db", 10)
            write_pack(td / "p.siwxpack", self.PW, [("a.db", f)], {})
            info = peek_pack(td / "p.siwxpack")
            self.assertEqual(info["format"], 1)
            self.assertEqual(info["kdf"]["alg"], "scrypt")


class TestBackupSelective(unittest.TestCase):
    """选择性载荷构建：过滤 + Name2Id 重映射 + session/contact 合成。"""

    CHAT_A = "wxid_test_aaa111"
    CHAT_B = "wxid_test_bbb222"

    def _fixture(self, td: Path):
        import hashlib as _h
        shard = td / "message_0.db"
        c = sqlite3.connect(str(shard))
        c.execute("CREATE TABLE Name2Id(user_name TEXT, is_session INTEGER)")
        c.execute("INSERT INTO Name2Id VALUES(?, 1)", (self.CHAT_A,))
        c.execute("INSERT INTO Name2Id VALUES(?, 1)", (self.CHAT_B,))
        c.execute("INSERT INTO Name2Id VALUES(?, 0)", ("wxid_test_sender",))
        ta = "Msg_" + _h.md5(self.CHAT_A.encode()).hexdigest()
        tb = "Msg_" + _h.md5(self.CHAT_B.encode()).hexdigest()
        c.execute(MSG_DDL.format(tag=_h.md5(self.CHAT_A.encode()).hexdigest()))
        c.execute(MSG_DDL.format(tag=_h.md5(self.CHAT_B.encode()).hexdigest()))
        base = 1900000000
        rows = [
            # (tbl, local_id, server_id, type, sender_rowid, ctime, 内容)
            (ta, 1, 101, 1, 3, base, "in-text"),        # 保留：文本+窗内
            (ta, 2, 102, 1, 1, base + 10, "out-text"),  # 保留
            (ta, 3, 103, 3, 1, base + 20, "<img>"),     # 过滤：类别 3
            (ta, 4, 104, 1, 1, base - 999999, "old"),   # 过滤：窗外
            (tb, 1, 201, 1, 1, base + 5, "b-text"),     # 过滤：未勾选 B
        ]
        for tbl, lid, sid, t, sender, ctime, content in rows:
            c.execute(
                f"INSERT INTO [{tbl}] (local_id, server_id, local_type, sort_seq, "
                "real_sender_id, create_time, status, upload_status, "
                "download_status, server_seq, origin_source, source, "
                "message_content, compress_content, packed_info_data) "
                "VALUES(?,?,?,?,?,?,3,0,0,?,2,'src',?, '', NULL)",
                (lid, sid, t, ctime * 1000, sender, ctime, sid * 10, content))
        c.commit()
        c.close()

        sess = td / "session.db"
        c = sqlite3.connect(str(sess))
        c.execute("CREATE TABLE SessionTable(username TEXT, summary TEXT, "
                  "last_timestamp INTEGER)")
        c.execute("CREATE TABLE Name2Id(user_name TEXT)")
        c.execute("INSERT INTO SessionTable VALUES(?,?,?)",
                  (self.CHAT_A, "sa", base + 10))
        c.execute("INSERT INTO SessionTable VALUES(?,?,?)",
                  (self.CHAT_B, "sb", base + 5))
        c.execute("INSERT INTO Name2Id VALUES(?)", (self.CHAT_A,))
        c.commit()
        c.close()

        contact = td / "contact.db"
        c = sqlite3.connect(str(contact))
        c.execute("CREATE TABLE contact(id INTEGER PRIMARY KEY, username TEXT, "
                  "nick_name TEXT)")
        c.execute("CREATE TABLE name2id(username TEXT)")
        c.execute("INSERT INTO contact VALUES(1, ?, 'A')", (self.CHAT_A,))
        c.execute("INSERT INTO contact VALUES(2, ?, 'B')", (self.CHAT_B,))
        c.execute("INSERT INTO name2id VALUES(?)", (self.CHAT_A,))
        c.commit()
        c.close()
        return shard, sess, contact

    def test_selective_filters_and_remaps(self):
        from siwx.backup import build_selective_plain, msg_table_of
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            shard, sess, contact = self._fixture(td)
            built = build_selective_plain(
                [shard], sess, contact,
                chats=[self.CHAT_A], types=[1],
                start=1900000000 - 100, end=1900000000 + 100,
                payload_dir=td / "payload", log=lambda *_a: None)
            st = built["stats"]
            self.assertEqual(st["chats_count"], 1)
            self.assertEqual(st["chats"][self.CHAT_A], 2)
            self.assertEqual(st["messages"], 2)

            om = sqlite3.connect(str(td / "payload" / "message" / "message_0.db"))
            try:
                ta = msg_table_of(self.CHAT_A)
                tb = msg_table_of(self.CHAT_B)
                have = {r[0] for r in om.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'")}
                self.assertIn(ta, have)
                self.assertNotIn(tb, have)
                rows = om.execute(
                    f"SELECT local_id, server_id, real_sender_id, message_content "
                    f"FROM [{ta}] ORDER BY local_id").fetchall()
                self.assertEqual([r[3] for r in rows], ["in-text", "out-text"])
                self.assertEqual([r[0] for r in rows], [1, 2])
                # sender 重映射：新 rowid → username 必须对得上原发送者
                n2i = {rid: u for rid, u in om.execute(
                    "SELECT rowid, user_name FROM Name2Id")}
                src_sender = {1: self.CHAT_A, 3: "wxid_test_sender"}
                for row in om.execute(f"SELECT real_sender_id FROM [{ta}]"):
                    pass
                senders = {r[0] for r in om.execute(
                    f"SELECT real_sender_id FROM [{ta}]")}
                mapped = {n2i.get(s) for s in senders}
                self.assertEqual(mapped, {self.CHAT_A, "wxid_test_sender"})
                seq = om.execute("SELECT seq FROM sqlite_sequence WHERE name=?",
                                 (ta,)).fetchone()
                self.assertEqual(seq[0], 2)
            finally:
                om.close()

            oss = sqlite3.connect(str(td / "payload" / "session" / "session.db"))
            try:
                users = {r[0] for r in oss.execute(
                    "SELECT username FROM SessionTable")}
                self.assertEqual(users, {self.CHAT_A})
            finally:
                oss.close()

            oc = sqlite3.connect(str(td / "payload" / "contact" / "contact.db"))
            try:
                nicks = {r[0] for r in oc.execute(
                    "SELECT nick_name FROM contact")}
                self.assertEqual(nicks, {"A"})
            finally:
                oc.close()

    def test_selective_all_chats(self):
        from siwx.backup import build_selective_plain
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            shard, sess, contact = self._fixture(td)
            built = build_selective_plain(
                [shard], sess, contact, chats=None,
                payload_dir=td / "payload", log=lambda *_a: None)
            self.assertEqual(built["stats"]["chats_count"], 2)
            self.assertEqual(built["stats"]["messages"], 5)

    def _fixture_zero_sid(self, td: Path):
        """同会话多条 server_id=0/NULL + 若干 >0 的源分片（全部合成占位）。"""
        import hashlib as _h
        shard = td / "message_0.db"
        c = sqlite3.connect(str(shard))
        c.execute("CREATE TABLE Name2Id(user_name TEXT, is_session INTEGER)")
        c.execute("INSERT INTO Name2Id VALUES(?, 1)", (self.CHAT_A,))
        ta = "Msg_" + _h.md5(self.CHAT_A.encode()).hexdigest()
        c.execute(MSG_DDL.format(tag=_h.md5(self.CHAT_A.encode()).hexdigest()))
        base = 1900000000
        # (server_id, ctime, 内容)——0 值行 ctime/sort_seq 各不相同
        rows = [
            (0, base, "sys-zero-1"),
            (0, base + 1, "sys-zero-2"),
            (0, base + 2, "sys-zero-3"),
            (None, base + 3, "sys-null"),
            (101, base + 4, "synced-a"),
            (102, base + 5, "synced-b"),
        ]
        for i, (sid, ctime, content) in enumerate(rows, start=1):
            c.execute(
                f"INSERT INTO [{ta}] (local_id, server_id, local_type, "
                "sort_seq, real_sender_id, create_time, status, "
                "upload_status, download_status, server_seq, origin_source, "
                "source, message_content, compress_content, packed_info_data) "
                "VALUES(?,?,1,?,1,?,3,0,0,?,2,'s',?,'',NULL)",
                (i, sid, ctime * 1000, ctime, sid * 10 if sid else 0, content))
        c.commit()
        c.close()

        sess = td / "session.db"
        c = sqlite3.connect(str(sess))
        c.execute("CREATE TABLE SessionTable(username TEXT, summary TEXT, "
                  "last_timestamp INTEGER)")
        c.execute("CREATE TABLE Name2Id(user_name TEXT)")
        c.execute("INSERT INTO SessionTable VALUES(?,?,?)",
                  (self.CHAT_A, "sa", base + 5))
        c.execute("INSERT INTO Name2Id VALUES(?)", (self.CHAT_A,))
        c.commit()
        c.close()

        contact = td / "contact.db"
        c = sqlite3.connect(str(contact))
        c.execute("CREATE TABLE contact(id INTEGER PRIMARY KEY, username TEXT, "
                  "nick_name TEXT)")
        c.execute("CREATE TABLE name2id(username TEXT)")
        c.execute("INSERT INTO contact VALUES(1, ?, 'A')", (self.CHAT_A,))
        c.execute("INSERT INTO name2id VALUES(?)", (self.CHAT_A,))
        c.commit()
        c.close()
        return shard, sess, contact, ta

    def test_selective_keeps_server_id_zero_rows(self):
        """[P1-2 回归] server_id=0/NULL 的消息在选择性备份中不得按裸
        server_id 去重塌缩：同会话 3 条 0 值 + 1 条 NULL + 2 条 >0 全保留。"""
        from siwx.backup import build_selective_plain, msg_table_of
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            shard, sess, contact, _ta = self._fixture_zero_sid(td)
            built = build_selective_plain(
                [shard], sess, contact, chats=[self.CHAT_A],
                payload_dir=td / "payload", log=lambda *_a: None)
            st = built["stats"]
            self.assertEqual(st["messages"], 6)
            self.assertEqual(st["chats"][self.CHAT_A], 6)
            self.assertNotIn("dup_skipped", st)

            om = sqlite3.connect(str(td / "payload" / "message" /
                                     "message_0.db"))
            try:
                ta = msg_table_of(self.CHAT_A)
                rows = om.execute(
                    f"SELECT server_id, message_content FROM [{ta}] "
                    f"ORDER BY sort_seq").fetchall()
                self.assertEqual([r[1] for r in rows],
                                 ["sys-zero-1", "sys-zero-2", "sys-zero-3",
                                  "sys-null", "synced-a", "synced-b"])
                zero = sum(1 for r in rows if r[0] == 0)
                null = sum(1 for r in rows if r[0] is None)
                self.assertEqual((zero, null), (3, 1))
            finally:
                om.close()


class TestBackupApi(unittest.TestCase):
    """/api/backup/*：两段式杀进程确认 + 参数校验 + 任务槽。"""

    @staticmethod
    def _client():
        from siwx import server
        return server.app.test_client()

    def _wait_done(self, client, timeout=60):
        for _ in range(int(timeout / 0.05)):
            st = client.get("/api/backup/status").get_json()
            if st["done"]:
                return st
            time.sleep(0.05)
        return client.get("/api/backup/status").get_json()

    def test_wechat_state_shape(self):
        r = self._client().get("/api/backup/wechat")
        self.assertEqual(r.status_code, 200)
        j = r.get_json()
        self.assertIn("running", j)
        self.assertIsInstance(j["pids"], list)

    def test_start_validates_password_types_time(self):
        c = self._client()
        ok = {"mode": "full", "password": "long-enough-pw"}
        r = c.post("/api/backup/start", json={**ok, "password": "short"})
        self.assertEqual(r.status_code, 400)
        r = c.post("/api/backup/start", json={**ok, "types": ["a"]})
        self.assertEqual(r.status_code, 400)
        r = c.post("/api/backup/start", json={**ok, "start": "not-a-date"})
        self.assertEqual(r.status_code, 400)
        r = c.post("/api/backup/start", json={**ok, "chats": [123]})
        self.assertEqual(r.status_code, 400)

    def test_need_kill_two_phase_then_run(self):
        """微信在跑：不带 allowKill 只报状态不启动；带 allowKill 才真正跑。"""
        c = self._client()
        fake = {"path": "x.siwxpack", "size": 123, "files": 2,
                "mode": "full", "stats": {}, "wal": []}
        with mock.patch("siwx.discover.find_wechat_pids", return_value=[4321]), \
                mock.patch("siwx.backup.run_backup", return_value=fake) as rb:
            r = c.post("/api/backup/start",
                       json={"mode": "full", "password": "long-enough-pw"})
            j = r.get_json()
            self.assertTrue(j.get("needKill"))
            self.assertEqual(j["pids"], [4321])
            # 未获允许：任务不应启动
            st = c.get("/api/backup/status").get_json()
            self.assertFalse(st["running"])

            r2 = c.post("/api/backup/start",
                        json={"mode": "full", "password": "long-enough-pw",
                              "allowKill": True})
            self.assertTrue(r2.get_json().get("started"))
            st = self._wait_done(c)
            self.assertTrue(st["ok"], st.get("error"))
            self.assertEqual(st["result"]["files"], 2)
            rb.assert_called_once()
            # 密码绝不能进任务状态/日志
            self.assertNotIn("long-enough-pw", json.dumps(st))
        # 复位任务槽，避免影响后续测试
        from siwx.api_backup import _job
        _job.update({"running": False, "done": False, "ok": False,
                     "progress": 0, "msg": "", "logs": [], "result": None,
                     "error": None})

    def test_peek_rejects_outside_exports(self):
        c = self._client()
        r = c.post("/api/backup/peek", json={"path": "../../etc/passwd"})
        self.assertEqual(r.status_code, 404)


if __name__ == "__main__":
    unittest.main(verbosity=2)
