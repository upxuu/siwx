"""统一任务槽（TaskSlot）—— 互斥锁、环形日志裁剪、脱敏快照、增量游标与协作式取消。

另提供进程级 TaskCoordinator：约束跨任务槽的独占冲突域（backup / restore-wechat /
decrypt / sync / clear / update / media-backup），避免不同子系统并发操作同一批
数据（如备份与解密同时读写微信库、清除输出与备份同时进行）。
"""
from __future__ import annotations

import threading
import time
import uuid
from collections import OrderedDict

# ── jid 生成（进程级单调递增，保证每个新任务唯一） ──────────────────
_JID_SEQ = 0
_JID_LOCK = threading.Lock()


def _new_jid() -> str:
    """生成任务唯一号（进程内递增 + 短随机后缀，跨重启也不易碰撞）。"""
    global _JID_SEQ
    with _JID_LOCK:
        _JID_SEQ += 1
        seq = _JID_SEQ
    return f"job-{seq:04d}-{uuid.uuid4().hex[:6]}"


# ── 进程级独占冲突域协调器 ───────────────────────────────────────────
TASK_DOMAIN_LABELS = {
    "backup": "加密备份",
    "restore-wechat": "恢复到微信源库",
    "decrypt": "密钥提取/解密",
    "sync": "增量同步",
    "clear": "清除解密输出/密钥库",
    "update": "自动更新",
    "media-backup": "全量媒体备份",
}


class TaskCoordinator:
    """轻量进程级独占域协调器：任一时刻最多一个独占域被占用。

    所有列出的冲突域彼此互斥——它们都会触碰微信源库 / 解密输出 / 安装目录。
    失败时返回占用方描述文本，供 API 组织 409 响应。
    """

    DOMAINS = tuple(TASK_DOMAIN_LABELS)

    def __init__(self):
        self._lock = threading.Lock()
        self._active: dict | None = None

    def try_acquire(self, domain: str, owner: str = "") -> tuple[bool, str]:
        """尝试占用冲突域；成功返回 (True, "")，冲突返回 (False, 占用方描述)。"""
        if domain not in TASK_DOMAIN_LABELS:
            return False, f"未知冲突域: {domain}"
        owner_label = str(owner or TASK_DOMAIN_LABELS[domain])
        with self._lock:
            if self._active is not None:
                cur = self._active
                cur_owner = (cur.get("owner")
                             or TASK_DOMAIN_LABELS.get(cur.get("domain"), "")
                             or cur.get("domain") or "其他任务")
                return False, cur_owner
            self._active = {
                "domain": domain,
                "owner": owner_label,
                "token": uuid.uuid4().hex[:12],
                "since": time.monotonic(),
            }
            return True, ""

    def release(self, domain: str, token: str | None = None) -> bool:
        """释放冲突域；token 不匹配时不误释放后来者的占用。"""
        with self._lock:
            cur = self._active
            if not cur or cur.get("domain") != domain:
                return False
            if token is not None and cur.get("token") != token:
                return False
            self._active = None
            return True

    def current(self) -> dict | None:
        """返回当前占用信息副本（无占用返回 None）。"""
        with self._lock:
            return dict(self._active) if self._active else None

    def owner(self) -> str:
        cur = self.current()
        return str(cur.get("owner") or "") if cur else ""

    def is_busy(self) -> bool:
        with self._lock:
            return self._active is not None

    def reset(self) -> None:
        """清空占用（测试隔离用）。"""
        with self._lock:
            self._active = None


TASK_COORDINATOR = TaskCoordinator()


def conflict_message(owner: str) -> str:
    """统一的 409 冲突文案（包含占用方，便于用户定位是谁在跑）。"""
    who = str(owner or "其他任务")
    return f"已有任务在运行（{who}），请等它完成后再试"


def _mask_entry(item, desensitize_fn, cache: OrderedDict):
    """对单条日志条目（[ts, msg] / [ts, level, mod, msg] / str）做只读脱敏。"""
    def _mask(s: str) -> str:
        hit = cache.get(s)
        if hit is not None:
            cache.move_to_end(s)
            return hit
        masked = desensitize_fn(s)
        cache[s] = masked
        if len(cache) > 2048:
            cache.popitem(last=False)
        return masked

    if isinstance(item, (list, tuple)):
        if len(item) >= 4:
            return [item[0], item[1], item[2], _mask(str(item[3]))]
        if len(item) >= 2:
            return [item[0], _mask(str(item[1]))]
    return _mask(str(item))


