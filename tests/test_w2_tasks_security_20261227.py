"""Wave 2-1 回归：任务槽 jid/游标、跨槽冲突域、Web 安全边界与状态缓存。

全部使用合成占位符（wxid_example_01 / example）与临时目录，
不读取真实微信库、不访问外网、不依赖本机进程状态。
"""
from __future__ import annotations

import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

from tests._base import IsolatedRootCase

ACCOUNT = "wxid_example_01"


def _reset_slot(slot):
    """把 TaskSlot 复位到空闲初始状态（不影响其它用例的隔离夹具）。"""
    with slot.lock:
        slot.state.clear()
        slot.state.update({
            "running": False, "mode": None, "done": False, "ok": False,
            "logs": [], "report": None, "error": None, "export_dir": None,
            "progress": {"pct": 0, "msg": ""}, "jid": "",
        })
        slot._trimmed = 0
        slot._mask_cache.clear()
    slot.cancel_event.clear()


class _W2Base(IsolatedRootCase):
    def setUp(self):
        super().setUp()
        from siwx import api_backup, api_media_backup, jobs
        from siwx.task_slot import TASK_COORDINATOR
        TASK_COORDINATOR.reset()
        _reset_slot(jobs.MAIN_SLOT)
        jobs._LOG_RING.clear()
        _reset_slot(api_backup.BACKUP_SLOT)
        _reset_slot(api_backup.RESTORE_SLOT)
        _reset_slot(api_media_backup.BACKUP_SLOT)
        self.coord = TASK_COORDINATOR

    def tearDown(self):
        from siwx import api_backup, api_media_backup, jobs
        self.coord.reset()
        _reset_slot(jobs.MAIN_SLOT)
        jobs._LOG_RING.clear()
        _reset_slot(api_backup.BACKUP_SLOT)
        _reset_slot(api_backup.RESTORE_SLOT)
        _reset_slot(api_media_backup.BACKUP_SLOT)
        super().tearDown()


class TestTaskSlotJidAndSince(_W2Base):

    def test_jid_generated_unique_after_each_acquire(self):
        from siwx.task_slot import TaskSlot
        slot = TaskSlot({"running": False, "done": False, "ok": False,
                         "logs": [], "progress": {"pct": 0, "msg": ""}},
                        max_logs=10, trim_batch=2)
        self.assertTrue(slot.try_acquire({"mode": "sync"})[0])
        jid1 = slot.state.get("jid")
        self.assertTrue(jid1)
        self.assertEqual(slot.snapshot(lambda s: s)["jid"], jid1)
        slot.finish()
        self.assertTrue(slot.try_acquire({"mode": "sync"})[0])
        jid2 = slot.state.get("jid")
        self.assertTrue(jid2)
        self.assertNotEqual(jid1, jid2)
        self.assertEqual(slot.snapshot(lambda s: s)["jid"], jid2)

    def test_snapshot_since_out_of_range_never_rolls_back_or_misses(self):
        from siwx.task_slot import TaskSlot
        slot = TaskSlot({"running": False, "done": False, "ok": False,
                         "logs": [], "progress": {"pct": 0, "msg": ""}},
                        max_logs=5, trim_batch=2)
        slot.try_acquire({"mode": "sync"})
        for i in range(6):
            slot.append_log([i, f"line{i}"])
        # trimmed=2, retained 4 条（line2..line5），total=6
        snap = slot.snapshot(lambda s: s, since=-3)
        self.assertEqual([x[1] for x in snap["logs"]],
                         ["line2", "line3", "line4", "line5"])
        self.assertEqual(snap["next_since"], 6)
        snap = slot.snapshot(lambda s: s, since=100)
        self.assertEqual(snap["logs"], [])
        self.assertEqual(snap["next_since"], 6)
        snap = slot.snapshot(lambda s: s, since=6)
        self.assertEqual(snap["logs"], [])
        self.assertEqual(snap["next_since"], 6)
        snap = slot.snapshot(lambda s: s, since=4)
        self.assertEqual([x[1] for x in snap["logs"]], ["line4", "line5"])
        self.assertEqual(snap["next_since"], 6)

    def test_append_job_log_uses_single_trim_pass(self):
        from siwx import jobs
        slot = jobs.MAIN_SLOT
        with slot.lock:
            saved_state = {
                k: (list(v) if isinstance(v, list)
                    else dict(v) if isinstance(v, dict) else v)
                for k, v in slot.state.items()
            }
            saved_trimmed = slot._trimmed
            saved_ring = list(jobs._LOG_RING)
        try:
            _reset_slot(slot)
            for i in range(slot._max_logs + 5):
                jobs._append_job_log(f"line-{i}")
            with slot.lock:
                self.assertLessEqual(len(slot.state["logs"]), slot._max_logs)
                # 越过上限一次只裁剪一个批次（复用了 TaskSlot.append_log）
                self.assertEqual(slot._trimmed, slot._trim_batch)
            self.assertLessEqual(len(jobs._LOG_RING), jobs._LOG_RING_MAX)
            self.assertIn(f"line-{slot._max_logs + 4}",
                          slot.state["logs"][-1])
        finally:
            with slot.lock:
                slot.state.clear()
                slot.state.update(saved_state)
                slot._trimmed = saved_trimmed
            jobs._LOG_RING[:] = saved_ring


