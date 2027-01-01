"""加密备份 API —— .siwxpack 导出任务（独立任务槽 + 两段式杀进程确认）。

流程契约（与前端配套）：
  1. 前端 POST /start（不带 allowKill）；
  2. 若微信在运行 → 返回 {"needKill": true, "pids": [...]}，任务不启动；
  3. 前端弹确认框，用户允许后带 allowKill=true 重发 → 启动任务；
  4. 任务内部 stop_wechat 的 confirm_kill 只放行「用户确认过的那批 pid」——
     期间微信若重启出新进程，拒绝执行（防 TOCTOU 绕过确认）。

密码只经请求体进内存，绝不进日志/任务状态。
"""
import threading
import time
from datetime import datetime
from pathlib import Path

from flask import Blueprint, jsonify, request

from siwx import env_info
from siwx import logger as _log
from siwx import paths as _paths
from siwx.task_slot import TASK_COORDINATOR, TaskSlot, conflict_message

bp = Blueprint("backup_api", __name__, url_prefix="/api/backup")


def _json_dict():
    """解析 JSON 请求体；顶层非 dict 返回 400 错误响应。"""
    data = request.get_json(silent=True)
    if data is None:
        return {}, None
    if not isinstance(data, dict):
        return None, (jsonify({"error": "请求体必须是 JSON 对象"}), 400)
    return data, None


def _sanitize_status(snap: dict) -> dict:
    """状态快照脱敏：error 过完整脱敏，result 中绝对路径剥离用户名段。"""
    out = dict(snap)
    err = out.get("error")
    if isinstance(err, str) and err:
        out["error"] = _log.desensitize_msg(env_info.mask_path(err))
    if out.get("result") is not None:
        out["result"] = _sanitize_value(out["result"])
    return out


def _sanitize_value(value):
    if isinstance(value, dict):
        return {k: _sanitize_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_sanitize_value(v) for v in value]
    if isinstance(value, str) and value:
        return env_info.mask_path(value)
    return value


class _BackupCancelled(Exception):
    """协作式取消（由进度检查点抛出，任务边界转为 cancelled 状态）。"""


class _RestoreCancelled(Exception):
    """协作式取消（恢复任务）。"""

BACKUP_SLOT = TaskSlot(
    {"running": False, "done": False, "ok": False, "progress": 0, "msg": "",
     "logs": [], "result": None, "error": None},
    max_logs=400,
    trim_batch=150,
)
_lock = BACKUP_SLOT.lock
_job = BACKUP_SLOT.state

_TS_FORMATS = ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d")

# 杀微信确认快照：首次 needKill 时在服务端保存该批 pids（短时有效），
# 带 allowKill 重发时要求当前 pids ⊆ 快照——期间微信重启/多出新进程必须
# 重新确认。兼容前端可选回传 confirmed_pids。
KILL_SNAPSHOT_TTL = 120.0
_kill_snapshots = {"backup": None, "restore": None}
_kill_snapshot_lock = threading.Lock()


def _snapshot_save(kind: str, pids) -> None:
    with _kill_snapshot_lock:
        _kill_snapshots[kind] = {
            "pids": sorted({int(p) for p in pids}),
            "ts": time.monotonic(),
        }


def _snapshot_clear(kind: str) -> None:
    with _kill_snapshot_lock:
        _kill_snapshots[kind] = None


def _snapshot_pids(kind: str):
    """取有效快照 pids 集合；过期/不存在返回 None。"""
    with _kill_snapshot_lock:
        snap = _kill_snapshots.get(kind)
        if not snap:
            return None
        if time.monotonic() - float(snap.get("ts", 0.0)) > KILL_SNAPSHOT_TTL:
            _kill_snapshots[kind] = None
            return None
        return set(snap.get("pids") or [])


def _parse_confirmed_pids(data):
    """返回 (是否出现, 校验后的集合或 None)。格式非法视为未授权。"""
    if "confirmed_pids" not in data or data.get("confirmed_pids") is None:
        return False, None
    raw = data.get("confirmed_pids")
    if not isinstance(raw, list):
        return True, None
    out = set()
    for x in raw:
        if isinstance(x, bool) or not isinstance(x, int):
            return True, None
        out.add(int(x))
    return True, out


