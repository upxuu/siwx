"""回归测试（备份恢复）：恢复引擎（diff/apply/幂等/安全边界）与恢复到微信源库。"""
import hashlib
import json
import shutil
import sqlite3
import tempfile
from unittest import mock
from pathlib import Path
import unittest

from tests import test_reg_backup as _reg_backup
from tests._reg_helpers import MSG_DDL
from tests._base import IsolatedRootCase


class TestRestoreEngine(IsolatedRootCase):
    """恢复引擎：analyze 只读 diff / apply 合入专用恢复分片 / 幂等 / 全新安装。"""

    PW = "restore-test-pass"
    ACC = "wxid_test_acc"

    def _mk_target(self, out_root: Path):
        """目标缓存库：账号目录里已有 chat A 的 2 条消息（sid 101,102）。"""
        import hashlib as _h
        acc = out_root / self.ACC
        (acc / "message").mkdir(parents=True, exist_ok=True)
        (acc / "session").mkdir(parents=True, exist_ok=True)
        (acc / "contact").mkdir(parents=True, exist_ok=True)
        ta = "Msg_" + _h.md5(_reg_backup.TestBackupSelective.CHAT_A.encode()).hexdigest()
        m = acc / "message" / "message_0.db"
        c = sqlite3.connect(str(m))
        c.execute("CREATE TABLE Name2Id(user_name TEXT, is_session INTEGER)")
        c.execute("INSERT INTO Name2Id VALUES(?, 1)", (_reg_backup.TestBackupSelective.CHAT_A,))
        c.execute(MSG_DDL.format(tag=_h.md5(_reg_backup.TestBackupSelective.CHAT_A.encode()).hexdigest()))
        base = 1900000000
        for i, sid in enumerate((101, 102), start=1):
            c.execute(
                f"INSERT INTO [{ta}] (local_id, server_id, local_type, sort_seq, "
                "real_sender_id, create_time, status, server_seq, origin_source, "
                "source, message_content) VALUES(?,?,1,?,1,?,3,?,2,'s',?)",
                (i, sid, (base + i) * 1000, base + i, sid * 10, f"target-{sid}"))
        c.commit()
        c.close()
        s = acc / "session" / "session.db"
        c = sqlite3.connect(str(s))
        c.execute("CREATE TABLE SessionTable(username TEXT, summary TEXT, "
                  "last_timestamp INTEGER)")
        c.execute("CREATE TABLE Name2Id(user_name TEXT)")
        c.execute("INSERT INTO SessionTable VALUES(?,?,?)",
                  (_reg_backup.TestBackupSelective.CHAT_A, "old", base))
        c.execute("INSERT INTO Name2Id VALUES(?)", (_reg_backup.TestBackupSelective.CHAT_A,))
        c.commit()
        c.close()
        ct = acc / "contact" / "contact.db"
        c = sqlite3.connect(str(ct))
        c.execute("CREATE TABLE contact(id INTEGER PRIMARY KEY, username TEXT, "
                  "nick_name TEXT)")
        c.execute("CREATE TABLE name2id(username TEXT)")
        c.execute("INSERT INTO contact VALUES(1, ?, 'A-old')",
                  (_reg_backup.TestBackupSelective.CHAT_A,))
        c.execute("INSERT INTO name2id VALUES(?)", (_reg_backup.TestBackupSelective.CHAT_A,))
        c.commit()
        c.close()
        return acc

    def _mk_pack(self, td: Path) -> Path:
        """用 build_selective_plain 造一个含 chat A 全部 4 条消息的真包。"""
        from siwx.backup import build_selective_plain
        from siwx.pack import write_pack
        (td / "src").mkdir(parents=True, exist_ok=True)
        shard, sess, contact = _reg_backup.TestBackupSelective()._fixture(td / "src")
        built = build_selective_plain(
            [shard], sess, contact, chats=[_reg_backup.TestBackupSelective.CHAT_A],
            payload_dir=td / "payload", log=lambda *_a: None)
        pack = td / "p.siwxpack"
        write_pack(pack, self.PW, built["files"],
                   {"mode": "selective", "account": self.ACC,
                    "created_at": "2026-10-24T12:00:00", "selection": {}})
        return pack

    def _stage(self, td, out_root):
        from siwx import restore as _restore
        pack = self._mk_pack(td / "mk")
        self._mk_target(out_root)
        return _restore.stage_pack(pack, self.PW, stage_root=td / "stages")

    def test_analyze_diff_counts(self):
        from siwx import restore as _restore
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            stage = self._stage(td, td / "out")
            rep = _restore.analyze(stage, out_root=td / "out")
            self.assertFalse(rep["fresh"])
            self.assertEqual(rep["total_pack"], 4)      # 包内 4 条
            self.assertEqual(rep["total_dup"], 2)       # 101,102 已存在
            self.assertEqual(rep["total_insert"], 2)    # 103,104 将恢复
            chat = next(c for c in rep["chats"]
                        if c["username"] == _reg_backup.TestBackupSelective.CHAT_A)
            self.assertEqual(chat["to_insert"], 2)
            self.assertEqual(chat["display"], "A")      # 包 contact 优先于目标
            # analyze 是只读的：目标库行数不变
            import hashlib as _h2
            m = td / "out" / self.ACC / "message" / "message_0.db"
            c = sqlite3.connect(str(m))
            n = c.execute("SELECT COUNT(*) FROM Msg_"
                          + _h2.md5(
                              _reg_backup.TestBackupSelective.CHAT_A.encode()).hexdigest()
                          ).fetchone()[0]
            c.close()
            self.assertEqual(n, 2)

    def test_apply_then_idempotent(self):
        from siwx import restore as _restore
        import hashlib as _h
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            stage = self._stage(td, td / "out")
            res = _restore.apply(stage, out_root=td / "out",
                                 log=lambda *_a: None)
            self.assertEqual(res["mode"], "merge")
            self.assertEqual(res["inserted"], 2)
            self.assertEqual(res["dup"], 2)
            rshard = td / "out" / self.ACC / "message" / "message_restore_0.db"
            self.assertTrue(rshard.is_file())
            c = sqlite3.connect(str(rshard))
            ta = "Msg_" + _h.md5(_reg_backup.TestBackupSelective.CHAT_A.encode()).hexdigest()
            sids = {r[0] for r in c.execute(
                f"SELECT server_id FROM [{ta}]")}
            self.assertEqual(sids, {103, 104})
            mx = c.execute(f"SELECT MAX(local_id) FROM [{ta}]").fetchone()[0]
            cnt = c.execute(f"SELECT COUNT(*) FROM [{ta}]").fetchone()[0]
            seq = c.execute("SELECT seq FROM sqlite_sequence WHERE name=?",
                            (ta,)).fetchone()
            self.assertEqual((mx, cnt, seq[0]), (2, 2, 2))
            c.close()
            # session 行被包内较新版本覆盖
            s = sqlite3.connect(str(td / "out" / self.ACC / "session" / "session.db"))
            self.assertEqual(
                s.execute("SELECT summary FROM SessionTable WHERE username=?",
                          (_reg_backup.TestBackupSelective.CHAT_A,)).fetchone()[0], "sa")
            s.close()

            # 幂等：同包再 stage+analyze → 0 条将恢复
            stage2 = _restore.stage_pack(td / "mk" / "p.siwxpack", self.PW,
                                         stage_root=td / "stages")
            rep2 = _restore.analyze(stage2, out_root=td / "out")
            self.assertEqual(rep2["total_insert"], 0)
            self.assertEqual(rep2["total_dup"], 4)

    def test_fresh_install(self):
        from siwx import restore as _restore
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            pack = self._mk_pack(td / "mk")
            stage = _restore.stage_pack(pack, self.PW, stage_root=td / "stages")
            rep = _restore.analyze(stage, out_root=td / "empty_out")
            self.assertTrue(rep["fresh"])
            res = _restore.apply(stage, out_root=td / "empty_out",
                                 log=lambda *_a: None)
            self.assertEqual(res["mode"], "install")
            self.assertEqual(res["files"], 3)   # message/session/contact
            self.assertTrue((td / "empty_out" / self.ACC /
                             "message" / "message_0.db").is_file())

    def _mk_pack_zero(self, td: Path) -> Path:
        """用 _fixture_zero_sid 造一个含 chat A 的 server_id 0/NULL 多条
        + >0 若干消息的真包（全部合成占位）。"""
        from siwx.backup import build_selective_plain
        from siwx.pack import write_pack
        (td / "src").mkdir(parents=True, exist_ok=True)
        shard, sess, contact, _ta = \
            _reg_backup.TestBackupSelective()._fixture_zero_sid(td / "src")
        built = build_selective_plain(
            [shard], sess, contact, chats=[_reg_backup.TestBackupSelective.CHAT_A],
            payload_dir=td / "payload", log=lambda *_a: None)
        pack = td / "p.siwxpack"
        write_pack(pack, self.PW, built["files"],
                   {"mode": "selective", "account": self.ACC,
                    "created_at": "2026-10-24T12:00:00", "selection": {}})
        return pack

    def test_apply_keeps_server_id_zero_rows(self):
        """[P1-2 回归] 恢复 apply 路径：server_id=0/NULL 多条全部落库，
        不按裸 server_id 去重跳过；对账口径一致（0/NULL 行算待插入）。"""
        import hashlib as _h
        from siwx import restore as _restore
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            pack = self._mk_pack_zero(td / "mk")
            self._mk_target(td / "out")     # 目标已有 sid 101,102
            stage = _restore.stage_pack(pack, self.PW,
                                         stage_root=td / "stages")
            rep = _restore.analyze(stage, out_root=td / "out")
            self.assertEqual(rep["total_pack"], 6)      # 0/NULL 行逐行计数
            self.assertEqual(rep["total_dup"], 2)       # 101,102 已存在
            self.assertEqual(rep["total_insert"], 4)    # 3 条 0 值 + 1 条 NULL
            res = _restore.apply(stage, out_root=td / "out",
                                 log=lambda *_a: None)
            self.assertEqual(res["inserted"], 4)
            self.assertEqual(res["dup"], 2)
            rshard = td / "out" / self.ACC / "message" / "message_restore_0.db"
            self.assertTrue(rshard.is_file())
            c = sqlite3.connect(str(rshard))
            ta = "Msg_" + _h.md5(
                _reg_backup.TestBackupSelective.CHAT_A.encode()).hexdigest()
            rows = c.execute(
                f"SELECT server_id, message_content FROM [{ta}] "
                f"ORDER BY sort_seq").fetchall()
            c.close()
            self.assertEqual([r[1] for r in rows],
                             ["sys-zero-1", "sys-zero-2", "sys-zero-3",
                              "sys-null"])
            self.assertEqual(sum(1 for r in rows if r[0] == 0), 3)
            self.assertEqual(sum(1 for r in rows if r[0] is None), 1)

    def test_load_stage_rejects_bad_stage_id(self):
        """[P1-5 回归] stage_id 是请求体原样透传值，必须白名单钉死为
        12 位小写 hex——否则 `../..` 可指向暂存根之外的任意目录。"""
        from siwx import restore as _restore
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            stage_root = td / "stages"
            stage_root.mkdir()
            # 合法形态：stage_pack 产物（uuid4().hex[:12]）能原样 load 回来
            pack = self._mk_pack(td / "mk")
            ok = _restore.stage_pack(pack, self.PW, stage_root=stage_root)
            self.assertRegex(ok["id"], r"^[0-9a-f]{12}$")
            loaded = _restore.load_stage(ok["id"], stage_root=stage_root)
            self.assertEqual(loaded["id"], ok["id"])
            # 合法 12 位小写 hex（手工造的 stage）也放行
            fake = stage_root / "0123456789ab"
            fake.mkdir()
            (fake / "manifest.json").write_text("{}", encoding="utf-8")
            self.assertEqual(
                _restore.load_stage("0123456789ab",
                                    stage_root=stage_root)["id"],
                "0123456789ab")
            # 非法形态一律拒绝（异常类型与现有校验一致 → RestoreError）
            for bad in ("../..", "..%2f..", "", "abc",
                        "0123456789abc",          # 13 位
                        "0123456789AB",           # 大写
                        "zzzzzzzzzzzz",           # 非 hex
                        "0123456789a/", "0123-4567-89", "../../etc",
                        None, 123):
                with self.assertRaises(_restore.RestoreError):
                    _restore.load_stage(bad, stage_root=stage_root)

    def test_apply_rejects_manifest_account_traversal(self):
        """[P1-6 回归] manifest account 制包者可控：`../..` 必须被拒，
        且不在 out_root 之外写出任何文件；正常 account 的全新安装不受影响。"""
        from siwx import restore as _restore
        from siwx.pack import write_pack
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            src = td / "src"
            src.mkdir()
            c = sqlite3.connect(str(src / "message_0.db"))
            c.execute("CREATE TABLE Name2Id(user_name TEXT, is_session INTEGER)")
            c.commit()
            c.close()
            pack = td / "p.siwxpack"
            write_pack(pack, self.PW,
                       [("message/message_0.db", src / "message_0.db")],
                       {"mode": "selective", "account": "../..",
                        "created_at": "2026-10-24T12:00:00", "selection": {}})
            stage = _restore.stage_pack(pack, self.PW, stage_root=td / "stages")
            # out_root 放深两层：若校验失效，`../..` 会落到 td/"a"，
            # 断言它只包含预期子树即可证明没有越界写出
            out_root = td / "a" / "b" / "out"
            out_root.mkdir(parents=True)
            with self.assertRaises(_restore.RestoreError):
                _restore.apply(stage, out_root=out_root,
                               log=lambda *_a: None)
            self.assertEqual(list(out_root.rglob("*")), [])
            if (td / "a").exists():
                self.assertEqual(sorted(p.name for p in (td / "a").iterdir()),
                                 ["b"])
                self.assertEqual(sorted(p.name
                                        for p in (td / "a" / "b").iterdir()),
                                 ["out"])

    def test_apply_rejects_payload_rel_escape(self):
        """[P1-6 回归] account 合法但包内 rel 越界（`../evil.db`）：全新安装
        写文件前逐项断言落点在账号目录内，越界即整体失败。"""
        from siwx import restore as _restore
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            pack = self._mk_pack(td / "mk")
            stage = _restore.stage_pack(pack, self.PW, stage_root=td / "stages")
            # 篡改暂存 manifest 注入越界 rel，并在 payload 旁放好源文件
            (stage["dir"] / "evil.db").write_bytes(b"evil")
            mf = dict(stage["manifest"])
            mf["files"] = [{"rel": "../evil.db"}]
            (stage["dir"] / "manifest.json").write_text(
                json.dumps(mf, ensure_ascii=False), encoding="utf-8")
            stage["manifest"] = mf
            out_root = td / "a" / "b" / "out"
            out_root.mkdir(parents=True)
            with self.assertRaises(_restore.RestoreError):
                _restore.apply(stage, out_root=out_root,
                               log=lambda *_a: None)
            # 没有写出任何文件（全新安装会先建账号目录，但失败时它必须为空，
            # 且 evil.db 不得落到账号目录之外）
            self.assertFalse(any(p.is_file() for p in out_root.rglob("*")))
            self.assertFalse((out_root / "evil.db").exists())
            self.assertFalse((out_root.parent / "evil.db").exists())
            self.assertFalse((out_root.parent.parent / "evil.db").exists())

    def test_api_analyze_wrong_password(self):
        from siwx import server
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            exports = td / "exports"
            exports.mkdir()
            shutil.copy2(self._mk_pack(td / "mk"), exports / "p.siwxpack")
            client = server.app.test_client()
            with mock.patch("siwx.api_backup._paths.exports_root",
                            side_effect=lambda: exports), \
                 mock.patch("siwx.restore._paths.data_dir",
                            side_effect=lambda: td / "data"):
                r = client.post("/api/backup/restore/analyze",
                                json={"path": str(exports / "p.siwxpack"),
                                      "password": "wrong-password"})
                self.assertEqual(r.status_code, 400)
                r2 = client.post("/api/backup/restore/analyze",
                                 json={"path": str(exports / "p.siwxpack"),
                                       "password": self.PW})
                self.assertEqual(r2.status_code, 200)
                self.assertIn("stage_id", r2.get_json())


