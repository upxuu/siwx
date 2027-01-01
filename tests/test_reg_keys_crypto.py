"""回归测试（密钥与加解密）：SQLCipher 加解密原子性、临时文件唯一性、账号冲突、manifest 来源与密钥剥离、部分命中告警。"""
import hashlib
import hmac as hmac_mod
import json
import os
import shutil
import struct
import tempfile
import unittest
from unittest import mock
from pathlib import Path

from tests._reg_helpers import TempRootCase


class TestDecryptAtomic(unittest.TestCase):
    """构造一个合法的 SQLCipher 4 单页库，验证解密与失败时的原子性。"""

    @staticmethod
    def _encrypt_page(plain_body: bytes, pageno: int, enc_key: bytes,
                      salt: bytes, is_first: bool):
        from Crypto.Cipher import AES
        mac_salt = bytes(b ^ 0x3A for b in salt)
        mac_key = hashlib.pbkdf2_hmac("sha512", enc_key, mac_salt, 2, dklen=32)
        iv = bytes((pageno * 7 + i) & 0xFF for i in range(16))
        ct = AES.new(enc_key, AES.MODE_CBC, iv).encrypt(plain_body)
        if is_first:
            page = salt + ct + iv
        else:
            page = ct + iv
        # 与 verify_enc_key 对齐：HMAC 覆盖 page1[16:]（页 1 跳过 salt）
        mac_input = page[len(salt):] if is_first else page
        mac = hmac_mod.new(mac_key, mac_input, hashlib.sha512)
        mac.update(struct.pack("<I", pageno))
        return page + mac.digest()

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="siwx_db_"))
        from Crypto.Cipher import AES
        from siwx.sqlcipher import PAGE_SZ, RESERVE_SZ, SALT_SZ
        self.enc_key = bytes(range(32))
        salt = bytes(range(16, 32))
        body_len = PAGE_SZ - RESERVE_SZ          # 4016
        # 页 1：正文 4000 字节（salt 占掉 16）
        page1 = self._encrypt_page(bytes((i * 3) & 0xFF for i in range(body_len - SALT_SZ)),
                                   1, self.enc_key, salt, True)
        # 页 2
        page2 = self._encrypt_page(bytes((i * 5) & 0xFF for i in range(body_len)),
                                   2, self.enc_key, salt, False)
        self.src = self.tmp / "src.db"
        self.src.write_bytes(page1 + page2)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_verify_enc_key_accepts_and_rejects(self):
        """verify_enc_key 的真实调用路径（此前全仓只有 mock，零真实覆盖）。

        它是密钥校验的第一道闸：合法 page1 必须放行、错误密钥与截断页必须拒绝。
        页构造复用本类的 _encrypt_page（HMAC 布局与实现严格对齐）；
        原 test_verify_enc_key_byte_layout 的字节布局常量断言并入此处作前置。
        """
        from siwx import sqlcipher as sc
        # 页 1 布局：salt(16) + 密文(4000) + iv(16) + hmac(64) == 4096
        self.assertEqual(sc.PAGE_SZ - sc.RESERVE_SZ + sc.IV_SZ - sc.SALT_SZ, 4016)
        salt = bytes(range(16, 32))
        plain = bytes((i * 3) & 0xFF for i in range(sc.PAGE_SZ - sc.RESERVE_SZ - sc.SALT_SZ))
        page1 = self._encrypt_page(plain, 1, self.enc_key, salt, True)
        self.assertTrue(sc.verify_enc_key(self.enc_key, page1))
        self.assertFalse(sc.verify_enc_key(bytes(32), page1), "错误密钥必须拒绝")
        self.assertFalse(sc.verify_enc_key(self.enc_key, page1[:100]),
                         "长度不足一页必须拒绝而非异常")

    def test_decrypts_and_leaves_no_residue(self):
        from siwx.sqlcipher import decrypt_database
        dst = self.tmp / "out" / "dst.db"
        pages = decrypt_database(self.src, dst, self.enc_key)
        self.assertEqual(pages, 2)
        self.assertTrue(dst.is_file())
        self.assertEqual(dst.stat().st_size, 2 * 4096)
        with dst.open("rb") as f:
            self.assertEqual(f.read(16), b"SQLite format 3\x00")
        residue = list(dst.parent.glob("*.part")) + list(dst.parent.glob("*.tmp"))
        self.assertEqual(residue, [], f"残留临时文件: {residue}")

    def test_decrypted_body_equals_plaintext(self):
        """整库解密的正文必须与原始明文**逐字节一致**（CBC 链式 XOR 回归）。

        覆盖 page1（salt 特例，4000 字节密文）与后续页（4016 字节密文）两种长度。
        现有用例只断言了大小与头部，此处补齐内容校验 —— 这是 strxor 改写
        （由大整数 XOR 换成 C 实现）最直接的回归防线。
        """
        from siwx.sqlcipher import decrypt_database, PAGE_SZ, RESERVE_SZ, SALT_SZ
        dst = self.tmp / "out" / "body.db"
        decrypt_database(self.src, dst, self.enc_key)
        body_len = PAGE_SZ - RESERVE_SZ
        plain1 = bytes((i * 3) & 0xFF for i in range(body_len - SALT_SZ))
        plain2 = bytes((i * 5) & 0xFF for i in range(body_len))
        zeros = b"\x00" * RESERVE_SZ
        expect = b"SQLite format 3\x00" + plain1 + zeros + plain2 + zeros
        self.assertEqual(dst.read_bytes(), expect)

    def test_failure_does_not_clobber_existing_file(self):
        """源库密钥错误时，已存在的明文库必须保持原样。"""
        from siwx.sqlcipher import decrypt_database
        dst = self.tmp / "out" / "dst.db"
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(b"ORIGINAL-GOOD-CONTENT")
        with self.assertRaises(ValueError):
            decrypt_database(self.src, dst, bytes(32))   # 错误密钥
        self.assertEqual(dst.read_bytes(), b"ORIGINAL-GOOD-CONTENT")
        residue = list(dst.parent.glob("*.part"))
        self.assertEqual(residue, [], f"残留临时文件: {residue}")