def _approve_kill(data, current_pids, kind: str) -> bool:
    """严格 allowKill is True（拒绝 "false"/1 等非 bool）+ 快照校验。

    - 当前无微信进程：无需杀，直接放行；
    - allowKill 必须字面量 True；
    - 有效快照存在：current ⊆ 快照，且若带 confirmed_pids 还须 ⊆ confirmed；
    - 快照过期/缺失：仅当带合法 confirmed_pids 且 current ⊆ confirmed 才放行。
    """
    if data.get("allowKill") is not True:
        return False
    cur = {int(p) for p in current_pids}
    if not cur:
        return True
    has_conf, confirmed = _parse_confirmed_pids(data)
    if has_conf and confirmed is None:
        return False
    snap = _snapshot_pids(kind)
    if snap is not None:
        if not cur <= snap:
            return False
        if confirmed is not None and not cur <= confirmed:
            return False
        return True
    if confirmed is not None:
        return cur <= confirmed
    return False


def _parse_chats(raw):
    """chats 解析：None=全部会话；[] 或格式非法 → 错误（不再静默变全选）。"""
    if raw is None:
        return None, None
    if (not isinstance(raw, list) or not raw
            or not all(isinstance(c, str) and c for c in raw)):
        return None, "chats 需为非空 username 字符串数组"
    return raw, None


def _parse_ts(v):
    if not v:
        return None
    for fmt in _TS_FORMATS:
        try:
            return int(datetime.strptime(str(v), fmt).timestamp())
        except ValueError:
            continue
    raise ValueError(f"时间格式非法（应为 YYYY-MM-DD[ HH:MM[:SS]]）: {v}")


@bp.get("/wechat")
def wechat_state():
    """微信进程 + 各账号密钥覆盖预检（备份页提示行用）。"""
    from siwx import keystore
    from siwx.discover import find_wechat_data_dirs, find_wechat_pids
    from siwx.sqlcipher import collect_db_files
    pids = find_wechat_pids()
    store = keystore.load()
    accounts = []
    for wxid, db in find_wechat_data_dirs():
        try:
            entries = collect_db_files(db)
        except Exception:
            continue
        covered = sum(1 for e in entries if e.salt_hex in store)
        accounts.append({"wxid": wxid, "dbs": len(entries), "keys": covered})
    return jsonify({"running": bool(pids), "pids": pids, "accounts": accounts})


@bp.get("/list")
def list_packs():
    """exports/ 下的 .siwxpack 清单（新→旧，最多 50 个）。"""
    root = _paths.exports_root()
    packs = []
    if root.is_dir():
        for p in root.glob("*.siwxpack"):
            try:
                st = p.stat()
            except OSError:
                continue
            packs.append({"name": p.name, "path": str(p), "size": st.st_size,
                          "mtime": int(st.st_mtime)})
    packs.sort(key=lambda x: x["mtime"], reverse=True)
    return jsonify({"packs": packs[:50]})


@bp.post("/peek")
def peek():
    """免密码读包明文头（格式版本 + KDF 参数）。只允许 exports/ 内的文件。"""
    from siwx.pack import PackError, peek_pack
    data, err_resp = _json_dict()
    if err_resp is not None:
        return err_resp
    raw = Path(str(data.get("path", "")))
    root = _paths.exports_root().resolve()
    target = (root / raw).resolve() if not raw.is_absolute() else raw.resolve()
    if not target.is_relative_to(root) or not target.is_file():
        return jsonify({"error": "文件不存在"}), 404
    try:
        return jsonify({"info": peek_pack(target)})
    except PackError as e:
        return jsonify({"error": str(e)}), 400