class TestRestoreWechat(IsolatedRootCase):
    """恢复到微信源库：analyze_wechat diff / apply_wechat 合并 / 勾选过滤 / 幂等。

    用 encrypt_database 构造假的微信 db_storage（真 SQLCipher 格式），并 mock
    账号发现——不依赖真实微信环境。"""

    PW = "restore-test-pass"
    ACC = "wxid_test_acc"
    CHAT = _reg_backup.TestBackupSelective.CHAT_A
    SENDER = "wxid_test_sender"

    def _build_fake_wechat(self, db_dir: Path, key: bytes, rows_spec):
        """rows_spec: [(sid, ctime, content)] → 加密的 message_0.db + session.db

        库体必须以 reserved=80 的空库为种子自举（原生 sqlite3 建的库
        reserved=0，页尾 80 字节会被 encrypt_database 拒绝/砍掉）。"""
        import hashlib as _h
        from siwx.sqlcipher import encrypt_database as _enc, \
            decrypt_database as _dec
        msg_dir = db_dir / "message"
        sess_dir = db_dir / "session"
        msg_dir.mkdir(parents=True, exist_ok=True)
        sess_dir.mkdir(parents=True, exist_ok=True)
        tbl = "Msg_" + _h.md5(self.CHAT.encode()).hexdigest()

        def reserved80_empty(dest: Path):
            """手工构造合法 SQLite 空库（page_size=4096、reserved=80）。
            原生 sqlite3 建的库 reserved=0，会被 encrypt_database 拒绝。"""
            b = bytearray(4096)
            b[0:16] = b"SQLite format 3\x00"
            b[16:18] = (4096).to_bytes(2, "big")
            b[18] = 1
            b[19] = 1
            b[20] = 80                                   # reserved ← 关键
            b[21] = 64
            b[22] = 32
            b[23] = 32
            b[24:28] = (1).to_bytes(4, "big")            # change counter
            b[28:32] = (1).to_bytes(4, "big")            # size in pages
            b[40:44] = (1).to_bytes(4, "big")            # schema cookie
            b[44:48] = (4).to_bytes(4, "big")            # schema format
            b[56:60] = (1).to_bytes(4, "big")            # utf8
            b[92:96] = (3045001).to_bytes(4, "big")
            b[100] = 0x0D                                # leaf table b-tree
            b[103:105] = (0).to_bytes(2, "big")          # ncell = 0
            b[105:107] = (4016).to_bytes(2, "big")       # content start
            b[107] = 0                                   # fragmented
            dest.write_bytes(bytes(b))

        plain = db_dir / "_plain_m0.db"
        reserved80_empty(plain)
        c = sqlite3.connect(str(plain))
        c.execute("CREATE TABLE Name2Id(user_name TEXT, is_session INTEGER)")
        c.execute("INSERT INTO Name2Id VALUES(?, 1)", (self.CHAT,))
        c.execute("INSERT INTO Name2Id VALUES(?, 0)", (self.SENDER,))
        c.execute(MSG_DDL.format(tag=_h.md5(self.CHAT.encode()).hexdigest()))
        for i, (sid, ctime, content) in enumerate(rows_spec, start=1):
            c.execute(
                f"INSERT INTO [{tbl}] (local_id, server_id, local_type, "
                "sort_seq, real_sender_id, create_time, status, server_seq, "
                "origin_source, source, message_content) "
                "VALUES(?,?,1,?,2,?,3,?,2,'s',?)",
                (i, sid, ctime * 1000, ctime,
                 sid * 10 if sid else 0, content))
        c.commit()
        c.close()
        _enc(plain, msg_dir / "message_0.db", key)
        plain.unlink()
        sp = sess_dir / "session.db"
        splain = db_dir / "_plain_s.db"
        reserved80_empty(splain)
        c = sqlite3.connect(str(splain))
        c.execute("CREATE TABLE SessionTable(username TEXT, summary TEXT, "
                  "last_timestamp INTEGER)")
        c.execute("CREATE TABLE Name2Id(user_name TEXT)")
        c.execute("CREATE TABLE SessionDeleteTable(username TEXT, "
                  "delete_time INTEGER)")
        c.commit()
        c.close()
        _enc(splain, sp, key)
        splain.unlink()

    def _fake_env(self, td: Path, live_rows, pack_rows):
        """返回 (stage, store, db_dir)。live_rows=真库已有；pack_rows=包内。"""
        import hashlib as _h
        from siwx.pack import write_pack
        key = bytes(range(32))
        db_dir = td / "fake_wechat" / self.ACC / "db_storage"
        self._build_fake_wechat(db_dir, key, live_rows)
        # 两个加密库的 salt 都要注册进 keystore（collect_db_files 全收集）
        store = {}
        for f in (db_dir / "message" / "message_0.db",
                  db_dir / "session" / "session.db"):
            salt_hex = f.read_bytes()[:16].hex()
            store[salt_hex] = {"key": key.hex(), "strategy": "test",
                               "updated": 0}
        # 包：构造包内明文 message_0.db（含 pack_rows），打包
        src = td / "pack_src"
        src.mkdir(parents=True, exist_ok=True)
        c = sqlite3.connect(str(src / "message_0.db"))
        c.execute("CREATE TABLE Name2Id(user_name TEXT, is_session INTEGER)")
        c.execute("INSERT INTO Name2Id VALUES(?, 1)", (self.CHAT,))
        c.execute("INSERT INTO Name2Id VALUES(?, 0)", (self.SENDER,))
        c.execute(MSG_DDL.format(tag=_h.md5(self.CHAT.encode()).hexdigest()))
        for i, (sid, ctime, content) in enumerate(pack_rows, start=1):
            c.execute(
                f"INSERT INTO [Msg_{_h.md5(self.CHAT.encode()).hexdigest()}] "
                "(local_id, server_id, local_type, sort_seq, real_sender_id, "
                "create_time, status, server_seq, origin_source, source, "
                "message_content) VALUES(?,?,1,?,2,?,3,?,2,'s',?)",
                (i, sid, ctime * 1000, ctime,
                 sid * 10 if sid else 0, content))
        c.commit()
        c.close()
        files = [("message/message_0.db", src / "message_0.db")]
        from siwx.pack import write_pack as _wp
        pack = td / "p.siwxpack"
        _wp(pack, self.PW, files,
            {"mode": "selective", "account": self.ACC,
             "created_at": "2026-10-24T12:00:00", "selection": {}})
        from siwx import restore as _restore
        stage = _restore.stage_pack(pack, self.PW, stage_root=td / "stages")
        return stage, store, db_dir

    def test_analyze_wechat_diff_and_apply_idempotent(self):
        import hashlib as _h
        from siwx import restore as _restore
        base = 1900000000
        live = [(101, base, "a"), (102, base + 10, "b")]
        pack = [(101, base, "a"), (102, base + 10, "b"),
                (103, base + 20, "c"), (104, base + 30, "d")]
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            stage, store, db_dir = self._fake_env(td, live, pack)
            with mock.patch("siwx.discover.find_wechat_data_dirs",
                            return_value=[(self.ACC, db_dir)]), \
                 mock.patch("siwx.discover.find_wechat_pids", return_value=[]), \
                 mock.patch("siwx.keystore.load", return_value=store):
                rep = _restore.analyze_wechat(stage)
            self.assertEqual(rep["target"], "wechat")
            self.assertEqual(rep["total_pack"], 4)
            self.assertEqual(rep["total_dup"], 2)
            self.assertEqual(rep["total_insert"], 2)
            chat = next(c for c in rep["chats"]
                        if c["username"] == self.CHAT)
            self.assertTrue(chat["table_exists"])

            # apply（全库会话）→ 插 2 条进假微信库
            with mock.patch("siwx.discover.find_wechat_data_dirs",
                            return_value=[(self.ACC, db_dir)]), \
                 mock.patch("siwx.discover.find_wechat_pids", return_value=[]), \
                 mock.patch("siwx.keystore.load", return_value=store):
                res = _restore.apply_wechat(stage, log=lambda *_a: None)
            self.assertEqual(res["inserted"], 2)
            self.assertIn("message/message_0.db", res["rewrote"])
            # 解密重写后的真库验证
            tbl = "Msg_" + _h.md5(self.CHAT.encode()).hexdigest()
            from siwx.sqlcipher import decrypt_database
            back = td / "verify.db"
            decrypt_database(db_dir / "message" / "message_0.db", back, bytes(range(32)))
            c = sqlite3.connect(str(back))
            sids = {r[0] for r in c.execute(f"SELECT server_id FROM [{tbl}]")}
            mx = c.execute(f"SELECT MAX(local_id) FROM [{tbl}]").fetchone()[0]
            seq = c.execute("SELECT seq FROM sqlite_sequence WHERE name=?",
                            (tbl,)).fetchone()
            c.close()
            self.assertEqual(sids, {101, 102, 103, 104})
            self.assertEqual((mx, seq[0]), (4, 4))

            # 幂等：再 analyze → 0 将恢复
            stage2 = _restore.stage_pack(
                td / "p.siwxpack", self.PW, stage_root=td / "stages")
            with mock.patch("siwx.discover.find_wechat_data_dirs",
                            return_value=[(self.ACC, db_dir)]), \
                 mock.patch("siwx.discover.find_wechat_pids", return_value=[]), \
                 mock.patch("siwx.keystore.load", return_value=store):
                rep2 = _restore.analyze_wechat(stage2)
            self.assertEqual(rep2["total_insert"], 0)

    def test_apply_wechat_chat_filter(self):
        """勾选过滤：只恢复勾选的联系人——未勾选的不写入。"""
        import hashlib as _h
        from siwx import restore as _restore
        base = 1900000000
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            # 复用 _fake_env（单会话 fixture）+ 一个包外联系人过滤即可验证过滤路径
            stage, store, db_dir = self._fake_env(
                td, [], [(201, base, "x"), (202, base + 5, "y")])
            other = "wxid_test_not_in_pack"
            with mock.patch("siwx.discover.find_wechat_data_dirs",
                            return_value=[(self.ACC, db_dir)]), \
                 mock.patch("siwx.discover.find_wechat_pids", return_value=[]), \
                 mock.patch("siwx.keystore.load", return_value=store):
                res = _restore.apply_wechat(stage, chats=[other],
                                            log=lambda *_a: None)
            # 勾选的联系人在包内没有消息 → 0 插入
            self.assertEqual(res["inserted"], 0)
            tbl = "Msg_" + _h.md5(self.CHAT.encode()).hexdigest()
            from siwx.sqlcipher import decrypt_database
            back = td / "v.db"
            decrypt_database(db_dir / "message" / "message_0.db", back,
                             bytes(range(32)))
            c = sqlite3.connect(str(back))
            n = c.execute(f"SELECT COUNT(*) FROM [{tbl}]").fetchone()[0]
            c.close()
            self.assertEqual(n, 0)     # 未勾选 → 未写入

    def test_merge_rows_keeps_server_id_zero_rows(self):
        """[P1-2 回归] apply_wechat/_merge_rows_into_plain 路径：
        server_id=0/NULL 多条全部落库，不按裸 server_id 去重跳过。"""
        import hashlib as _h
        from siwx import restore as _restore
        base = 1900000000
        live = [(101, base, "a")]
        pack = [(101, base, "a"),                 # 与真库重复 → dup
                (0, base + 1, "sys-zero-1"),
                (0, base + 2, "sys-zero-2"),      # 两条 0 值并存
                (None, base + 3, "sys-null"),     # 一条 NULL
                (202, base + 4, "b")]
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            stage, store, db_dir = self._fake_env(td, live, pack)
            with mock.patch("siwx.discover.find_wechat_data_dirs",
                            return_value=[(self.ACC, db_dir)]), \
                 mock.patch("siwx.discover.find_wechat_pids", return_value=[]), \
                 mock.patch("siwx.keystore.load", return_value=store):
                rep = _restore.analyze_wechat(stage)
            self.assertEqual(rep["total_pack"], 5)      # 0/NULL 行逐行计数
            self.assertEqual(rep["total_dup"], 1)       # 仅 101
            self.assertEqual(rep["total_insert"], 4)
            with mock.patch("siwx.discover.find_wechat_data_dirs",
                            return_value=[(self.ACC, db_dir)]), \
                 mock.patch("siwx.discover.find_wechat_pids", return_value=[]), \
                 mock.patch("siwx.keystore.load", return_value=store):
                res = _restore.apply_wechat(stage, log=lambda *_a: None)
            self.assertEqual(res["inserted"], 4)
            self.assertEqual(res["dup"], 1)
            # 解密重写后的真库验证：5 行齐全，0 值 2 条、NULL 1 条
            tbl = "Msg_" + _h.md5(self.CHAT.encode()).hexdigest()
            from siwx.sqlcipher import decrypt_database
            back = td / "verify.db"
            decrypt_database(db_dir / "message" / "message_0.db", back,
                             bytes(range(32)))
            c = sqlite3.connect(str(back))
            rows = c.execute(
                f"SELECT server_id, message_content FROM [{tbl}] "
                f"ORDER BY sort_seq").fetchall()
            c.close()
            self.assertEqual([r[1] for r in rows],
                             ["a", "sys-zero-1", "sys-zero-2", "sys-null", "b"])
            self.assertEqual(sum(1 for r in rows if r[0] == 0), 2)
            self.assertEqual(sum(1 for r in rows if r[0] is None), 1)

    def test_apply_wechat_rejects_manifest_account_traversal(self):
        """[P1-6 回归] manifest account 为 `../..` 时 analyze_wechat /
        apply_wechat 一律拒绝，真库不被改写；正常 account 不受影响
        （正常路径由 test_analyze_wechat_diff_and_apply_idempotent 覆盖）。"""
        from siwx import restore as _restore
        base = 1900000000
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            stage, store, db_dir = self._fake_env(td, [], [(201, base, "x")])
            stage["manifest"]["account"] = "../.."
            with mock.patch("siwx.discover.find_wechat_data_dirs",
                            return_value=[(self.ACC, db_dir)]), \
                 mock.patch("siwx.discover.find_wechat_pids",
                            return_value=[]), \
                 mock.patch("siwx.keystore.load", return_value=store):
                with self.assertRaises(_restore.RestoreError):
                    _restore.analyze_wechat(stage)
                with self.assertRaises(_restore.RestoreError):
                    _restore.apply_wechat(stage, log=lambda *_a: None)
            # 真库未被改写：解密回读行数仍为 0
            from siwx.sqlcipher import decrypt_database
            tbl = "Msg_" + hashlib.md5(self.CHAT.encode()).hexdigest()
            back = td / "verify.db"
            decrypt_database(db_dir / "message" / "message_0.db", back,
                             bytes(range(32)))
            c = sqlite3.connect(str(back))
            n = c.execute(f"SELECT COUNT(*) FROM [{tbl}]").fetchone()[0]
            c.close()
            self.assertEqual(n, 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