class TestCoordinatorConflicts(_W2Base):

    def test_coordinator_basic_exclusive_and_token_release(self):
        ok, owner = self.coord.try_acquire("backup", "加密备份")
        self.assertTrue(ok)
        self.assertEqual(owner, "")
        ok2, busy = self.coord.try_acquire("sync", "增量同步")
        self.assertFalse(ok2)
        self.assertEqual(busy, "加密备份")
        self.assertEqual(self.coord.owner(), "加密备份")
        self.assertFalse(self.coord.release("backup", token="wrong-token"))
        self.assertTrue(self.coord.is_busy())
        self.assertTrue(self.coord.release("backup"))
        self.assertIsNone(self.coord.current())
        self.assertTrue(self.coord.try_acquire("sync", "增量同步")[0])

    def test_cross_slot_409_mentions_occupier(self):
        from siwx import api_media_backup, api_update, paths, server
        out = paths.out_root() / ACCOUNT
        out.mkdir(parents=True, exist_ok=True)
        self.assertTrue(self.coord.try_acquire("backup", "加密备份")[0])
        c = server.app.test_client()

        r = c.post("/api/run", json={"mode": "decrypt"})
        self.assertEqual(r.status_code, 409)
        self.assertIn("加密备份", r.get_json()["error"])

        r = c.post("/api/settings/clear", json={"kind": "output"})
        self.assertEqual(r.status_code, 409)
        self.assertIn("加密备份", r.get_json()["error"])
        self.assertTrue(out.is_dir(), "冲突时不得删除输出目录")

        with mock.patch.object(api_update, "has_update",
                               side_effect=AssertionError("冲突时不应联网")):
            r = c.post("/api/update/do")
        self.assertEqual(r.status_code, 409)
        self.assertIn("加密备份", r.get_json()["error"])

        with mock.patch("siwx.discover.find_wechat_pids", return_value=[]):
            r = c.post("/api/backup/start", json={
                "mode": "full", "password": "long-enough-pw"})
        self.assertEqual(r.status_code, 409)
        self.assertIn("加密备份", r.get_json()["error"])

        with mock.patch.object(api_media_backup.validate, "account_dir",
                               return_value=out):
            r = c.post("/api/media/backup/start", json={"account": ACCOUNT})
        self.assertEqual(r.status_code, 409)
        self.assertIn("加密备份", r.get_json()["error"])

        # 释放后同一入口恢复可用（不再 409）
        self.coord.release("backup")
        r = c.post("/api/settings/clear", json={"kind": "output"})
        self.assertEqual(r.status_code, 200)
        self.assertIsNone(self.coord.current())


