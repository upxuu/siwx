"""全量媒体备份蓝图（media_backup.py，设置页入口，统一 TaskSlot 锁保护）。"""
from __future__ import annotations

import os
import sys
import threading
from pathlib import Path

from flask import Blueprint, jsonify, request

from siwx import logger as log
from siwx import media, validate
from siwx.task_slot import TASK_COORDINATOR, TaskSlot, conflict_message

bp = Blueprint("media_backup_api", __name__, url_prefix="/api/media/backup")

BACKUP_SLOT = TaskSlot(
    {
        "running": False,
        "done": False,
        "ok": False,
        "account": None,
        "out_dir": None,
        "logs": [],
        "report": None,
        "error": None,
    },
    max_logs=300,
    trim_batch=100,
)

# 兼容别名
_backup_lock = BACKUP_SLOT.lock
_backup_cancel = BACKUP_SLOT.cancel_event
_backup_job = BACKUP_SLOT.state


def _run_media_backup(account: str, out_dir, jlog):
    from siwx import media_backup
    try:
        report = media_backup.backup_all(account, out_dir, log=jlog,
                                         should_cancel=_backup_cancel.is_set)
        ok = bool(report.get("ok", True))
        err = (None if ok else (report.get("error") or "备份失败（原因未知）"))
        BACKUP_SLOT.update(report=report, ok=ok, error=err)
        if not ok:
            jlog(f"备份失败: {err}")
        elif report.get("cancelled"):
            jlog("备份已取消（已完成部分保留）")
        else:
            jlog("备份完成")
    except Exception as e:
        err = f"{type(e).__name__}: {e}"
        BACKUP_SLOT.update(ok=False, error=err)
        jlog(f"备份失败: {err}")
    finally:
        BACKUP_SLOT.finish()
        TASK_COORDINATOR.release("media-backup")
        try:
            media.invalidate_backup_index(Path(out_dir) / "images")
        except Exception:
            pass  # 索引失效失败不影响任务收尾


@bp.post("/start")
def api_media_backup_start():
    """对指定账号做文件级全量媒体备份（删除微信本地数据前的保全手段）。"""
    data = request.get_json(silent=True)
    if data is None:
        data = {}
    elif not isinstance(data, dict):
        return jsonify({"error": "请求体必须是 JSON 对象"}), 400
    account = data.get("account") or ""
    account = account.strip() if isinstance(account, str) else ""
    if not account:
        return jsonify({"error": "参数缺失: account"}), 400
    acc_dir = validate.account_dir(account, must_exist=True)
    if acc_dir is None:
        return jsonify({"error": "账号不存在或未解密"}), 404
    out_dir = Path(acc_dir) / "media_backup"
    acquired, busy = TASK_COORDINATOR.try_acquire("media-backup", "全量媒体备份")
    if not acquired:
        return jsonify({"error": conflict_message(busy), "busy": busy}), 409
    acquired, _ = BACKUP_SLOT.try_acquire(
        {"account": account, "out_dir": str(out_dir)})
    if not acquired:
        TASK_COORDINATOR.release("media-backup")
        return jsonify({"error": "已有备份在运行"}), 409

    def jlog(msg):
        BACKUP_SLOT.append_log(str(msg))

    try:
        threading.Thread(target=_run_media_backup, args=(account, out_dir, jlog),
                         daemon=True).start()
    except Exception as e:
        err = f"{type(e).__name__}: {e}"
        BACKUP_SLOT.update(ok=False, error=err)
        BACKUP_SLOT.finish()
        TASK_COORDINATOR.release("media-backup")
        return jsonify({"error": f"启动任务失败: {err}"}), 500
    return jsonify({"started": True, "out_dir": str(out_dir)})


@bp.post("/cancel")
def api_media_backup_cancel():
    """协作式取消全量媒体备份（逐文件检查点，已完成文件保留）。"""
    accepted, _reason, _mode = BACKUP_SLOT.request_cancel()
    if not accepted:
        return jsonify({"cancelling": False, "error": "当前没有运行中的备份"}), 409
    BACKUP_SLOT.append_log("收到取消请求——当前文件处理完后停止（已完成部分保留）")
    return jsonify({"cancelling": True})


@bp.get("/status")
def api_media_backup_status():
    """返回全量媒体备份任务状态（供前端轮询，logs 出口统一脱敏）。"""
    return jsonify(BACKUP_SLOT.snapshot(log.desensitize_msg))


@bp.post("/open")
def api_media_backup_open():
    """在资源管理器中打开最近一次备份的输出目录。"""
    with _backup_lock:
        out_dir = _backup_job["out_dir"]
    if not out_dir or not Path(out_dir).is_dir():
        return jsonify({"error": "备份目录不存在（先完成一次备份）"}), 404
    import subprocess
    if os.name == "nt":
        os.startfile(out_dir)                                   # noqa: S606
    elif sys.platform == "darwin":
        subprocess.Popen(["open", out_dir])
    else:
        subprocess.Popen(["xdg-open", out_dir])
    return jsonify({"opened": True})
