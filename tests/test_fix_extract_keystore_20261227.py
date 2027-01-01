"""Wave 1-2 底层加密/提取修复回归（2026-12-27）。

覆盖：
  1. pool/decrypt_dir：全缓存命中路径也清除旧版 .siwx_cache.json 明文 key；
     缓存判定用最新 stat、-wal 签名、来源保护先于缓存命中。
  2. keystore / keystore_macos：拒绝用明文覆盖 SIWXKEY2 密文；读取失败不
     覆盖清空历史密钥；update 原子读写 + schema 校验；ensure_key 竞争安全；
     decrypt_with_key 截断不抛 IndexError。
  3. extract.global_harvest：config_cipher 后对未覆盖 salt 补跑 memscan。
  4. sqlcipher.decrypt_database：逐页 HMAC 校验、截断文件拒绝。
  5. discover：手动路径 list 顶层 / 损坏 JSON / 非法 UTF-8 不崩；迁移原子写。
  6. memscan：跨块边界字面量、[xX]' 正则、非 96 长度滑窗候选。

全部使用合成占位符（wxid_example_01 / ab*32），不读取任何真实数据。
"""
import hashlib
import hmac
import json
import os
import struct
import sys
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from tests._base import IsolatedRootCase

ACCOUNT = "wxid_example_01"
REL = os.path.join("contact", "contact.db")
KEY_HEX = "ab" * 32
KEY_HEX2 = "cd" * 32
SALT_HEX = "aa" * 16
SALT_HEX2 = "bb" * 16


def _noop(*_a):
    pass


# ── 1. decrypt_dir：明文 key 清理 / 最新 stat / 来源保护 / WAL ────────

class _DecryptHarness(IsolatedRootCase):
    def setUp(self):
        super().setUp()
        from siwx import extract, keystore, pool
        self.extract, self.keystore, self.pool = extract, keystore, pool
        self.db = self.tmp / "xwechat_files" / ACCOUNT / "db_storage"
        (self.db / "contact").mkdir(parents=True)
        self.src = self.db / REL
        self.src.write_bytes(b"x" * 8192)
        self.out = self.tmp / "out" / ACCOUNT
        (self.out / "contact").mkdir(parents=True)
        self.dst = self.out / REL
        self.dst.write_bytes(b"DECRYPTED")
        self._patches = [
            mock.patch.object(keystore, "load",
                              lambda: {SALT_HEX: {"key": KEY_HEX,
                                                  "strategy": "test",
                                                  "updated": 0}}),
            mock.patch.object(extract, "parse_key", lambda k: b"\x00" * 32),
            mock.patch.object(extract, "verify_enc_key", lambda kb, p1: True),
        ]
        for p in self._patches:
            p.start()
        self._parallel_calls = []
        self._orig_parallel = extract.decrypt_parallel

    def tearDown(self):
        self.extract.decrypt_parallel = self._orig_parallel
        for p in self._patches:
            p.stop()
        super().tearDown()

    def _entry(self, size=None):
        from siwx.sqlcipher import DbEntry
        st = self.src.stat()
        return DbEntry(REL, self.src, st.st_size if size is None else size,
                       SALT_HEX, b"\x00" * 4096)

    def _install_fake_parallel(self):
        def fake(tasks, workers=None, on_done=None, should_cancel=None):
            self._parallel_calls.append(list(tasks))
            res = []
            for rel, src, dst, key_hex in tasks:
                Path(dst).parent.mkdir(parents=True, exist_ok=True)
                Path(dst).write_bytes(b"DECRYPTED-NEW")
                r = (rel, 2, "ok", "")
                res.append(r)
                if on_done:
                    on_done(r)
            return res

        self.extract.decrypt_parallel = fake

    def _write_manifest(self, data):
        p = self.out / ".siwx_cache.json"
        p.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        return p

    def _decrypt(self, entries=None, log=None, **kw):
        return self.extract.decrypt_dir(
            str(self.db), str(self.out), log=log or (lambda _m: None),
            entries=[self._entry()] if entries is None else entries,
            use_cache=True, **kw)