class TestJsonValidation(_W2Base):

    def test_non_dict_json_returns_400(self):
        from siwx import server
        c = server.app.test_client()
        paths = (
            "/api/export/open", "/api/export/render", "/api/stats/refresh",
            "/api/settings/clear", "/api/settings/auto-sync",
            "/api/sns/export", "/api/backup/start", "/api/backup/peek",
            "/api/backup/restore/analyze", "/api/backup/restore/apply",
            "/api/media/backup/start", "/api/run", "/api/discover/validate",
        )
        for path in paths:
            for body in (["not", "a", "dict"], "just-a-string"):
                r = c.post(path, json=body)
                self.assertEqual(r.status_code, 400, f"{path} <- {body!r}")
                self.assertIn("JSON 对象", r.get_json().get("error", ""))

    def test_stats_invalid_dates_return_400(self):
        from siwx import server
        c = server.app.test_client()
        for bad in ("2024-02-30", "2024-13-01", "2024-00-10",
                    "2024-01-01extra", "2024-1-1", "2024/01/01"):
            r = c.get("/api/stats/overview",
                      query_string={"account": ACCOUNT, "start": bad})
            self.assertEqual(r.status_code, 400, bad)
            r2 = c.get("/api/stats/overview",
                       query_string={"account": ACCOUNT, "end": bad})
            self.assertEqual(r2.status_code, 400, bad)
        # 合法闰年日期通过参数校验（无产物时落到 404 而不是 400）
        r = c.get("/api/stats/overview",
                  query_string={"account": ACCOUNT, "start": "2024-02-29"})
        self.assertEqual(r.status_code, 404)

    def test_run_validates_mode_workers_and_export_opts(self):
        from siwx import server
        c = server.app.test_client()
        for body in ({"mode": "no_such_mode"}, {}, {"mode": 123}):
            r = c.post("/api/run", json=body)
            self.assertEqual(r.status_code, 400, body)
        for workers in (0, -1, 33, "4", True, 1.5):
            r = c.post("/api/run", json={"mode": "decrypt", "workers": workers})
            self.assertEqual(r.status_code, 400, workers)
        r = c.post("/api/run", json={"mode": "export", "export_opts": ["x"]})
        self.assertEqual(r.status_code, 400)
        self.assertFalse(c.get("/api/job").get_json()["running"])

    def test_sns_export_strict_types(self):
        from siwx import paths, server
        acc = paths.out_root() / ACCOUNT / "sns"
        acc.mkdir(parents=True, exist_ok=True)
        (acc / "sns.db").write_bytes(b"")
        c = server.app.test_client()
        base = {"account": ACCOUNT, "format": "json"}
        bad_bodies = (
            {**base, "usernames": "wxid_example_02"},
            {**base, "usernames": ["ok", 123]},
            {**base, "limit": 0},
            {**base, "limit": -3},
            {**base, "limit": "5"},
            {**base, "limit": True},
            {**base, "media": "true"},
            {**base, "images": 1},
            {**base, "videos": "false"},
            {**base, "livephotos": 0},
            {**base, "username": 123},
        )
        for body in bad_bodies:
            r = c.post("/api/sns/export", json=body)
            self.assertEqual(r.status_code, 400, body)
        self.assertFalse(c.get("/api/job").get_json()["running"])


class TestSecurityAndErrorHandling(_W2Base):

    def test_security_headers_present(self):
        from siwx import server
        c = server.app.test_client()
        for path in ("/api/job", "/pages/export.js", "/app.js"):
            r = c.get(path)
            self.assertEqual(r.status_code, 200, path)
            self.assertEqual(r.headers.get("X-Frame-Options"), "DENY")
            self.assertEqual(r.headers.get("X-Content-Type-Options"), "nosniff")
            self.assertEqual(r.headers.get("Referrer-Policy"), "same-origin")

    def test_unhandled_500_is_generic_with_request_id(self):
        from siwx import jobs, server
        c = server.app.test_client()
        secret = "secret-detail C:/Users/example/private.txt"
        with mock.patch.object(jobs.MAIN_SLOT, "snapshot",
                               side_effect=RuntimeError(secret)):
            r = c.get("/api/job")
        self.assertEqual(r.status_code, 500)
        raw = r.get_data(as_text=True)
        self.assertNotIn("secret-detail", raw)
        self.assertNotIn("example", raw)
        body = r.get_json()
        self.assertEqual(body["error"], "服务器内部错误")
        self.assertTrue(body.get("request_id"))
        self.assertEqual(r.headers.get("X-Frame-Options"), "DENY")

    def test_plugin_theme_links_escape_and_urlencode(self):
        from siwx import app_factory
        theme = types.SimpleNamespace(
            meta=types.SimpleNamespace(name='bad"<x>'),
            key='a"b.css')

        class _Themes:
            def sorted_items(self):
                return [(0, theme)]

        fake_registry = types.SimpleNamespace(themes=_Themes())
        with mock.patch("siwx.plugins.registry", fake_registry):
            links = app_factory._plugin_theme_links()
        self.assertIn("/plugin-pages/", links)
        self.assertIn("bad%22%3Cx%3E", links)
        self.assertIn("a%22b.css", links)
        self.assertNotIn("<x>", links)