class TestTempFileUniqueness(unittest.TestCase):
    """`_read_page1` / `decrypt_database` 的临时文件必须并发唯一。

    修复前用 f"siwx_p1_{os.getpid()}.tmp"：Flask 以 threaded=True 运行，
    `/api/status` 每次请求都会走 `collect_db_files` -> `_read_page1`，
    「微信占用中」时同进程多线程会撞名互相覆盖，读到对方的 page1，
    进而把 salt 张冠李戴写进密钥库。
    """

    def test_read_page1_concurrent_no_crosstalk(self):
        """并发读取多个文件，每个都必须拿到自己的 page1。"""
        import threading
        import builtins
        from siwx.sqlcipher import PAGE_SZ, _read_page1

        tmp = Path(tempfile.mkdtemp(prefix="siwx_p1_"))
        # P3-25：把 mkstemp 的落点也限定到本测试目录——否则残留断言是在扫
        # 全局 TEMP，既可能是别的进程/别的用例留下的，也可能被瞬时占用误判。
        old_tempdir = tempfile.tempdir
        tempfile.tempdir = str(tmp)
        try:
            n = 8
            targets = []
            for i in range(n):
                p = tmp / f"db_{i}" / "message.db"
                p.parent.mkdir(parents=True, exist_ok=True)
                marker = 0x10 + i
                p.write_bytes(bytes([marker]) * 16
                              + bytes((j + marker) % 256 for j in range(PAGE_SZ - 16)))
                targets.append((p, marker))

            # 强制走「复制到临时文件」的回退分支。只让每个目标**首次** open
            # 失败（模拟瞬时占用）：回退里的 shutil.copy2 还要再 open 一次源
            # 文件——若每次都失败，只有 3.12+/Windows（copyfile 的 CopyFile2
            # 快路径不经过 builtins.open）能通过，3.10/3.11/macOS 必然返回
            # None，测试就变成了钉 CPython copyfile 的实现细节。改为首次失败
            # 后放行，所有平台都稳定走到 mkstemp 唯一临时名的并发复制路径，
            # 这才是本用例要验证的机制。
            real_open = builtins.open
            locked = {str(p) for p, _ in targets}
            failed_once = set()

            def flaky_open(file, *a, **kw):
                key = str(file)
                if key in locked and key not in failed_once:
                    failed_once.add(key)
                    raise OSError(13, "simulated lock")
                return real_open(file, *a, **kw)

            results, errors = {}, []
            lock = threading.Lock()
            barrier = threading.Barrier(n)

            def worker(path, marker):
                barrier.wait()
                try:
                    pg = _read_page1(path)
                    with lock:
                        results[str(path)] = pg[:16] if pg else None
                except Exception as e:      # noqa: BLE001
                    with lock:
                        errors.append(repr(e))

            builtins.open = flaky_open
            try:
                ts = [threading.Thread(target=worker, args=t) for t in targets]
                for t in ts:
                    t.start()
                for t in ts:
                    t.join()
            finally:
                builtins.open = real_open

            self.assertEqual(errors, [], f"并发异常: {errors}")
            for path, marker in targets:
                self.assertEqual(
                    results.get(str(path)), bytes([marker]) * 16,
                    f"{path.parent.name} 读到的 page1 不匹配（并发串扰）")

            residue = list(tmp.glob("siwx_p1_*.tmp"))
            self.assertEqual(residue, [], f"临时文件残留: {residue}")
        finally:
            tempfile.tempdir = old_tempdir
            shutil.rmtree(tmp, ignore_errors=True)