class TestDecryptDirManifestSecurity(_DecryptHarness):
    def test_all_cached_rewrites_and_strips_plaintext_keys(self):
        """全部缓存命中（tasks 为空）也必须立即重写清理旧明文 key。"""
        st = self.src.stat()
        cache = self._write_manifest({
            REL: {"size": st.st_size, "mtime": int(st.st_mtime),
                  "mtime_ns": int(st.st_mtime_ns), "pages": 1,
                  "key": KEY_HEX2},
        })
        self.extract.decrypt_parallel = lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("全缓存命中路径不应派发解密任务"))
        lines = []
        self._install_fake_parallel()
        rep = self._decrypt(log=lines.append)
        self.assertEqual(rep["cached"], 1)
        self.assertEqual(rep["ok"], 0)
        self.assertEqual([t for call in self._parallel_calls for t in call], [],
                         "全缓存命中路径不应派发解密任务")

        raw = cache.read_text(encoding="utf-8")
        self.assertNotIn(KEY_HEX2, raw, "磁盘缓存清单仍残留明文 key")
        data = json.loads(raw)
        self.assertIn(REL, data)
        self.assertNotIn("key", data[REL])
        self.assertTrue(any("明文密钥" in m for m in lines), lines)
        if os.name != "nt":
            self.assertEqual(cache.stat().st_mode & 0o777, 0o600)

    def test_source_guard_checked_before_cache_hit(self):
        """其他副本产出且 mtime 匹配的产物不得计为缓存命中，应记 conflict。"""
        st = self.src.stat()
        other = str((self.tmp / "other" / ACCOUNT / "db_storage").resolve()).casefold()
        self._write_manifest({
            self.extract.SOURCE_FIELD: other,
            REL: {"size": st.st_size, "mtime": int(st.st_mtime),
                  "mtime_ns": int(st.st_mtime_ns), "pages": 1},
        })
        self._install_fake_parallel()
        rep = self._decrypt()
        self.assertEqual(rep["cached"], 0)
        self.assertEqual(rep["conflicts"], 1)
        self.assertEqual(rep["ok"], 0)
        self.assertEqual(self.dst.read_bytes(), b"DECRYPTED")

    def test_cache_uses_latest_stat_size_not_collection_size(self):
        """缓存判定以最新 st.st_size 为准（e.size 是收集时快照，可能过期）。"""
        st = self.src.stat()
        self._write_manifest({
            REL: {"size": st.st_size, "mtime": int(st.st_mtime),
                  "mtime_ns": int(st.st_mtime_ns), "pages": 1},
        })
        self._install_fake_parallel()
        rep = self._decrypt(entries=[self._entry(size=123456)])
        self.assertEqual(rep["cached"], 1)
        self.assertEqual(rep["ok"], 0)
        self.assertEqual([t for call in self._parallel_calls for t in call], [])

    def test_wal_signature_invalidates_cache(self):
        """同目录 -wal 的 (size, mtime_ns) 纳入源库签名。"""
        wal = Path(str(self.src) + "-wal")
        wal.write_bytes(b"wal-1")
        self._install_fake_parallel()
        rep1 = self._decrypt()
        self.assertEqual(rep1["ok"], 1)
        m = self.pool.load_manifest(self.out)
        self.assertIn("wal_size", m[REL])
        self.assertEqual(m[REL]["wal_size"], 5)
        self.assertEqual(m[REL]["wal_mtime_ns"], int(wal.stat().st_mtime_ns))

        # 未变化 → 命中缓存
        rep2 = self._decrypt()
        self.assertEqual(rep2["cached"], 1)
        self.assertEqual(sum(len(c) for c in self._parallel_calls), 1)

        # WAL 增长（主库不变）→ 必须重解
        wal.write_bytes(b"wal-2-longer")
        stw = wal.stat()
        os.utime(wal, ns=(stw.st_atime_ns, stw.st_mtime_ns + 2_000_000_000))
        rep3 = self._decrypt()
        self.assertEqual(rep3["cached"], 0)
        self.assertEqual(rep3["ok"], 1)
        self.assertEqual(sum(len(c) for c in self._parallel_calls), 2)

    def test_legacy_manifest_without_wal_fields_misses_when_wal_exists(self):
        """旧条目没有 wal 字段，但当前源库出现 -wal → 不敢命中，强制重解。"""
        st = self.src.stat()
        self._write_manifest({
            REL: {"size": st.st_size, "mtime": int(st.st_mtime),
                  "mtime_ns": int(st.st_mtime_ns), "pages": 1},
        })
        Path(str(self.src) + "-wal").write_bytes(b"wal-new")
        self._install_fake_parallel()
        rep = self._decrypt()
        self.assertEqual(rep["cached"], 0)
        self.assertEqual(rep["ok"], 1)