class TestStatusPidsTtl(_W2Base):

    def test_find_wechat_pids_cached_inside_8s_snapshot(self):
        from siwx import app_factory, server
        c = server.app.test_client()
        with app_factory._status_scan_lock:
            app_factory._status_scan_cache["ts"] = 0.0
            app_factory._status_scan_cache["value"] = None
        try:
            with mock.patch.object(app_factory, "find_wechat_pids",
                                   return_value=[4321]) as fp, \
                    mock.patch.object(app_factory, "find_wechat_data_dirs",
                                      return_value=[]), \
                    mock.patch.object(app_factory, "load_manual_data_dirs",
                                      return_value=[]), \
                    mock.patch.object(app_factory.keystore, "load",
                                      return_value={}):
                r1 = c.get("/api/status").get_json()
                r2 = c.get("/api/status").get_json()
            self.assertEqual(r1["pids"], [4321])
            self.assertTrue(r1["wechat_running"])
            self.assertEqual(r2["pids"], [4321])
            self.assertEqual(fp.call_count, 1, "TTL 内不得重复枚举进程")
            with app_factory._status_scan_lock:
                app_factory._status_scan_cache["ts"] = 0.0
            with mock.patch.object(app_factory, "find_wechat_pids",
                                   return_value=[]) as fp2, \
                    mock.patch.object(app_factory, "find_wechat_data_dirs",
                                      return_value=[]), \
                    mock.patch.object(app_factory, "load_manual_data_dirs",
                                      return_value=[]), \
                    mock.patch.object(app_factory.keystore, "load",
                                      return_value={}):
                r3 = c.get("/api/status").get_json()
            self.assertEqual(fp2.call_count, 1)
            self.assertEqual(r3["pids"], [])
        finally:
            app_factory._invalidate_status_scan()