@bp.post("/start")
def start():
    from siwx import backup as _backup
    from siwx.discover import find_wechat_pids

    data, err_resp = _json_dict()
    if err_resp is not None:
        return err_resp
    password = data.get("password")
    if not isinstance(password, str) or len(password) < 8:
        return jsonify({"error": "备份密码至少 8 位"}), 400
    mode = data.get("mode")
    if not mode:
        mode = ("selective" if (data.get("chats") or data.get("types")
                                or data.get("start") or data.get("end"))
                else "full")
    if mode not in ("full", "selective"):
        return jsonify({"error": f"未知模式: {mode}"}), 400
    chats, chats_err = _parse_chats(data.get("chats"))
    if chats_err:
        return jsonify({"error": chats_err}), 400
    types = None
    if data.get("types"):
        try:
            types = sorted({int(t) for t in data["types"]})
        except (TypeError, ValueError):
            return jsonify({"error": "types 需为整数数组"}), 400
    try:
        start_ts = _parse_ts(data.get("start"))
        end_ts = _parse_ts(data.get("end"))
    except ValueError as e:
        return jsonify({"error": str(e)}), 400

    # 两段式杀进程确认：未带 allowKill=True 且微信在跑 → 只报状态，不动手
    pids = [int(p) for p in find_wechat_pids()]
    if pids:
        if not _approve_kill(data, pids, "backup"):
            _snapshot_save("backup", pids)
            return jsonify({"needKill": True, "pids": pids})
        _snapshot_clear("backup")
    else:
        _snapshot_clear("backup")

    acquired, busy = TASK_COORDINATOR.try_acquire("backup", "加密备份")
    if not acquired:
        return jsonify({"error": conflict_message(busy), "busy": busy}), 409
    acquired, _ = BACKUP_SLOT.try_acquire()
    if not acquired:
        TASK_COORDINATOR.release("backup")
        return jsonify({"error": "已有备份任务在运行"}), 409
    authorized_pids = set(pids)

    def confirm_kill(pids_now):
        # 用户确认的是授权快照里的那批 pid；期间新起的进程不算数，必须重新确认
        if set(int(p) for p in pids_now) <= authorized_pids:
            return True
        raise _backup.BackupAborted("微信进程列表已变化，请重新开始并确认")

    def jlog(msg):
        BACKUP_SLOT.append_log(f"{datetime.now():%H:%M:%S} {msg}")

    def progress(pct, msg):
        if BACKUP_SLOT.cancel_event.is_set():
            raise _BackupCancelled("已按用户请求取消")
        BACKUP_SLOT.set_progress(int(pct), str(msg))

    def runner():
        try:
            if BACKUP_SLOT.cancel_event.is_set():
                raise _BackupCancelled("已按用户请求取消")
            rep = _backup.run_backup(
                password, mode=mode, chats=chats, types=types,
                start=start_ts, end=end_ts,
                account=data.get("account") or None,
                confirm_kill=confirm_kill, log=jlog, progress=progress)
            BACKUP_SLOT.update(ok=True, cancelled=False, result={
                "path": rep["path"], "size": rep["size"],
                "files": rep["files"], "mode": rep["mode"],
                "stats": rep.get("stats") or {},
                "wal": rep.get("wal") or [],
            })
            jlog("备份完成")
        except _BackupCancelled:
            BACKUP_SLOT.update(ok=False, error="已按用户请求取消",
                               cancelled=True, result={"cancelled": True})
            jlog("备份已取消（已完成部分保留）")
        except Exception as e:  # noqa: BLE001 — 任务边界：完整类型名进状态
            err = f"{type(e).__name__}: {e}"
            BACKUP_SLOT.update(ok=False, error=err)
            jlog(f"备份失败: {err}")
            _log.warn("backup", f"备份任务失败: {err}")
        finally:
            BACKUP_SLOT.finish()
            TASK_COORDINATOR.release("backup")

    try:
        threading.Thread(target=runner, daemon=True).start()
    except Exception as e:  # noqa: BLE001 — 线程起不来也必须释放任务槽，防死锁
        err = f"{type(e).__name__}: {e}"
        _log.warn("backup", f"备份任务启动失败: {err}")
        BACKUP_SLOT.update(ok=False, error=err)
        BACKUP_SLOT.finish()
        TASK_COORDINATOR.release("backup")
        return jsonify({"error": f"启动任务失败: {err}"}), 500
    return jsonify({"started": True, "mode": mode})


@bp.post("/cancel")
def cancel():
    """协作式取消加密备份（当前步骤收尾后停止，已完成部分保留）。"""
    accepted, _reason, _mode = BACKUP_SLOT.request_cancel()
    if not accepted:
        return jsonify({"cancelling": False, "error": "当前没有运行中的备份"}), 409
    BACKUP_SLOT.append_log(f"{datetime.now():%H:%M:%S} "
                           "收到取消请求——等待当前步骤收尾后停止（已完成部分保留）")
    return jsonify({"cancelling": True})