# ── 2. keystore / keystore_macos 安全加固 ────────────────────────────

KEY = bytes(range(32))
STORE = {SALT_HEX: {"key": KEY_HEX, "strategy": "test", "updated": 1}}
STORE2 = {SALT_HEX2: {"key": KEY_HEX2, "strategy": "test", "updated": 2}}


class TestKeystoreMacOSOverwriteGuard(IsolatedRootCase):
    def setUp(self):
        super().setUp()
        from siwx import keystore, keystore_macos
        self.k, self.km = keystore, keystore_macos
        self._p = [
            mock.patch.object(keystore, "_USE_DPAPI", False),
            mock.patch.object(keystore, "_IS_MACOS", True),
            mock.patch.object(keystore, "_legacy_store_path",
                              lambda: self.tmp / "no-legacy" / "keystore.bin"),
        ]
        for p in self._p:
            p.start()

    def tearDown(self):
        for p in self._p:
            p.stop()
        super().tearDown()

    def _write_cipher(self, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        blob = self.km.encrypt_with_key(json.dumps(STORE).encode(), KEY)
        path.write_bytes(blob)
        return blob

    def test_refuses_plaintext_overwrite_when_keychain_unavailable(self):
        p = self.k.store_path()
        blob = self._write_cipher(p)
        with mock.patch.object(self.km, "available", lambda: False):
            with self.assertRaises(OSError):
                self.k.save(STORE2)
        self.assertEqual(p.read_bytes(), blob, "原密文被明文覆盖")
        self.assertTrue(self.km.is_encrypted(p.read_bytes()))

    def test_refuses_plaintext_overwrite_when_encrypt_fails(self):
        p = self.k.store_path()
        blob = self._write_cipher(p)
        with mock.patch.object(self.km, "available", lambda: True), \
             mock.patch.object(self.km, "encrypt",
                               side_effect=OSError("模拟加密失败")):
            with self.assertRaises(OSError):
                self.k.save(STORE2)
        self.assertEqual(p.read_bytes(), blob, "加密失败后原密文被改写")

    def test_fresh_save_falls_back_to_plaintext(self):
        p = self.k.store_path()
        with mock.patch.object(self.km, "available", lambda: False):
            self.k.save(STORE)
            self.assertFalse(self.km.is_encrypted(p.read_bytes()))
            self.assertEqual(self.k.load(), STORE)

    def test_plaintext_existing_can_still_be_overwritten_in_fallback(self):
        p = self.k.store_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(STORE), encoding="utf-8")
        with mock.patch.object(self.km, "available", lambda: False):
            self.k.save(STORE2)
        self.assertFalse(self.km.is_encrypted(p.read_bytes()))
        self.assertEqual(json.loads(p.read_text(encoding="utf-8")), STORE2)

    def test_decrypt_with_key_short_blob_raises_value_error(self):
        blob = self.km.encrypt_with_key(b"payload", KEY)
        for n in (len(self.km.MAGIC), len(self.km.MAGIC) + 1,
                  len(self.km.MAGIC) + 2, 20, len(blob) - 1):
            with self.assertRaises(ValueError, msg=f"len={n}"):
                self.km.decrypt_with_key(blob[:n], KEY)


