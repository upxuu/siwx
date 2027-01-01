"""后台任务编排（与 Flask 解耦）—— 主任务槽、7 类任务处理器与定时增量同步。"""
from __future__ import annotations

import inspect
import logging
import os
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

from siwx import extract, keystore, logger as log
from siwx import paths as _paths
from siwx import validate
from siwx.discover import (
    find_account_conflicts, find_wechat_data_dirs, find_wechat_pids, wxid_of,
)
from siwx.logging_setup import flush_logs as _flush_logs
from siwx.sqlcipher import collect_db_files
from siwx.task_slot import (
    TASK_COORDINATOR, TaskCoordinator, TaskSlot, _new_jid, conflict_message,
)

_siwx_logger = logging.getLogger("siwx")

MAIN_SLOT = TaskSlot(
    {
        "running": False,
        "mode": None,
        "done": False,
        "ok": False,
        "logs": [],
        "report": None,
        "error": None,
        "export_dir": None,
        "progress": {"pct": 0, "msg": ""},
    },
    max_logs=1200,
    trim_batch=400,
)

# 兼容既有导出名
_lock = MAIN_SLOT.lock
_job = MAIN_SLOT.state
_cancel_event = MAIN_SLOT.cancel_event

_LOG_RING: list = []          # 环形日志缓冲（供日志页展示）
_LOG_RING_MAX = 2000

_JOB_SEQ = 0
_JOB_SEQ_LOCK = threading.Lock()

_JOB_FINISH_CALLBACKS: list = []


def register_job_finish_callback(fn) -> None:
    """注册任务结束回调（如失效 /api/status 账号扫描缓存），避免反向依赖 Web 层。"""
    if fn not in _JOB_FINISH_CALLBACKS:
        _JOB_FINISH_CALLBACKS.append(fn)


def get_ring_logs() -> list:
    with _lock:
        return list(_LOG_RING)


def _append_job_log(msg: str) -> None:
    """任务日志 + 环形缓冲各追加一条（任务槽日志复用 TaskSlot.append_log）。"""
    ts = int(time.time() * 1000)
    MAIN_SLOT.append_log([ts, msg])
    with _lock:
        _LOG_RING.append([ts, msg])
        if len(_LOG_RING) > _LOG_RING_MAX:
            del _LOG_RING[:len(_LOG_RING) - _LOG_RING_MAX]


def _next_job_id() -> str:
    """生成唯一任务号（与 TaskSlot 共用同一进程级递增序列）。"""
    return _new_jid()


# 任务模式 → 独占冲突域（export/convert/sns_export 只读导出产物，不占独占域）
_MODE_DOMAIN = {
    "keys": "decrypt",
    "decrypt": "decrypt",
    "auto": "decrypt",
    "sync": "sync",
}


def _mode_domain_owner(mode: str) -> str:
    return _JOB_MODE_LABELS.get(mode, mode or "任务")


def release_mode_domain(mode: str) -> None:
    """释放任务模式对应的独占冲突域（未占用时为无操作）。"""
    domain = _MODE_DOMAIN.get(mode)
    if domain:
        TASK_COORDINATOR.release(domain)


def abort_job_start(mode: str, error: str = "") -> None:
    """后台线程启动失败时回滚任务槽与冲突域，避免永久占用。"""
    MAIN_SLOT.finish(ok=False, error=error or "任务启动失败")
    release_mode_domain(mode)


def try_acquire_job(mode: str):
    """原子占用全局任务槽 + 独占冲突域，清零上一轮状态字段。

    成功返回 ``(jid, None)``；若已有任务运行/冲突域被占用返回
    ``(None, 占用方描述)``。
    """
    domain = _MODE_DOMAIN.get(mode)
    if domain:
        ok, owner = TASK_COORDINATOR.try_acquire(domain, _mode_domain_owner(mode))
        if not ok:
            return None, owner
    acquired, running_mode = MAIN_SLOT.try_acquire({"mode": mode})
    if not acquired:
        if domain:
            TASK_COORDINATOR.release(domain)
        return None, running_mode
    return str(MAIN_SLOT.state.get("jid") or _next_job_id()), None