class TestBackupCancelAndSanitize(_W2Base):

    def test_cancel_endpoints_for_backup_and_restore_slots(self):
        from siwx import api_backup, server
        c = server.app.test_client()
        api_backup.BACKUP_SLOT.try_acquire()
        r = c.post("/api/backup/cancel")
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.get_json()["cancelling"])
        self.assertTrue(api_backup.BACKUP_SLOT.cancel_event.is_set())
        api_backup.BACKUP_SLOT.finish()
        self.assertEqual(c.post("/api/backup/cancel").status_code, 409)

        api_backup.RESTORE_SLOT.try_acquire()
        r = c.post("/api/backup/restore/cancel")
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.get_json()["cancelling"])
        self.assertTrue(api_backup.RESTORE_SLOT.cancel_event.is_set())
        api_backup.RESTORE_SLOT.finish()
        self.assertEqual(
            c.post("/api/backup/restore/cancel").status_code, 409)

    def test_cooperative_cancel_runner_marks_cancelled_and_releases(self):
        from siwx import api_backup, server
        c = server.app.test_client()
        entered = threading.Event()

        def fake_run(password, **kw):
            entered.set()
            for _ in range(200):
                if api_backup.BACKUP_SLOT.cancel_event.is_set():
                    break
                time.sleep(0.01)
            kw["progress"](50, "半程")   # 取消后进度检查点应抛出
            return {"path": "unused.siwxpack", "size": 1, "files": 0,
                    "mode": "full", "stats": {}, "wal": []}

        with mock.patch("siwx.discover.find_wechat_pids", return_value=[]), \
                mock.patch("siwx.backup.run_backup", side_effect=fake_run):
            r = c.post("/api/backup/start", json={
                "mode": "full", "password": "long-enough-pw"})
            self.assertTrue(r.get_json().get("started"), r.get_json())
            self.assertTrue(entered.wait(3))
            rc = c.post("/api/backup/cancel")
            self.assertEqual(rc.status_code, 200)
            st = None
            for _ in range(200):
                st = c.get("/api/backup/status").get_json()
                if st["done"]:
                    break
                time.sleep(0.01)
        self.assertTrue(st["done"])
        self.assertTrue(st.get("cancelled"))
        self.assertFalse(st["ok"])
        self.assertIsNone(self.coord.current(), "任务结束后必须释放冲突域")

    def test_status_sanitizes_error_and_result_paths(self):
        from siwx import api_backup, server
        c = server.app.test_client()
        api_backup.BACKUP_SLOT.try_acquire()
        api_backup.BACKUP_SLOT.update(
            ok=False,
            error=r"失败 D:\Users\example\secret.siwxpack",
            result={"path": r"D:\Users\example\out\x.siwxpack",
                    "files": 2,
                    "nested": {"backup_dir": "/home/example/out"},
                    "wal": [r"C:\Users\example\w"]},
        )
        api_backup.BACKUP_SLOT.finish()
        raw = c.get("/api/backup/status").get_data(as_text=True)
        self.assertNotIn("example", raw)
        body = c.get("/api/backup/status").get_json()
        self.assertEqual(body["result"]["files"], 2)
        self.assertIn("<user>", body["result"]["path"])

        api_backup.RESTORE_SLOT.try_acquire()
        api_backup.RESTORE_SLOT.update(
            ok=False, error="/home/example/restore_fail",
            result={"shard": "/home/example/out/x.db"})
        api_backup.RESTORE_SLOT.finish()
        raw2 = c.get("/api/backup/restore/status").get_data(as_text=True)
        self.assertNotIn("example", raw2)


class TestUpdateCacheAndLegalThrottle(_W2Base):

    def test_update_check_short_ttl_cache(self):
        from siwx import api_update, server
        api_update._invalidate_update_check()
        c = server.app.test_client()
        try:
            with mock.patch.object(api_update, "has_update",
                                   return_value=(False, None, "1.0.0")) as hu, \
                    mock.patch.object(api_update, "is_frozen",
                                      return_value=False), \
                    mock.patch.object(api_update, "system_platform",
                                      return_value="windows"):
                r1 = c.get("/api/update/check")
                r2 = c.get("/api/update/check")
            self.assertEqual(r1.status_code, 200)
            self.assertEqual(r2.status_code, 200)
            self.assertEqual(hu.call_count, 1, "TTL 内只应检查一次")
            self.assertIn("no-store", r1.headers["Cache-Control"])
            with api_update._check_lock:
                api_update._check_cache["ts"] = 0.0
            with mock.patch.object(api_update, "has_update",
                                   return_value=(False, None, "1.0.0")) as hu2, \
                    mock.patch.object(api_update, "is_frozen",
                                      return_value=False), \
                    mock.patch.object(api_update, "system_platform",
                                      return_value="windows"):
                c.get("/api/update/check")
            self.assertEqual(hu2.call_count, 1)
        finally:
            api_update._invalidate_update_check()

    def test_legal_force_validation_and_throttle(self):
        from siwx import api_legal, legal, server
        saved_last = api_legal._force_state.get("last", 0.0)
        api_legal._force_state["last"] = -1e9
        c = server.app.test_client()
        try:
            with mock.patch.object(legal, "check",
                                   return_value={"local": "x", "remote": None,
                                                 "outdated": False, "error": ""}) as lc:
                r1 = c.get("/api/legal/check?force=1")
                r2 = c.get("/api/legal/check?force=1")
                r3 = c.get("/api/legal/check?force=abc")
        finally:
            api_legal._force_state["last"] = saved_last
        self.assertEqual(r1.status_code, 200)
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(r3.status_code, 400)
        forces = [call.kwargs.get("force") for call in lc.call_args_list]
        self.assertEqual(forces, [True, False], "连续 force 应节流回退缓存")


if __name__ == "__main__":
    unittest.main()