class TestKeystoreMacOSHelpers(IsolatedRootCase):
    def tearDown(self):
        from siwx import keystore_macos
        keystore_macos._state.update({"checked": False, "ok": False,
                                      "reason": ""})
        super().tearDown()

    def test_available_uses_unique_probe_and_deletes_in_finally(self):
        from siwx import keystore_macos as km
        deleted, services = [], []

        class FakeBackend:
            def set(self, service, account, data):
                services.append(service)

            def get_with(self, service, account):
                return b"mismatch" if service == services[-1] else None

            def delete(self, service, account):
                deleted.append(service)

        km._state.update({"checked": False, "ok": False, "reason": ""})
        with mock.patch.object(km, "_get_backend", lambda: FakeBackend()), \
             mock.patch.object(km.sys, "platform", "darwin"), \
             mock.patch.object(km, "_disable_requested", lambda: False):
            self.assertFalse(km.available())
        self.assertEqual(len(services), 1)
        self.assertTrue(services[0].startswith(km.SERVICE + ".selftest."))
        self.assertEqual(deleted, services, "探测项必须在 finally 中删除")

    def test_ensure_key_race_reads_winner_without_overwrite(self):
        from siwx import keystore_macos as km
        winner = bytes(range(16, 48))
        fresh = bytes(range(100, 132))
        calls = {"get": 0, "add": 0, "set": 0}

        class FakeBackend:
            def random_bytes(self, n):
                return fresh

            def get_with(self, service, account):
                calls["get"] += 1
                return None if calls["get"] == 1 else winner

            def add_if_absent(self, service, account, data):
                calls["add"] += 1
                return False   # 另一进程刚刚抢先写入

            def set(self, service, account, data):
                calls["set"] += 1

        with mock.patch.object(km, "_get_backend", lambda: FakeBackend()):
            self.assertEqual(km.ensure_key(), winner)
        self.assertEqual(calls["set"], 0, "竞争失败方绝不能覆盖胜出方的 key")
        self.assertEqual(calls["add"], 1)


class TestKeystoreReadFailure(IsolatedRootCase):
    def setUp(self):
        super().setUp()
        from siwx import keystore
        self.k = keystore
        self._p = [
            mock.patch.object(keystore, "_USE_DPAPI", False),
            mock.patch.object(keystore, "_IS_MACOS", False),
            mock.patch.object(keystore, "_legacy_store_path",
                              lambda: self.tmp / "no-legacy" / "keystore.bin"),
        ]
        for p in self._p:
            p.start()

    def tearDown(self):
        for p in self._p:
            p.stop()
        super().tearDown()

    def _corrupt_store(self, payload=b"not-json-at-all"):
        p = self.k.store_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(payload)
        return p

    def test_load_distinguishes_missing_vs_failed(self):
        self.assertEqual(self.k.load_strict(), {})      # 文件不存在
        self.assertFalse(self.k.load_failed(self.k.load()))

        for payload in (b"not-json-at-all", b"\x00\x01\xff" * 8, b"[1, 2]"):
            p = self._corrupt_store(payload)
            store = self.k.load()
            self.assertEqual(store, {}, payload[:8])
            self.assertTrue(self.k.load_failed(store))
            with self.assertRaises(self.k.KeystoreReadError):
                self.k.load_strict()
            self.assertEqual(p.read_bytes(), payload, "读取失败不得改动原文件")

    def test_update_refuses_to_clear_store_on_read_failure(self):
        p = self._corrupt_store(b"{broken")
        touched = []

        def mutator(store):
            touched.append(True)
            store[SALT_HEX] = {"key": KEY_HEX}

        with self.assertRaises(self.k.KeystoreReadError):
            self.k.update(mutator)
        self.assertEqual(touched, [], "读取失败时不应进入 mutator")
        self.assertEqual(p.read_bytes(), b"{broken", "历史密钥库被空库覆盖")

    def test_update_merges_under_lock_and_validates_schema(self):
        p = self.k.store_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps({
            SALT_HEX: {"key": KEY_HEX, "strategy": "old", "updated": 1},
            "bad_non_dict": "oops",
            "bad_no_key": {"strategy": "x"},
            "bad_key_type": {"key": 123},
        }), encoding="utf-8")

        loaded = self.k.load()
        self.assertEqual(set(loaded), {SALT_HEX}, "坏记录必须被跳过")
        self.assertFalse(self.k.load_failed(loaded))

        self.k.update(lambda s: s.__setitem__(
            SALT_HEX2, {"key": KEY_HEX2, "strategy": "new", "updated": 2}))
        after = json.loads(p.read_text(encoding="utf-8"))
        self.assertIn(SALT_HEX, after)
        self.assertIn(SALT_HEX2, after)

    def test_extract_does_not_clear_corrupt_keystore(self):
        from siwx import extract
        from siwx.sqlcipher import DbEntry
        p = self._corrupt_store(b"corrupt-keystore")
        entries = [DbEntry(REL, self.tmp / "db" / REL, 8192, SALT_HEX,
                           bytes.fromhex(SALT_HEX) + b"\x00" * 4080)]
        lines = []
        old = (extract.parse_key, extract.verify_enc_key, extract.run_strategies)
        extract.parse_key = lambda k: b"\x00" * 32
        extract.verify_enc_key = lambda kb, p1: p1[:16].hex() == SALT_HEX
        extract.run_strategies = lambda ctx: None
        try:
            rep = extract.extract_keys_for_dir(
                str(self.tmp / "wxid_example_01" / "db_storage"),
                lines.append, preset={SALT_HEX: KEY_HEX}, entries=entries)
        finally:
            (extract.parse_key, extract.verify_enc_key,
             extract.run_strategies) = old
        self.assertEqual(rep["verified"], 1)
        self.assertEqual(p.read_bytes(), b"corrupt-keystore",
                         "extract 遇到读取失败不得覆盖清空历史密钥库")