class TestAccountConflicts(unittest.TestCase):

    def test_detects_duplicate_wxid(self):
        from siwx.discover import find_account_conflicts
        dirs = [
            ("wxid_a", r"C:\x\wxid_a\db_storage"),
            ("wxid_a", r"D:\x\wxid_a\db_storage"),
            ("wxid_b", r"C:\x\wxid_b\db_storage"),
        ]
        conflicts = find_account_conflicts(dirs)
        self.assertEqual(len(conflicts), 1)
        self.assertEqual(conflicts[0]["wxid"], "wxid_a")
        self.assertEqual(len(conflicts[0]["dirs"]), 2)

    def test_no_conflict_returns_empty(self):
        from siwx.discover import find_account_conflicts
        dirs = [("wxid_a", r"C:\x\a\db_storage"),
                ("wxid_b", r"C:\x\b\db_storage")]
        self.assertEqual(find_account_conflicts(dirs), [])

    def test_empty_input(self):
        from siwx.discover import find_account_conflicts
        self.assertEqual(find_account_conflicts([]), [])

    def test_status_api_exposes_conflicts(self):
        """/api/status 必须返回 conflicts 字段（前端据此提示）。"""
        from siwx import server
        client = server.app.test_client()
        resp = client.get("/api/status")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("conflicts", resp.get_json())