@bp.get("/status")
def status():
    """任务状态（前端轮询）：progress/msg/logs/result。

    P2-8：logs 出口统一过 desensitize_msg（与 /api/logs 同口径）；
    error/result 中的绝对路径剥离用户名段后再下发。"""
    return jsonify(_sanitize_status(BACKUP_SLOT.snapshot(_log.desensitize_msg)))


# ── 恢复：analyze（解包暂存 + 只读 diff）→ apply（独立任务槽）────

RESTORE_SLOT = TaskSlot(
    {"running": False, "done": False, "ok": False, "progress": 0,
     "msg": "", "logs": [], "result": None, "error": None},
    max_logs=400,
    trim_batch=150,
)
_restore_lock = RESTORE_SLOT.lock
_restore_job = RESTORE_SLOT.state


def _pack_path_in_exports(raw: str) -> Path:
    p = Path(raw or "")
    root = _paths.exports_root().resolve()
    target = (root / p).resolve() if not p.is_absolute() else p.resolve()
    if not target.is_relative_to(root) or not target.is_file():
        raise FileNotFoundError("备份包不存在（仅支持 exports/ 内的 .siwxpack）")
    return target


@bp.post("/restore/analyze")
def restore_analyze():
    """阶段 1+2：验密码解包到暂存目录 + 只读 diff 报告（不写任何库）。

    target: cache（默认，对 SIWX 缓存库）| wechat（对微信源库，要求微信退出）。
    """
    from siwx import restore as _restore
    data, err_resp = _json_dict()
    if err_resp is not None:
        return err_resp
    password = data.get("password")
    if not isinstance(password, str) or not password:
        return jsonify({"error": "请输入备份密码"}), 400
    target = data.get("target") or "cache"
    if target not in ("cache", "wechat"):
        return jsonify({"error": f"未知恢复目标: {target}"}), 400
    try:
        target_path = _pack_path_in_exports(data.get("path", ""))
    except FileNotFoundError as e:
        return jsonify({"error": str(e)}), 404
    domain = "restore-wechat" if target == "wechat" else "backup"
    owner = "恢复分析（微信源库）" if target == "wechat" else "恢复分析（缓存库）"
    acquired, busy = TASK_COORDINATOR.try_acquire(domain, owner)
    if not acquired:
        return jsonify({"error": conflict_message(busy), "busy": busy}), 409
    try:
        try:
            stage = _restore.stage_pack(target_path, password)
            if target == "wechat":
                report = _restore.analyze_wechat(stage)
            else:
                report = _restore.analyze(stage)
        except Exception as e:  # noqa: BLE001 — 密码错/包损坏/微信未退出统一回前端
            return jsonify({"error": f"{type(e).__name__}: {e}"}), 400
        return jsonify(report)
    finally:
        TASK_COORDINATOR.release(domain)


