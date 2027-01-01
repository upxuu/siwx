"""阶段 1：stage（解包 + 对账）与包内结构解析工具。"""
import json
import shutil
import sqlite3
import time
import uuid
from pathlib import Path

from siwx.restore.common import (
    RestoreError,
    STAGE_ID_RE,
    STAGE_TTL,
    _stage_root,
    msg_table_of,
)


# ── 阶段 1：stage（解包 + 对账）────────────────────────────────


def stage_pack(pack_path, password: str, stage_root: Path = None,
               log=print, progress=None) -> dict:
    """解包到暂存目录并读取 manifest。返回 {id, dir, manifest}。"""
    from siwx import restore as _restore

    root = _stage_root(stage_root)
    root.mkdir(parents=True, exist_ok=True)
    # 顺带清理过期暂存（>24h 且非本次）
    now = time.time()
    for d in root.iterdir():
        try:
            if d.is_dir() and now - d.stat().st_mtime > STAGE_TTL:
                shutil.rmtree(d, ignore_errors=True)
        except OSError:
            continue
    sid = uuid.uuid4().hex[:12]
    work = root / sid
    work.mkdir(parents=True, exist_ok=True)
    try:
        manifest = _restore.read_pack(pack_path, password, work / "payload",
                                      progress=progress)
    except Exception:
        shutil.rmtree(work, ignore_errors=True)
        raise
    (work / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")
    log(f"[restore] 已暂存包 {Path(pack_path).name} → 阶段 {sid}")
    return {"id": sid, "dir": work, "manifest": manifest}


def load_stage(stage_id: str, stage_root: Path = None) -> dict:
    if not isinstance(stage_id, str) or not STAGE_ID_RE.fullmatch(stage_id):
        raise RestoreError(f"暂存 id 非法: {stage_id!r}"
                           "（重新分析一次即可）")
    root = _stage_root(stage_root).resolve()
    work = (root / stage_id).resolve()
    try:
        work.relative_to(root)
    except ValueError:               # 兜底：白名单已挡，防御 resolve 差异
        raise RestoreError(
            f"暂存 {stage_id} 不存在或已过期（重新分析一次即可）")
    if not (work / "manifest.json").is_file():
        raise RestoreError(f"暂存 {stage_id} 不存在或已过期（重新分析一次即可）")
    manifest = json.loads((work / "manifest.json").read_text(encoding="utf-8"))
    return {"id": stage_id, "dir": work, "manifest": manifest}


# ── 公共：包内结构解析 ────────────────────────────────────────


def _pack_msg_shards(payload: Path, manifest: dict) -> list:
    files = [f["rel"] for f in manifest.get("files", [])]
    shards = [payload / Path(*r.split("/")) for r in files
              if r.startswith("message/") and r.endswith(".db")
              and "-wal" not in r]
    return [p for p in shards if p.is_file()]


def _target_shards(acc_dir: Path) -> list:
    d = acc_dir / "message"
    if not d.is_dir():
        return []
    out = []
    for p in sorted(d.glob("*.db")):
        if p.name.endswith("-wal") or p.name.endswith("-shm"):
            continue
        out.append(p)
    return out


def _reverse_usernames(payload: Path, manifest: dict,
                       shards: list) -> dict:
    """表名 md5 → username（包内各 Name2Id / contact name2id 汇总）。"""
    rev = {}
    sources = list(shards)
    for rel in ("session/session.db", "contact/contact.db"):
        p = payload / Path(*rel.split("/"))
        if p.is_file():
            sources.append(p)
    for p in sources:
        try:
            c = sqlite3.connect(str(p))
        except sqlite3.Error:
            continue
        try:
            tables = {r[0] for r in c.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            queries = []
            if "Name2Id" in tables:
                queries.append("SELECT user_name FROM Name2Id")
            if "name2id" in tables:
                queries.append("SELECT username FROM name2id")
            if "SessionTable" in tables:
                queries.append("SELECT username FROM SessionTable")
            for q in queries:
                for (u,) in c.execute(q):
                    u = (u or "").strip()
                    if u:
                        rev.setdefault(msg_table_of(u), u)
        except sqlite3.Error:
            continue
        finally:
            c.close()
    return rev


def _display_names(payload: Path, acc_dir: Path) -> dict:
    """username → 展示名：包 contact 优先，目标库 contact 兜底。"""
    names = {}

    def load(p, sql, fallback_sql):
        if not p.is_file():
            return
        try:
            c = sqlite3.connect(str(p))
            try:
                cols = {r[1] for r in c.execute("PRAGMA table_info(contact)")}
                use = sql if {"remark", "nick_name"} <= cols else fallback_sql
                for u, *cand in c.execute(use):
                    if u and not names.get(u):
                        names[u] = next((x for x in cand if x), u)
            finally:
                c.close()
        except sqlite3.Error:
            pass  # 读不到展示名就留在原 username 兜底，不阻断恢复

    load(payload / "contact" / "contact.db",
         "SELECT username, remark, nick_name FROM contact",
         "SELECT username, nick_name FROM contact")
    if acc_dir.is_dir():
        load(acc_dir / "contact" / "contact.db",
             "SELECT username, remark, nick_name FROM contact",
             "SELECT username, nick_name FROM contact")
    return names


def _pack_tables(pack_shards) -> set:
    out = set()
    for sp in pack_shards:
        c = sqlite3.connect(str(sp))
        try:
            out |= {r[0] for r in c.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name LIKE 'Msg_%'")}
        finally:
            c.close()
    return out