class TestManifestSourceGuard(TempRootCase):
    """同名账号共用 output/<wxid>/ 时，来源变更不得静默覆盖已存在产物。

    核心兼容约束：旧 manifest 无 @source（升级自 v5.0.x）必须放行，
    行为与旧版完全一致。
    """

    def setUp(self):
        super().setUp()
        from siwx import extract, keystore
        from siwx import pool
        self.extract, self.pool = extract, pool
        self._bench = []
        # 密钥依赖必须自给自足（吸收上游 f160d9d）：此前依赖开发者本机真实
        # 密钥库，干净环境（CI）里 0 密钥，用例全在 _resolve_key 处因无候选
        # 跳过（ok=0/conflicts=0）。这里 patch keystore.load 注入 salt→key，
        # 不写真实密钥库（上游直接 insert/save 会污染开发机密钥库）。
        self._ks_orig = keystore.load
        keystore.load = lambda: {"aa" * 16: {"key": "ab" * 32,
                                             "strategy": "test", "updated": 0}}
        self._orig = (extract.parse_key, extract.verify_enc_key,
                      extract.decrypt_parallel)
        extract.parse_key = lambda k: b"\x00" * 32
        extract.verify_enc_key = lambda kb, p1: True

        def fake_parallel(tasks, workers=None, on_done=None):
            res = []
            for rel, src, dst, key_hex in tasks:
                Path(dst).parent.mkdir(parents=True, exist_ok=True)
                Path(dst).write_bytes(b"DECRYPTED")
                r = (rel, 2, "ok", "")
                res.append(r)
                if on_done:
                    on_done(r)
            return res

        extract.decrypt_parallel = fake_parallel
        self._bench.append(fake_parallel)

    def tearDown(self):
        from siwx import keystore
        (self.extract.parse_key, self.extract.verify_enc_key,
         self.extract.decrypt_parallel) = self._orig
        keystore.load = self._ks_orig
        super().tearDown()

    def _entry(self, rel, path, size=8192):
        from siwx.sqlcipher import DbEntry
        return DbEntry(rel, Path(path), size, "aa" * 16, b"\x00" * 4096)

    def _make_dirs(self):
        c = self.tmp / "c" / "wxid_t" / "db_storage"
        d = self.tmp / "d" / "wxid_t" / "db_storage"
        for base in (c, d):
            (base / "contact").mkdir(parents=True, exist_ok=True)
            (base / "contact" / "contact.db").write_bytes(b"x" * 8192)
        return c, d

    def test_upgrade_without_source_field_is_allowed(self):
        """升级场景：旧 manifest 无 @source -> 放行（关键兼容性保证）。"""
        c, d = self._make_dirs()
        out = self.tmp / "out" / "wxid_t"
        (out / "contact").mkdir(parents=True, exist_ok=True)
        (out / "contact" / "contact.db").write_bytes(b"LEGACY")

        # 模拟 v5.0.2 的 manifest：只有业务键，没有 @source
        self.pool.save_manifest(out, {
            os.path.join("contact", "contact.db"): {"size": 1, "mtime": 1, "pages": 1,
                                    "key": "ab" * 32}})

        entries = [self._entry(os.path.join("contact", "contact.db"), d / "contact" / "contact.db")]
        rep = self.extract.decrypt_dir(str(d), str(out), log=lambda m: None,
                                      entries=entries, use_cache=True)
        self.assertEqual(rep["conflicts"], 0, "升级用户不应被拦截")
        self.assertEqual(rep["ok"], 1)

    def test_source_change_blocks_overwrite(self):
        """来源变更 + 产物存在 -> 跳过，内容不变。"""
        c, d = self._make_dirs()
        out = self.tmp / "out" / "wxid_t"
        (out / "contact").mkdir(parents=True, exist_ok=True)
        target = out / "contact" / "contact.db"
        target.write_bytes(b"PROTECT-ME")

        self.pool.save_manifest(out, {
            self.extract.SOURCE_FIELD: str(c.resolve()).casefold()})

        entries = [self._entry(os.path.join("contact", "contact.db"), d / "contact" / "contact.db")]
        rep = self.extract.decrypt_dir(str(d), str(out), log=lambda m: None,
                                      entries=entries, use_cache=True)
        self.assertEqual(rep["conflicts"], 1)
        self.assertEqual(target.read_bytes(), b"PROTECT-ME",
                         "其他副本的产物被覆盖了")

    def test_same_source_allows_decrypt(self):
        """来源一致 -> 正常解密。"""
        c, d = self._make_dirs()
        out = self.tmp / "out" / "wxid_t"
        (out / "contact").mkdir(parents=True, exist_ok=True)
        (out / "contact" / "contact.db").write_bytes(b"OLD")

        self.pool.save_manifest(out, {
            self.extract.SOURCE_FIELD: str(d.resolve()).casefold()})

        entries = [self._entry(os.path.join("contact", "contact.db"), d / "contact" / "contact.db")]
        rep = self.extract.decrypt_dir(str(d), str(out), log=lambda m: None,
                                      entries=entries, use_cache=True)
        self.assertEqual(rep["conflicts"], 0)
        self.assertEqual(rep["ok"], 1)

    def test_writes_source_when_absent(self):
        """无历史来源且成功解密后，必须写入 @source。"""
        c, d = self._make_dirs()
        out = self.tmp / "out" / "wxid_t"
        (out / "contact").mkdir(parents=True, exist_ok=True)

        entries = [self._entry(os.path.join("contact", "contact.db"), d / "contact" / "contact.db")]
        self.extract.decrypt_dir(str(d), str(out), log=lambda m: None,
                                entries=entries, use_cache=True)
        m = self.pool.load_manifest(out)
        self.assertEqual(m.get(self.extract.SOURCE_FIELD),
                         str(d.resolve()).casefold())

    def test_no_conflict_when_no_existing_artifact(self):
        """来源变更但无产物 -> 不拦截。"""
        c, d = self._make_dirs()
        out = self.tmp / "out" / "wxid_t"
        (out / "contact").mkdir(parents=True, exist_ok=True)   # 目录在，文件不在
        self.pool.save_manifest(out, {
            self.extract.SOURCE_FIELD: str(c.resolve()).casefold()})

        entries = [self._entry(os.path.join("contact", "contact.db"), d / "contact" / "contact.db")]
        rep = self.extract.decrypt_dir(str(d), str(out), log=lambda m: None,
                                      entries=entries, use_cache=True)
        self.assertEqual(rep["conflicts"], 0)
        self.assertEqual(rep["ok"], 1)

    def test_report_includes_conflicts_count(self):
        """report 必须带 conflicts 字段（供上层/日志展示）。"""
        c, d = self._make_dirs()
        out = self.tmp / "out" / "wxid_t"
        (out / "contact").mkdir(parents=True, exist_ok=True)
        rep = self.extract.decrypt_dir(str(d), str(out), log=lambda m: None,
                                      entries=[], use_cache=True)
        self.assertIn("conflicts", rep)