# ── 3. global_harvest 补跑 memscan ──────────────────────────────────

class TestGlobalHarvestMemscan(IsolatedRootCase):
    def _run(self, cc_fn, mem_fn):
        from siwx import extract
        from siwx import strategies as st
        calls = []

        def wrap(name, fn):
            mod = types.ModuleType(f"fake.{name}")

            def run(ctx):
                calls.append(name)
                return fn(ctx)

            mod.extract = run
            return mod

        fake_cc = wrap("config_cipher", cc_fn)
        fake_mem = wrap("memscan", mem_fn)
        entries = {
            "db": [
                SimpleNamespace(salt_hex=SALT_HEX, page1=b"\x00" * 4096),
                SimpleNamespace(salt_hex=SALT_HEX2, page1=b"\x01" * 4096),
            ]
        }
        lines = []
        with mock.patch.object(extract.platform, "system",
                               return_value="Windows"), \
             mock.patch.object(st, "config_cipher", fake_cc, create=True), \
             mock.patch.object(st, "memscan", fake_mem, create=True):
            km, attr = extract.global_harvest(
                [(ACCOUNT, "db")], entries, log=lines.append)
        return km, attr, calls, lines

    def test_memscan_runs_for_uncovered_salts(self):
        def cc(ctx):
            ctx["key_map"][SALT_HEX] = KEY_HEX
            ctx["attrib"][SALT_HEX] = "cipher"

        def mem(ctx):
            self.assertIn(SALT_HEX2, ctx["page1_by_salt"])
            ctx["key_map"][SALT_HEX2] = KEY_HEX2
            ctx["attrib"][SALT_HEX2] = "memscan"

        km, attr, calls, _lines = self._run(cc, mem)
        self.assertEqual(calls, ["config_cipher", "memscan"])
        self.assertEqual(km, {SALT_HEX: KEY_HEX, SALT_HEX2: KEY_HEX2})
        self.assertEqual(attr[SALT_HEX], "cipher")
        self.assertEqual(attr[SALT_HEX2], "memscan")

    def test_memscan_skipped_when_config_cipher_covers_all(self):
        def cc(ctx):
            ctx["key_map"][SALT_HEX] = KEY_HEX
            ctx["key_map"][SALT_HEX2] = KEY_HEX2
            ctx["attrib"][SALT_HEX] = "cipher"
            ctx["attrib"][SALT_HEX2] = "cipher"

        km, _attr, calls, _lines = self._run(cc, lambda ctx: None)
        self.assertEqual(calls, ["config_cipher"])
        self.assertEqual(set(km), {SALT_HEX, SALT_HEX2})


# ── 4. sqlcipher 逐页 HMAC 与截断拒绝 ───────────────────────────────