_JOB_MODE_LABELS = {
    "keys": "密钥提取",
    "decrypt": "解密",
    "auto": "提取并解密",
    "sync": "增量同步",
    "export": "导出",
    "convert": "补生成",
    "sns_export": "朋友圈导出",
}


def _log(msg: str) -> None:
    """写入任务日志 + 全局环形缓冲 + 文件日志。"""
    _siwx_logger.info(msg)
    _flush_logs()
    _append_job_log(msg)


class _JobContext:
    """单个任务的入参（各 _job_<mode>() handler 的唯一入参）。"""

    __slots__ = ("mode", "db_dir", "out_dir", "use_cache", "workers",
                 "export_opts", "dirs", "t0")

    def __init__(self, mode, db_dir, out_dir, use_cache, workers, export_opts, t0):
        self.mode = mode
        self.db_dir = db_dir
        self.out_dir = out_dir
        self.use_cache = use_cache
        self.workers = workers
        self.export_opts = export_opts or {}
        self.dirs = []
        self.t0 = t0


def _emit_task_event(event: str, **ctx) -> None:
    """广播任务生命周期事件给插件监听器（start / done）。"""
    try:
        from siwx.plugins import registry
    except Exception as e:
        log.warn("plugin", f"插件系统注册表导入失败，任务事件不广播: {e}")
        return
    if not registry.task_listeners:
        return
    for _i, h in registry.task_listeners.sorted_items():
        plugin = h.meta.name if h.meta else (h.name or "?")
        try:
            h.fn(event, dict(ctx))
        except Exception as e:
            log.warn("plugin", f"{plugin}.task_listener({event}) 失败: {e}")


def _srv_attr(name: str, default):
    """兼容测试对 siwx.server 模块属性打桩（如 find_wechat_data_dirs / collect_db_files）。"""
    srv = sys.modules.get("siwx.server")
    return getattr(srv, name, default) if srv is not None else default


class _JobCancelled(Exception):
    """协作式取消信号（由外层检查点/进度回调抛出，任务边界转为 cancelled 报告）。"""


def _accepts_kwarg(fn, name: str) -> bool:
    """判断可调用对象是否接受指定关键字参数（含 **kwargs）。"""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    if name in sig.parameters:
        return True
    return any(p.kind == inspect.Parameter.VAR_KEYWORD
               for p in sig.parameters.values())


def _call_with_cancel(fn, *args, **kwargs):
    """透传 should_cancel（目标函数支持时），保持对旧签名的向后兼容。"""
    if "should_cancel" not in kwargs and _accepts_kwarg(fn, "should_cancel"):
        kwargs["should_cancel"] = _cancel_event.is_set
    return fn(*args, **kwargs)


def _discover_job_dirs(db_dir) -> list:
    """定位任务要处理的 (wxid, db_dir)：指定了 db_dir 就只处理它，否则全盘发现。"""
    find_dirs = _srv_attr("find_wechat_data_dirs", find_wechat_data_dirs)
    dirs = ([(wxid_of(db_dir), db_dir)] if db_dir else find_dirs())
    if not dirs:
        raise RuntimeError("未找到微信数据目录 — 请确认本机登录过微信")
    _log(f"[job] 发现 {len(dirs)} 个账号")
    for c in find_account_conflicts(dirs):
        _log(f"[job] ▲ 账号 {c['wxid']} 发现 {len(c['dirs'])} 个副本目录，"
             f"它们共用同一输出目录，解密会互相覆盖：")
        for i, d in enumerate(c["dirs"], 1):
            _log(f"[job]      {i}. {d}")
    return dirs