class TestManifestKeyStrip(unittest.TestCase):
    """S6：缓存清单不再持久化 SQLCipher 明文密钥，旧文件加载即剥离。"""

    def test_sanitize_manifest_strips_key(self):
        from siwx.pool import sanitize_manifest, manifest_has_keys
        m = {"message_0.db": {"size": 1, "mtime": 2, "pages": 3, "key": "ab" * 32},
             "@source": "d:/x"}
        clean = sanitize_manifest(m)
        self.assertNotIn("key", clean["message_0.db"])
        self.assertEqual(clean["@source"], m["@source"])
        self.assertFalse(manifest_has_keys(clean))
        self.assertTrue(manifest_has_keys(m))

    def test_save_load_roundtrip_no_key(self):
        import tempfile
        from pathlib import Path
        from siwx.pool import load_manifest, save_manifest, manifest_has_keys
        with tempfile.TemporaryDirectory() as td:
            save_manifest(Path(td), {"a.db": {"size": 1, "key": "cd" * 32}})
            m = load_manifest(Path(td))
            self.assertFalse(manifest_has_keys(m))


class TestEncryptDatabase(unittest.TestCase):
    """加密器（decrypt_database 的逆运算）回归。

    写入微信源库的功能依赖"加密产物能被现有解密器读回"，因此这里的守门
    指标是**往返字节等价**与**页级布局对称**，而不是加密学本身。
    """

    @staticmethod
    def _plain(pages=3, tail=0):
        """构造一份「解密产物形态」的明文：SQLite 头 + 确定性伪随机页内容，
        每页末 80 字节（reserve 区）为零 —— 与 decrypt_database 的输出一致。"""
        import hashlib as _h
        buf = bytearray()
        buf += b"SQLite format 3\x00"
        total = pages * 4096
        while len(buf) < total:
            buf += _h.sha256(bytes(buf)).digest()
        buf = buf[:total]
        buf[20] = 80                    # reserved=80，过 encrypt_database 校验
        for pg in range(pages):
            off = pg * 4096
            if off + 4096 <= len(buf):
                buf[off + 4016: off + 4096] = b"\x00" * 80
        if tail:
            buf += b"\xAB" * tail
        return bytes(buf)

    def test_round_trip_is_byte_identical(self):
        from siwx.sqlcipher import decrypt_database, encrypt_database
        plain = self._plain(3)
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            src, enc, back = td / "p.db", td / "e.db", td / "b.db"
            src.write_bytes(plain)
            key = bytes(range(32))
            salt = bytes(range(16, 32))
            pages = encrypt_database(src, enc, key, salt=salt)
            self.assertEqual(pages, 3)
            decrypt_database(enc, back, key)
            self.assertEqual(back.read_bytes(), plain)

    def test_hmac_verifies_and_salt_preserved(self):
        """加密产物必须能通过现有 HMAC 校验，且 salt 原样保留。

        salt 是密钥库的主键（keystore 以 salt_hex 索引密钥）：写回微信源库
        时 salt 变了，等于给同一个库换了个身份，密钥库与缓存清单全部对不上。
        """
        from siwx.sqlcipher import encrypt_database, verify_enc_key
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            src, enc = td / "p.db", td / "e.db"
            src.write_bytes(self._plain(2))
            key = bytes(range(32))
            salt = bytes(range(16, 32))
            encrypt_database(src, enc, key, salt=salt)
            raw = enc.read_bytes()
            self.assertTrue(verify_enc_key(key, raw[:4096]))
            self.assertEqual(raw[:16], salt)

    def test_layout_is_symmetric_to_decrypt_side(self):
        """页内布局必须与解密侧严格对称：
        页 1 = salt(16) + ct(4000) + IV(16) + HMAC(64)
        其余 = ct(4016) + IV(16) + HMAC(64)
        """
        import hashlib as _h
        import hmac as _hm
        import struct as _st
        from siwx.sqlcipher import encrypt_database
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            src, enc = td / "p.db", td / "e.db"
            src.write_bytes(self._plain(3))
            key = bytes(range(32))
            salt = bytes(range(16, 32))
            encrypt_database(src, enc, key, salt=salt)
            raw = enc.read_bytes()
            self.assertEqual(len(raw), 3 * 4096)
            # 页 1：IV 在 4016，HMAC 在 4032
            self.assertEqual(len(raw[16:4016]), 4000)
            self.assertEqual(len(raw[4016:4032]), 16)
            self.assertEqual(len(raw[4032:4096]), 64)
            # 页 2：密文区从 0 开始
            self.assertEqual(len(raw[4096:4096 + 4016]), 4016)
            # HMAC 覆盖「密文 + IV」，末尾追加小端页号（实测确认的口径）
            mac_salt = bytes(b ^ 0x3A for b in salt)
            mac_key = _h.pbkdf2_hmac("sha512", key, mac_salt, 2, dklen=32)
            pg2 = raw[4096:8192]
            hm = _hm.new(mac_key, pg2[:4032], _h.sha512)
            hm.update(_st.pack("<I", 2))
            self.assertTrue(_hm.compare_digest(hm.digest(), pg2[4032:4096]))

    def test_partial_tail_page_is_padded(self):
        """末页不足一页时按整页补零（与解密侧行为对称）。"""
        from siwx.sqlcipher import decrypt_database, encrypt_database
        plain = self._plain(2, tail=100)
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            src, enc, back = td / "p.db", td / "e.db", td / "b.db"
            src.write_bytes(plain)
            key = bytes(range(32))
            pages = encrypt_database(src, enc, key, salt=bytes(range(16)))
            self.assertEqual(pages, 3)
            decrypt_database(enc, back, key)
            got = back.read_bytes()
            self.assertEqual(got[:len(plain)], plain)
            self.assertEqual(got[len(plain):], b"\x00" * (4096 - 100))

    def test_rejects_non_sqlite_plaintext(self):
        from siwx.sqlcipher import encrypt_database
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            src = td / "x.bin"
            src.write_bytes(b"NOT-A-SQLITE" + b"\x00" * 5000)
            with self.assertRaises(ValueError):
                encrypt_database(src, td / "e.db", bytes(range(32)))

    def test_rejects_wrong_key_length(self):
        from siwx.sqlcipher import encrypt_database
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            src = td / "p.db"
            src.write_bytes(self._plain(1))
            with self.assertRaises(ValueError):
                encrypt_database(src, td / "e.db", b"short-key")