class TaskSlot:
    """线程安全的单实例后台任务状态槽。"""

    def __init__(self, initial_state: dict, *, max_logs: int = 400,
                 trim_batch: int = 150):
        self.lock = threading.Lock()
        self.cancel_event = threading.Event()
        self._initial = dict(initial_state)
        self.state: dict = self._fresh_state()
        self._max_logs = max_logs
        self._trim_batch = trim_batch
        self._trimmed = 0
        self._mask_cache: OrderedDict[str, str] = OrderedDict()

    def _fresh_state(self, updates: dict | None = None) -> dict:
        out = {}
        for k, v in self._initial.items():
            if isinstance(v, list):
                out[k] = list(v)
            elif isinstance(v, dict):
                out[k] = dict(v)
            else:
                out[k] = v
        if updates:
            out.update(updates)
        return out

    def try_acquire(self, updates: dict | None = None) -> tuple[bool, str]:
        """原子占用任务槽并复位取消标志；若已有任务运行返回 (False, running_mode)。"""
        with self.lock:
            if self.state.get("running"):
                return False, str(self.state.get("mode") or "")
            self.cancel_event.clear()
            fresh = self._fresh_state(updates)
            fresh["running"] = True
            fresh["done"] = False
            fresh["ok"] = False
            # 每次新任务分配唯一 jid（调用方可经 updates 指定）
            jid = fresh.get("jid")
            fresh["jid"] = str(jid) if jid else _new_jid()
            self.state.clear()
            self.state.update(fresh)
            self._trimmed = 0
            self._mask_cache.clear()
            return True, ""

    def append_log(self, entry) -> None:
        """追加一条日志并在超出上限时批量裁剪最旧条目。"""
        with self.lock:
            logs = self.state.setdefault("logs", [])
            logs.append(entry)
            if len(logs) > self._max_logs:
                del logs[:self._trim_batch]
                self._trimmed += self._trim_batch

    def set_progress(self, progress, msg: str | None = None) -> None:
        with self.lock:
            if msg is not None and not isinstance(progress, dict):
                self.state["progress"] = int(progress)
                self.state["msg"] = str(msg)
            else:
                self.state["progress"] = progress

    def update(self, **fields) -> None:
        with self.lock:
            self.state.update(fields)

    def finish(self, *, ok: bool | None = None, clear_cancel: bool = True,
               **fields) -> None:
        with self.lock:
            if ok is not None:
                self.state["ok"] = bool(ok)
            if fields:
                self.state.update(fields)
            self.state["running"] = False
            self.state["done"] = True
            if clear_cancel:
                self.cancel_event.clear()

    def request_cancel(self, *, mode: str = "") -> tuple[bool, str, str]:
        """协作式取消；返回 (accepted, reason, current_mode)。"""
        with self.lock:
            if not self.state.get("running"):
                return False, "not_running", ""
            job_mode = str(self.state.get("mode") or "")
            if mode and job_mode and mode != job_mode:
                return False, "mismatch", job_mode
            self.cancel_event.set()
            return True, "", job_mode

    def snapshot(self, desensitize_fn, *, since: int | None = None,
                 default_progress=None) -> dict:
        """返回线程安全、日志脱敏后的状态字典，支持 ?since=<offset> 增量拉取。

        游标语义：
        - since < 0 视作 0；
        - since > total 返回空日志且 next_since=total（不回退、不漏读）；
        - since 落在已裁剪区间时返回当前仍保留的最旧日志，next_since=total。
        """
        with self.lock:
            out = dict(self.state)
            if default_progress is not None and not out.get("progress"):
                out["progress"] = dict(default_progress)
            elif isinstance(out.get("progress"), dict):
                out["progress"] = dict(out["progress"])
            out.setdefault("jid", "")
            logs = self.state.get("logs") or []
            total = self._trimmed + len(logs)
            if since is not None:
                try:
                    cursor = int(since)
                except (TypeError, ValueError):
                    cursor = 0
                cursor = max(0, cursor)
                if cursor >= total:
                    sliced = []
                else:
                    start_idx = max(0, cursor - self._trimmed)
                    sliced = logs[start_idx:]
            else:
                sliced = logs
            out["logs"] = [_mask_entry(it, desensitize_fn, self._mask_cache)
                           for it in sliced]
            out["next_since"] = total
            return out