def _iter_accounts(ctx: "_JobContext", prefix: str = "job", dirs=None):
    """逐账号迭代；收到取消请求即记一条日志并停止（已完成账号的结果保留）。"""
    for wxid, db in (ctx.dirs if dirs is None else dirs):
        if _cancel_event.is_set():
            _log(f"[{prefix}] 已按用户请求取消：剩余账号跳过")
            return
        yield wxid, db


def _job_sns_export(ctx: "_JobContext") -> dict:
    """朋友圈导出：只依赖已解密产物（sns.db），不扫描微信数据目录。"""
    from siwx import sns_export
    data = ctx.export_opts
    account = data.get("account") or ""
    acc_dir = validate.account_dir(account)
    db = acc_dir / "sns" / "sns.db" if acc_dir else None
    if not db or not db.is_file():
        raise RuntimeError("该账号还没有朋友圈数据库，请先完成引导")
    fmt = data.get("format", "json")
    if fmt not in sns_export.FORMATS:
        raise RuntimeError(f"不支持的导出格式: {fmt}")
    users = data.get("usernames") or None
    if not users and data.get("username"):
        users = [data["username"]]
    if _cancel_event.is_set():
        _log("[sns] 已按用户请求取消（尚未开始导出）")
        return {"kind": "sns_export", "ok": False, "cancelled": True,
                "count": 0, "media": {}, "duration_ms": 0}
    _log(f"[sns] 账号={account} 格式={fmt} 媒体={bool(data.get('media'))} "
         f"图片={data.get('images', True)} 视频={data.get('videos', True)} "
         f"实况={data.get('livephotos', True)} "
         f"并发={data.get('concurrency') or sns_export.DEFAULT_CONCURRENCY}")
    if users:
        _log(f"[sns] 发布者筛选: {', '.join(map(str, users))}")
    if data.get("keyword"):
        _log(f"[sns] 关键词: {data['keyword']}")

    def _sns_progress(done, total, msg):
        if _cancel_event.is_set():
            raise _JobCancelled("朋友圈导出已取消")
        _log(f"[sns] {done}/{total} {msg}")

    call_kw = {
        "db_path": db, "account": account, "fmt": fmt,
        "usernames": users,
        "start": data.get("start"), "end": data.get("end"),
        "want_media": bool(data.get("media")),
        "want_images": bool(data.get("images", True)),
        "want_videos": bool(data.get("videos", True)),
        "want_livephotos": bool(data.get("livephotos", True)),
        "concurrency": data.get("concurrency") or sns_export.DEFAULT_CONCURRENCY,
        "cache_dir": acc_dir / "sns_media",
        "limit": data.get("limit"),
        "keyword": data.get("keyword"),
        "progress": _sns_progress,
    }
    if _accepts_kwarg(sns_export.run_sns_export, "should_cancel"):
        call_kw["should_cancel"] = _cancel_event.is_set
    try:
        res = sns_export.run_sns_export(**call_kw)
    except _JobCancelled:
        _log("[sns] 已按用户请求取消：已完成部分的产物保留")
        return {"kind": "sns_export", "ok": False, "cancelled": True,
                "count": 0, "media": {}, "duration_ms": 0}
    if not res.get("ok"):
        if res.get("cancelled"):
            _log("[sns] 已按用户请求取消：已完成部分的产物保留")
            return {"kind": "sns_export", **res, "cancelled": True}
        raise RuntimeError(res.get("error") or "朋友圈导出失败")
    m = res.get("media") or {}
    _log(f"[sns] 导出完成：{res['count']} 条动态，"
         f"媒体 {m.get('ok', 0)}/{m.get('total', 0)}（失败 {m.get('fail', 0)}），"
         f"耗时 {res.get('duration_ms', 0)}ms")
    if m.get("reasons"):
        _log(f"[sns] 媒体失败原因分布：{m['reasons']}")
    return {"kind": "sns_export", **res}