class TestPartialKeyWarning(TempRootCase):
    """审计 B2：0 < verified < total_salts 时此前只在全灭（verified == 0）
    才解释，部分命中完全静默——9/12 个库解不开，用户看到的是"数据本来
    就这样"。修复后 extract 报告带结构化 warnings（盐一律掩码，绝不输出
    原文），server 的 auto/sync 任务报告聚合携带，CLI 路径账号行点破。"""

    def _salts(self):
        return [
            {"salt": "a" * 32, "dbs": ["message_0.db"], "verified": True,
             "strategy": "缓存", "key_masked": "ab12cd…ef34"},
            {"salt": "b" * 32, "dbs": ["message_0.db", "media_0.db"],
             "verified": False, "strategy": None, "key_masked": None},
            {"salt": "c" * 32, "dbs": ["message_fts.db"], "verified": False,
             "strategy": None, "key_masked": None},
        ]

    def test_partial_hit_generates_structured_warnings(self):
        from siwx import extract
        ws = extract._partial_key_warnings(self._salts(), 1, 3)
        self.assertEqual(len(ws), 2)
        self.assertTrue(all(w["type"] == "partial_keys" for w in ws))
        self.assertEqual([w["verified"] for w in ws], [1, 1])
        self.assertEqual([w["total"] for w in ws], [3, 3])
        self.assertEqual(ws[0]["dbs"], ["message_0.db", "media_0.db"])
        # 原始 salt 绝不出现；掩码口径复用 mask_key（6+4）
        blob = json.dumps(ws, ensure_ascii=False)
        self.assertNotIn("b" * 32, blob)
        self.assertNotIn("c" * 32, blob)
        self.assertIn("…", ws[0]["salt_masked"])
        self.assertTrue(all(w["hint"] for w in ws))

    def test_no_warning_on_full_or_zero_hit(self):
        from siwx import extract
        salts = self._salts()
        self.assertEqual(extract._partial_key_warnings(salts, 3, 3), [])
        # 全灭走函数末尾既有的成因提示块，不在这里重复
        self.assertEqual(extract._partial_key_warnings(salts, 0, 3), [])

    def test_extract_report_attaches_warnings_and_logs(self):
        """全链路：两个 salt 只命中一个 → report 带 warnings + 日志点破。"""
        from siwx import extract
        from siwx.sqlcipher import DbEntry
        # page1 前 16 字节即 salt（verify 夹具按 p1[:16] 识别）
        page1_aa = bytes.fromhex("aa" * 16) + b"\x00" * 4080
        page1_bb = bytes.fromhex("bb" * 16) + b"\x00" * 4080
        entries = [
            DbEntry("contact/contact.db",
                    self.tmp / "contact" / "contact.db", 8192,
                    "aa" * 16, page1_aa),
            DbEntry("message/message_0.db",
                    self.tmp / "message" / "message_0.db", 8192,
                    "bb" * 16, page1_bb),
        ]
        lines = []
        old = (extract.parse_key, extract.verify_enc_key, extract.run_strategies)
        extract.parse_key = lambda k: b"\x00" * 32
        # 只有 salt aa 验证通过；bb 留在未验证侧（含交叉验证复测）
        extract.verify_enc_key = lambda kb, p1: p1[:16].hex() == "aa" * 16
        extract.run_strategies = lambda ctx: None
        try:
            rep = extract.extract_keys_for_dir(
                str(self.tmp / "wxid_test" / "db_storage"), lines.append,
                preset={"aa" * 16: "ab" * 32}, entries=entries)
        finally:
            (extract.parse_key, extract.verify_enc_key,
             extract.run_strategies) = old
        self.assertEqual(rep["verified"], 1)
        self.assertEqual(rep["total_salts"], 2)
        ws = rep["warnings"]
        self.assertEqual(len(ws), 1)
        self.assertEqual(ws[0]["type"], "partial_keys")
        self.assertEqual(ws[0]["dbs"], ["message/message_0.db"])
        # 警告本体不带原始 salt（report.salts[] 含原文属既有内部结构，不在此列）
        self.assertNotIn("bb" * 16, json.dumps(ws, ensure_ascii=False))
        self.assertTrue(any("部分命中" in m for m in lines),
                        f"日志未点破部分命中: {lines[-6:]}")

    def _fake_rep(self):
        return {"wxid": "wxid_test", "db_dir": "x", "db_count": 1,
                "total_salts": 3, "verified": 1, "cached": 0,
                "duration_ms": 1, "salts": [],
                "warnings": [{"type": "partial_keys", "verified": 1,
                              "total": 3, "salt_masked": "aa12cd…wxyz",
                              "dbs": ["message_0.db"], "hint": "重新提取"}]}

    def test_auto_all_logs_partial_note(self):
        """CLI 路径（auto_all）账号行对部分命中点破（细节块已随提取函数打出）。"""
        from siwx import extract
        lines = []
        with mock.patch.object(extract, "_discover",
                               return_value=[("wxid_test", "db_storage")]), \
             mock.patch.object(extract, "_collect_entries_by_dir",
                               return_value={"db_storage": []}), \
             mock.patch.object(extract, "_keystore_preset", return_value={}), \
             mock.patch.object(extract, "extract_keys_for_dir",
                               return_value=self._fake_rep()), \
             mock.patch.object(extract, "decrypt_dir",
                               return_value={"ok": 0, "cached": 0, "failed": 0}):
            extract.auto_all(str(self.tmp / "out"), log=lines.append)
        self.assertTrue(any("部分命中" in m for m in lines),
                        f"CLI 账号行未点破部分命中: {lines[-6:]}")

    def test_server_auto_report_carries_warnings(self):
        from siwx import extract, jobs
        with mock.patch.object(extract, "extract_keys_for_dir",
                               return_value=self._fake_rep()), \
             mock.patch.object(extract, "decrypt_dir",
                               return_value={"ok": 0, "cached": 0, "failed": 0}), \
             mock.patch.object(jobs, "find_wechat_data_dirs",
                               return_value=[("wxid_test", "db_storage")]):
            jobs._run_job("auto")
        rep = jobs._job["report"]
        self.assertEqual(rep["kind"], "auto")
        self.assertEqual(rep["accounts"][0]["warnings"][0]["type"], "partial_keys")
        self.assertEqual(rep["warnings"][0]["type"], "partial_keys")

    def test_server_sync_report_carries_warnings(self):
        from siwx import extract, jobs
        with mock.patch.object(extract, "extract_keys_for_dir",
                               return_value=self._fake_rep()), \
             mock.patch.object(extract, "decrypt_dir",
                               return_value={"ok": 0, "cached": 0, "failed": 0}), \
             mock.patch.object(jobs, "find_wechat_data_dirs",
                               return_value=[("wxid_test", "db_storage")]), \
             mock.patch.object(jobs, "collect_db_files", return_value=[]):
            jobs._run_job("sync")
        rep = jobs._job["report"]
        self.assertEqual(rep["kind"], "sync")
        self.assertEqual(rep["warnings"][0]["type"], "partial_keys")


if __name__ == "__main__":
    unittest.main(verbosity=2)