@bp.post("/restore/apply")
def restore_apply():
    """阶段 3：把暂存的包写入目标。

    target=cache：合入缓存库（不碰微信）。
    target=wechat：合并进微信源库——两段式确认（微信在跑时返回 needKill，
    用户允许后带 allowKill 重发，后端负责优雅终止微信再执行）；
    chats: username 数组（None=全部）。
    """
    from siwx import restore as _restore
    from siwx.discover import find_wechat_pids
    data, err_resp = _json_dict()
    if err_resp is not None:
        return err_resp
    stage_id = data.get("stage_id")
    if not stage_id:
        return jsonify({"error": "缺少 stage_id（先执行分析）"}), 400
    target = data.get("target") or "cache"
    if target not in ("cache", "wechat"):
        return jsonify({"error": f"未知恢复目标: {target}"}), 400
    chats, chats_err = _parse_chats(data.get("chats"))
    if chats_err:
        return jsonify({"error": chats_err}), 400

    authorized_pids = []
    if target == "wechat":
        pids = [int(p) for p in find_wechat_pids()]
        if pids:
            if not _approve_kill(data, pids, "restore"):
                _snapshot_save("restore", pids)
                return jsonify({"needKill": True, "pids": pids})
            _snapshot_clear("restore")
            authorized_pids = pids
        else:
            _snapshot_clear("restore")

    try:
        stage = _restore.load_stage(stage_id)
    except _restore.RestoreError as e:
        return jsonify({"error": str(e)}), 404
    domain = "restore-wechat" if target == "wechat" else "backup"
    owner = "恢复到微信源库" if target == "wechat" else "恢复缓存库"
    acquired, busy = TASK_COORDINATOR.try_acquire(domain, owner)
    if not acquired:
        return jsonify({"error": conflict_message(busy), "busy": busy}), 409
    acquired, _ = RESTORE_SLOT.try_acquire()
    if not acquired:
        TASK_COORDINATOR.release(domain)
        return jsonify({"error": "已有恢复任务在运行"}), 409

    def jlog(msg):
        RESTORE_SLOT.append_log(f"{datetime.now():%H:%M:%S} {msg}")

    def progress(pct, msg):
        if RESTORE_SLOT.cancel_event.is_set():
            raise _RestoreCancelled("已按用户请求取消")
        RESTORE_SLOT.set_progress(int(pct), str(msg))

    def runner():
        import shutil as _shutil
        try:
            if RESTORE_SLOT.cancel_event.is_set():
                raise _RestoreCancelled("已按用户请求取消")
            if target == "wechat":
                # 用户已通过两段式确认；用 backup.stop_wechat 统一处理
                # 优雅退出 → 超时强杀、身份复核（防 PID 复用）、taskkill
                # 超时、非 Windows 只走 os.kill，结束前确认无残留进程。
                from siwx import backup as _backup
                allowed = set(int(p) for p in authorized_pids)

                def _confirm(pids_now):
                    if (not allowed
                            or not set(int(p) for p in pids_now) <= allowed):
                        raise _backup.BackupAborted(
                            "微信进程列表已变化，请重新开始并确认")
                    return True

                jlog("终止微信进程（如仍在运行）…")
                _backup.stop_wechat(_confirm, log=jlog)
                if RESTORE_SLOT.cancel_event.is_set():
                    raise _RestoreCancelled("已按用户请求取消")
                result = _restore.apply_wechat(stage, chats=chats,
                                               log=jlog, progress=progress)
            else:
                result = _restore.apply(stage, log=jlog, progress=progress)
            RESTORE_SLOT.update(ok=True, cancelled=False, result=result)
            jlog("恢复完成")
            _shutil.rmtree(stage["dir"], ignore_errors=True)  # 成功后清暂存
        except _RestoreCancelled:
            RESTORE_SLOT.update(ok=False, error="已按用户请求取消",
                                cancelled=True, result={"cancelled": True})
            jlog("恢复已取消（暂存保留，可重试）")
        except Exception as e:  # noqa: BLE001
            err = f"{type(e).__name__}: {e}"
            RESTORE_SLOT.update(ok=False, error=err)
            jlog(f"恢复失败: {err}（暂存保留，可重试）")
            _log.warn("restore", f"恢复任务失败: {err}")
        finally:
            RESTORE_SLOT.finish()
            TASK_COORDINATOR.release(domain)

    try:
        threading.Thread(target=runner, daemon=True).start()
    except Exception as e:  # noqa: BLE001 — 线程起不来也必须释放任务槽，防死锁
        err = f"{type(e).__name__}: {e}"
        _log.warn("restore", f"恢复任务启动失败: {err}")
        RESTORE_SLOT.update(ok=False, error=err)
        RESTORE_SLOT.finish()
        TASK_COORDINATOR.release(domain)
        return jsonify({"error": f"启动任务失败: {err}"}), 500
    return jsonify({"started": True, "target": target})


@bp.post("/restore/cancel")
def restore_cancel():
    """协作式取消恢复任务（下一阶段边界停止，暂存保留可重试）。"""
    accepted, _reason, _mode = RESTORE_SLOT.request_cancel()
    if not accepted:
        return jsonify({"cancelling": False, "error": "当前没有运行中的恢复任务"}), 409
    RESTORE_SLOT.append_log(f"{datetime.now():%H:%M:%S} "
                            "收到取消请求——等待当前步骤收尾后停止")
    return jsonify({"cancelling": True})


@bp.get("/restore/status")
def restore_status():
    """P2-8：logs 出口脱敏，口径同 /status 与 /api/logs；路径剥离用户名段。"""
    return jsonify(_sanitize_status(RESTORE_SLOT.snapshot(_log.desensitize_msg)))