def _job_keys(ctx: "_JobContext") -> dict:
    dirs = ctx.dirs
    if _cancel_event.is_set():
        _log("[job] 已按用户请求取消（尚未开始收集）")
        return {"kind": "keys", "accounts": []}
    _log("[job] 步骤1/2: 收集数据库文件…")
    collect_fn = _srv_attr("collect_db_files", collect_db_files)
    entries_by_dir = {}
    for _w, db in dirs:
        if _cancel_event.is_set():
            _log("[job] 已按用户请求取消：剩余数据库收集跳过")
            break
        entries_by_dir[db] = collect_fn(db)
    total_dbs = sum(len(v) for v in entries_by_dir.values())
    _log(f"[job] 共 {total_dbs} 个数据库")
    if _cancel_event.is_set():
        _log("[job] 已按用户请求取消：跳过密钥提取")
        return {"kind": "keys", "accounts": []}
    _log("[job] 步骤2/2: 提取密钥…")
    preset_full = (extract._keystore_preset(entries_by_dir, _log)
                   if ctx.use_cache else None)
    if preset_full is not None:
        preset = preset_full
        _log("[job] 密钥缓存全覆盖，跳过内存扫描")
    else:
        _log("[job] 全局收割: 一次内存扫描联合验证…")
        gm, _ga = _call_with_cancel(extract.global_harvest, dirs,
                                    entries_by_dir, _log)
        store = keystore.load()
        preset = {**{s: r["key"] for s, r in store.items()}, **gm}
        _log(f"[job] 收割完成, 预置 {len(preset)} 个密钥")
    accounts = []
    for wxid, db in _iter_accounts(ctx):
        _log(f"[job] 提取账号 {wxid}…")
        accounts.append(_call_with_cancel(
            extract.extract_keys_for_dir,
            db, _log, preset=preset,
            entries=entries_by_dir.get(db), use_memory=False))
    total_ok = sum(a["verified"] for a in accounts)
    total_salts = sum(a["total_salts"] for a in accounts)
    _log(f"[job] 密钥提取完成: {total_ok}/{total_salts} 已验证")
    return {"kind": "keys", "accounts": accounts}


def _job_decrypt(ctx: "_JobContext") -> dict:
    """解密：把各账号数据库解密到输出目录（成功与缓存命中分别计数）。"""
    out_root = ctx.out_dir or str(_paths.out_root())
    _log(f"[job] 解密输出目录: {out_root}")
    accounts = []
    for wxid, db in _iter_accounts(ctx):
        _log(f"[job] 解密账号 {wxid}…")
        accounts.append({"wxid": wxid,
                         "decrypt": extract.decrypt_dir(
                             db, str(Path(out_root) / wxid), _log,
                             workers=ctx.workers, use_cache=ctx.use_cache,
                             should_cancel=_cancel_event.is_set)})
    total_ok = sum(a["decrypt"]["ok"] for a in accounts)
    total_cached = sum(a["decrypt"].get("cached", 0) for a in accounts)
    _log(f"[job] 解密完成: {total_ok} 成功, {total_cached} 缓存命中")
    return {"kind": "decrypt", "accounts": accounts}


def _job_auto(ctx: "_JobContext") -> dict:
    out_root = ctx.out_dir or str(_paths.out_root())
    _log(f"[job] 全自动: 输出目录={out_root}")
    if _cancel_event.is_set():
        _log("[job] 已按用户请求取消（尚未开始）")
        return {"kind": "auto", "accounts": [], "cancelled": True}
    accounts = []
    for wxid, db in _iter_accounts(ctx):
        _log(f"[job] 账号 {wxid}: 提取密钥…")
        rep = _call_with_cancel(extract.extract_keys_for_dir, db, _log)
        _log(f"[job] 账号 {wxid}: 密钥 {rep['verified']}/{rep['total_salts']}")
        dec = None
        if _cancel_event.is_set():
            _log(f"[job] 账号 {wxid}: 已按用户请求取消，跳过解密")
            accounts.append({**rep, "decrypt": None})
            continue
        if rep["verified"] > 0:
            _log(f"[job] 账号 {wxid}: 开始解密…")
            dec = extract.decrypt_dir(db, str(Path(out_root) / wxid), _log,
                                      workers=ctx.workers, use_cache=ctx.use_cache,
                                      should_cancel=_cancel_event.is_set)
            _log(f"[job] 账号 {wxid}: 解密完成 {dec['ok']} 成功")
        accounts.append({**rep, "decrypt": dec})
    report = {"kind": "auto", "accounts": accounts}
    warns = [w for a in accounts for w in (a.get("warnings") or [])]
    if warns:
        report["warnings"] = warns
        _log(f"[job] ▲ {len(warns)} 个库未解密（密钥部分命中），对应会话会缺失")
    _log("[job] 全自动完成")
    return report