class TestSqlcipherStrict(unittest.TestCase):
    KEY = bytes(range(32))
    SALT = bytes(range(16, 32))

    @staticmethod
    def _plain(pages: int) -> bytes:
        from siwx.sqlcipher import PAGE_SZ, RESERVE_SZ
        body_len = PAGE_SZ - RESERVE_SZ
        buf = bytearray((i * 37 + 11) & 0xFF for i in range(pages * PAGE_SZ))
        buf[:16] = b"SQLite format 3\x00"
        buf[20] = RESERVE_SZ
        for pg in range(pages):
            off = pg * PAGE_SZ
            buf[off + body_len: off + PAGE_SZ] = b"\x00" * RESERVE_SZ
        return bytes(buf)

    def setUp(self):
        import tempfile
        from siwx.sqlcipher import encrypt_database
        self._tmp = tempfile.TemporaryDirectory(prefix="siwx_sc_")
        self.tmp = Path(self._tmp.name)
        self.plain = self._plain(3)
        src = self.tmp / "plain.db"
        src.write_bytes(self.plain)
        self.enc = self.tmp / "enc.db"
        encrypt_database(src, self.enc, self.KEY, salt=self.SALT)

    def tearDown(self):
        self._tmp.cleanup()

    def test_valid_roundtrip(self):
        from siwx.sqlcipher import decrypt_database
        dst = self.tmp / "out.db"
        self.assertEqual(decrypt_database(self.enc, dst, self.KEY), 3)
        self.assertEqual(dst.read_bytes(), self.plain)

    def test_bad_page_hmac_is_rejected(self):
        from siwx.sqlcipher import PAGE_SZ, decrypt_database
        bad = self.tmp / "bad.db"
        raw = bytearray(self.enc.read_bytes())
        raw[PAGE_SZ + 100] ^= 0xFF           # 篡改第 2 页密文
        bad.write_bytes(bytes(raw))
        dst = self.tmp / "out_bad.db"
        with self.assertRaises(ValueError) as cm:
            decrypt_database(bad, dst, self.KEY)
        self.assertIn("page2 HMAC", str(cm.exception))
        self.assertFalse(dst.exists(), "校验失败不得写出产物")

        # verify_pages=False 可显式关闭逐页校验（兼容排障/旧行为）
        dst2 = self.tmp / "out_noverify.db"
        self.assertEqual(
            decrypt_database(bad, dst2, self.KEY, verify_pages=False), 3)
        self.assertTrue(dst2.is_file())

    def test_truncated_file_is_rejected(self):
        from siwx.sqlcipher import decrypt_database
        trunc = self.tmp / "trunc.db"
        trunc.write_bytes(self.enc.read_bytes()[:-100])
        for kw in ({}, {"verify_pages": False}):
            dst = self.tmp / f"out_trunc_{bool(kw)}.db"
            with self.assertRaises(ValueError):
                decrypt_database(trunc, dst, self.KEY, **kw)
            self.assertFalse(dst.exists(), "截断文件不得产出补零的“成功”库")


# ── 5. discover 手动路径配置 ────────────────────────────────────────

class TestDiscoverManualPaths(IsolatedRootCase):
    def _make_db(self, account=ACCOUNT):
        db = self.tmp / "custom" / account / "db_storage"
        db.mkdir(parents=True)
        return db

    def test_top_level_list_is_accepted(self):
        from siwx.discover import load_manual_data_dirs, manual_paths_file
        db = self._make_db()
        p = manual_paths_file()
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps([str(db)]), encoding="utf-8")
        self.assertEqual(load_manual_data_dirs(),
                         [(ACCOUNT, str(db.resolve()))])

    def test_corrupt_json_and_bad_utf8_return_empty(self):
        from siwx.discover import load_manual_data_dirs, manual_paths_file
        p = manual_paths_file()
        p.parent.mkdir(parents=True, exist_ok=True)
        for payload in (b"{broken", b"\xff\xfe\x00\x80", b'"just-a-string"',
                        b"123", b'{"paths": 123}'):
            p.write_bytes(payload)
            self.assertEqual(load_manual_data_dirs(), [], payload)

    def test_migrates_legacy_list_atomically(self):
        from siwx import paths
        from siwx.discover import load_manual_data_dirs, manual_paths_file
        db = self._make_db()
        legacy = paths.app_root() / "wechat_paths.json"
        legacy.write_text(json.dumps([str(db)]), encoding="utf-8")
        loaded = load_manual_data_dirs()
        self.assertEqual(loaded, [(ACCOUNT, str(db.resolve()))])
        dest = manual_paths_file()
        self.assertTrue(dest.is_file())
        self.assertFalse(legacy.exists())
        self.assertEqual(json.loads(dest.read_text(encoding="utf-8")),
                         [str(db)])
        self.assertEqual(list(dest.parent.glob("*.tmp")), [])