def _job_sync(ctx: "_JobContext") -> dict:
    """增量同步：密钥缓存优先 → 收割缺失 → 只解密变更库。"""
    if _cancel_event.is_set():
        _log("[sync] 已按用户请求取消（尚未开始）")
        return {"kind": "sync", "message": "已按用户请求取消", "cancelled": True}
    find_dirs = _srv_attr("find_wechat_data_dirs", find_wechat_data_dirs)
    collect_fn = _srv_attr("collect_db_files", collect_db_files)
    dirs = find_dirs()
    if not dirs:
        raise RuntimeError("未找到微信数据目录")
    partial_warns = []
    for wxid, db in _iter_accounts(ctx, "sync", dirs):
        _log(f"[sync] 同步 {wxid}…")
        if _cancel_event.is_set():
            break
        entries = collect_fn(db)
        if _cancel_event.is_set():
            _log(f"[sync] {wxid}: 已按用户请求取消，跳过密钥提取")
            break
        rep = _call_with_cancel(extract.extract_keys_for_dir, db, _log,
                                entries=entries, use_memory=True)
        _log(f"[sync] {wxid}: 密钥 {rep['verified']}/{rep['total_salts']}")
        partial_warns.extend(rep.get("warnings") or [])
        if _cancel_event.is_set():
            _log(f"[sync] {wxid}: 已按用户请求取消，跳过解密")
            continue
        if rep["verified"] > 0:
            dec = extract.decrypt_dir(
                db, str(_paths.out_root() / wxid), _log,
                entries=entries, use_cache=True,
                workers=min(8, (os.cpu_count() or 4)),
                should_cancel=_cancel_event.is_set)
            _log(f"[sync] {wxid}: 解密 {dec['ok']} 成功 / "
                 f"缓存 {dec['cached']} / 新增 {dec['failed']}")
    report = {"kind": "sync", "message": "增量同步完成"}
    if partial_warns:
        report["warnings"] = partial_warns
        _log(f"[sync] ▲ {len(partial_warns)} 个库未解密（密钥部分命中），对应会话会缺失")
    return report


def _export_progress(pct, msg):
    MAIN_SLOT.set_progress({"pct": int(pct), "msg": str(msg or "")})
    _log(f"[export] {pct}% {msg or ''}")


def _job_export(ctx: "_JobContext") -> dict:
    """聊天导出：多会话批量导出到导出根目录，进度与取消经任务状态透出。"""
    from siwx import exporter
    data = ctx.export_opts
    acc_dir = validate.account_dir(data.get("account"))
    if acc_dir is None or not (acc_dir / "message").is_dir():
        raise RuntimeError("该账号还没有解密产物，请先完成引导")
    chats = data.get("chats") or []
    if not chats and data.get("chat"):
        chats = [{"chat": data.get("chat"), "display": data.get("display") or ""}]
    if not chats:
        raise RuntimeError("未选择要导出的会话")
    start = data.get("start")
    end = data.get("end")
    start_ts = int(datetime.strptime(start, "%Y-%m-%d").timestamp()) if start else None
    end_ts = int(datetime.strptime(end, "%Y-%m-%d").replace(
        hour=23, minute=59, second=59).timestamp()) if end else None
    _log(f"[export] 账号={data.get('account')} 会话数={len(chats)} 格式={data.get('format', 'json')}")
    _log(f"[export] 消息={data.get('messages', True)} 图片={data.get('media', False)} "
         f"语音={data.get('voice', False)} 头像={data.get('avatars', False)} "
         f"打包={data.get('pack', 'folder')}")
    if start_ts:
        _log(f"[export] 时间范围: {start} ~ {end or '现在'}")
    res = exporter.run_export_multi(
        acc_dir, data.get("account"), chats,
        fmt=data.get("format", "json"),
        start_ts=start_ts, end_ts=end_ts,
        want_messages=data.get("messages", True),
        want_media=data.get("media", False),
        want_voice=data.get("voice", False),
        want_avatars=data.get("avatars", False),
        export_root=_paths.exports_root(),
        pack=data.get("pack", "folder"),
        template=data.get("template"),
        progress=_export_progress,
        should_cancel=_cancel_event.is_set)
    if res.get("cancelled"):
        _log(f"[export] 已按用户请求取消：完成 {res.get('ok_count', 0)} 个会话，"
             f"已完成部分的产物保留在 {res.get('total_dir', '')}")
    else:
        _log(f"[export] 全部完成：{res.get('ok_count', 0)}/{len(chats)} 个会话，"
             f"消息 {res.get('message_count', 0)}，媒体 {res.get('media_count', 0)}，"
             f"耗时 {res.get('duration_ms', 0)}ms")
    return {"kind": "export", **res}


def _convert_progress(done, total, msg):
    pct = int(done * 100 / total) if total else 0
    MAIN_SLOT.set_progress({"pct": pct, "msg": str(msg or "")})
    _log(f"[convert] {done}/{total} {msg or ''}")


def _job_convert(ctx: "_JobContext") -> dict:
    from siwx import json_export_convert
    data = ctx.export_opts
    d = str(data.get("dir") or "")
    if not d or not validate.within(d, _paths.exports_root()):
        raise RuntimeError("convert 目录无效（必须位于导出根目录内）")
    root = Path(d)
    if not root.is_dir():
        raise RuntimeError(f"导出目录不存在: {d}")
    formats = [str(f).strip().lower()
               for f in (data.get("formats") or ["md", "html"])]
    formats = [f for f in formats if f in ("md", "html")]
    if not formats:
        raise RuntimeError("formats 里没有受支持的格式（md/html）")
    _log(f"[convert] 目录={root.name} 格式={','.join(formats)} "
         f"overwrite={bool(data.get('overwrite'))}")
    try:
        stats = json_export_convert.convert_dir_report(
            root, formats,
            template=data.get("template"),
            overwrite=bool(data.get("overwrite")),
            log=_log, progress=_convert_progress,
            should_cancel=_cancel_event.is_set)
    except Exception as e:
        try:
            e.export_dir = d
        except Exception:
            pass  # export_dir 附加失败不覆盖主异常
        raise
    if stats.get("cancelled"):
        _log("[convert] 已按用户请求取消：已完成会话的产物保留")
    return {"kind": "convert", "dir": d, "formats": formats, **stats}


_JOB_HANDLERS = {
    "sns_export": _job_sns_export,
    "keys": _job_keys,
    "decrypt": _job_decrypt,
    "auto": _job_auto,
    "sync": _job_sync,
    "export": _job_export,
    "convert": _job_convert,
}

_PARTIAL_RESULT_MODES = frozenset(_JOB_HANDLERS) - {"sns_export"}