# ── 6. memscan 跨块边界 / 滑窗 ──────────────────────────────────────

def _page1_for(enc_key: bytes, salt: bytes) -> bytes:
    from siwx import sqlcipher
    page = bytearray(sqlcipher.PAGE_SZ)
    page[:sqlcipher.SALT_SZ] = salt
    for i in range(sqlcipher.SALT_SZ, sqlcipher.PAGE_SZ):
        page[i] = (i * 7 + 11) & 0xFF
    mac_key = sqlcipher._mac_key(enc_key, salt)
    hm = hmac.new(
        mac_key,
        bytes(page[sqlcipher.SALT_SZ:
                   sqlcipher.PAGE_SZ - sqlcipher.RESERVE_SZ + sqlcipher.IV_SZ]),
        hashlib.sha512)
    hm.update(struct.pack("<I", 1))
    page[sqlcipher.PAGE_SZ - sqlcipher.HMAC_SZ:] = hm.digest()
    return bytes(page)


@unittest.skipUnless(sys.platform == "win32", "memscan 依赖 Windows winproc")
class TestMemscan(unittest.TestCase):
    KEY = bytes((i * 7 + 3) & 0xFF for i in range(32))
    SALT = bytes(range(16))

    def test_regex_accepts_uppercase_and_windows(self):
        from siwx.strategies.memscan import HEX_RE, _key_windows
        key_hex, salt_hex = self.KEY.hex(), self.SALT.hex()
        m = HEX_RE.search(f"zz X'{key_hex}{salt_hex}' yy".encode())
        self.assertIsNotNone(m)
        self.assertEqual(list(_key_windows(m.group(1).decode().lower())),
                         [(key_hex, salt_hex)])
        # 非 96 长度：key 位于偏移 32 的 128 位字面量仍能滑窗命中
        longer = "00" * 16 + key_hex + salt_hex
        self.assertEqual(len(longer), 128)
        self.assertIn((key_hex, salt_hex), list(_key_windows(longer)))
        # 仅 key 的 64 位字面量
        self.assertIn((key_hex, None), list(_key_windows(key_hex)))

    def test_literal_crossing_chunk_boundary_is_found(self):
        from siwx import winproc
        from siwx.strategies import memscan
        from siwx.sqlcipher import PAGE_SZ
        key_hex, salt_hex = self.KEY.hex(), self.SALT.hex()
        literal = f"X'{key_hex}{salt_hex}'".encode()
        region_size = 4 * 1024 * 1024 + 512
        boundary = 4 * 1024 * 1024
        start = boundary - 30          # 字面量横跨 4MB 分块边界
        base = 0x10000000
        buf = bytearray(region_size)
        buf[start:start + len(literal)] = literal

        def fake_read_mem(_h, addr, size):
            off = addr - base
            if off < 0 or off >= region_size:
                return b""
            return bytes(buf[off:off + size])

        ctx = {
            "page1_by_salt": {salt_hex: _page1_for(self.KEY, self.SALT)},
            "key_map": {}, "attrib": {},
            "log": _noop, "dbg": _noop,
        }
        with mock.patch.object(winproc, "psutil_pid_list", lambda: [4242]), \
             mock.patch.object(winproc, "open_process", lambda pid: "h"), \
             mock.patch.object(winproc, "close_handle", lambda h: None), \
             mock.patch.object(winproc, "enum_regions",
                               lambda h: [(base, region_size)]), \
             mock.patch.object(winproc, "read_mem", fake_read_mem):
            found = memscan.extract(ctx)
        self.assertEqual(found, 1)
        self.assertEqual(ctx["key_map"][salt_hex], key_hex)
        self.assertEqual(ctx["attrib"][salt_hex], "memscan")


if __name__ == "__main__":
    unittest.main()