def _run_job(mode: str, db_dir=None, out_dir=None, no_cache=False, workers=None,
             export_opts=None, jid: str = "") -> None:
    """任务执行器：登记任务 → 按 mode 分发到 _job_<mode>() → 收尾。"""
    ctx = _JobContext(mode, db_dir, out_dir, not no_cache, workers, export_opts,
                      time.time())
    jid = jid or _next_job_id()
    MAIN_SLOT.update(jid=jid)
    log.set_job_id(jid)
    _log(f"[{jid}] 模式={mode}, 指定目录={db_dir or '无'}, 缓存={ctx.use_cache}, "
         f"进程数={workers or '默认'}")
    _emit_task_event("start", mode=mode, db_dir=db_dir, out_dir=out_dir,
                     no_cache=no_cache, workers=workers)
    try:
        handler = _JOB_HANDLERS.get(mode)
        if handler is None:
            raise RuntimeError(f"未知模式: {mode}")
        ctx.dirs = [] if mode == "sns_export" else _discover_job_dirs(ctx.db_dir)
        report = handler(ctx)

        if (mode in _PARTIAL_RESULT_MODES and _cancel_event.is_set()
                and isinstance(report, dict) and not report.get("cancelled")):
            report = dict(report, cancelled=True)
            _log("[job] 任务已取消（已完成部分保留）")

        MAIN_SLOT.update(ok=True, report=report)
        _emit_task_event("done", mode=mode, ok=True, report=report,
                         duration_ms=int((time.time() - ctx.t0) * 1000))
    except Exception as e:
        _siwx_logger.exception("任务执行失败: %s", e)
        _flush_logs()
        fields = {"ok": False, "error": f"{type(e).__name__}: {e}"}
        _export_dir = getattr(e, "export_dir", None)
        if _export_dir:
            fields["export_dir"] = str(_export_dir)
        MAIN_SLOT.update(**fields)
        _append_job_log(f"[错误] {e}")
        _emit_task_event("done", mode=mode, ok=False, error=str(e),
                         duration_ms=int((time.time() - ctx.t0) * 1000))
    finally:
        MAIN_SLOT.finish()
        release_mode_domain(mode)
        for cb in _JOB_FINISH_CALLBACKS:
            try:
                cb()
            except Exception:
                pass  # 收尾回调失败不影响释放任务槽
        log.detailed("server", f"[{jid}] job 状态: running=False mode={mode} done=True")
        log.set_job_id("")


_AUTO_SYNC_STARTED = False


def start_auto_sync_scheduler() -> None:
    """设置页可开启的后台增量同步：微信在线且到达间隔时执行 sync。"""
    global _AUTO_SYNC_STARTED
    if _AUTO_SYNC_STARTED:
        return
    _AUTO_SYNC_STARTED = True

    from siwx.api_settings import load_auto_sync, mark_auto_sync_result

    def _loop():
        while True:
            time.sleep(30)
            try:
                cfg = load_auto_sync()
                if not cfg.get("enabled"):
                    continue
                last = int(cfg.get("last_run") or 0)
                interval = max(1, int(cfg.get("interval_minutes") or 30)) * 60
                if last and time.time() - last < interval:
                    continue
                if not find_wechat_pids():
                    continue
                jid, _ = try_acquire_job("sync")
                if jid is None:
                    log.warn("server", "auto-sync 跳过本轮: 已有任务在运行")
                    continue
                log.detailed("server", f"[{jid}] job 状态: running=True "
                                       f"mode=sync done=False (auto-sync)")
                _log(f"[{jid}] [auto-sync] 微信在线，开始定时增量同步"
                     f"（间隔 {interval // 60} 分钟）")

                def _worker():
                    _run_job("sync", jid=jid)
                    with _lock:
                        ok = bool(_job.get("ok"))
                    mark_auto_sync_result(ok, "增量同步完成" if ok else "增量同步失败")

                threading.Thread(target=_worker, daemon=True).start()
            except Exception as e:
                mark_auto_sync_result(False, str(e))
                _siwx_logger.exception("auto-sync 调度失败: %s", e)
                _flush_logs()

    threading.Thread(target=_loop, name="siwx-auto-sync", daemon=True).start()
