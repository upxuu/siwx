"""策略：全内存 x'<hex>' 字面量兜底扫描（对 WeChat < 4.1.10 有效）。

逻辑移植自原 pc_wechat_exp.extract_keys_via_memory_scan。
内存分块读取带 overlap，字面量跨块边界时也能命中；非 96 长度的字面量
按滑窗产出候选（key + 可选内嵌 salt），统一经 page-1 HMAC 验证裁决。
"""
import re

from siwx import winproc
from siwx.sqlcipher import verify_enc_key

HEX_RE = re.compile(rb"[xX]'([0-9a-fA-F]{64,192})'")

# 分块读取重叠字节数：覆盖最长字面量 "x'" + 192 hex + "'"（共 196B）及其
# 在块边界被切开的情形，留少量余量。
CHUNK_OVERLAP = 200


def _key_windows(hex_str: str):
    """在一条 hex 字面量里滑窗产出 (key_hex, embedded_salt_or_None)。

    96 位 = key(64) + salt(32)（标准形态）；更长/更短的非标准长度按 32 位
    步进尝试并对齐尾部，避免只认 96 位而漏掉升级后变长/带前缀的字面量。
    """
    n = len(hex_str)
    if n < 64:
        return
    starts = [0]
    if n > 96:
        starts.extend(range(0, n - 63, 32))
        starts.append(n - 64)
    elif n != 96 and n > 64:
        starts.append(n - 64)
    for start in dict.fromkeys(starts):
        if start < 0 or start + 64 > n:
            continue
        emb = hex_str[start + 64:start + 96] if start + 96 <= n else None
        yield hex_str[start:start + 64], emb


def extract(ctx) -> int:
    page1_by_salt = ctx["page1_by_salt"]
    key_map = ctx["key_map"]
    attrib = ctx["attrib"]
    log = ctx["log"]
    dbg = ctx.get("dbg", log)

    pids = winproc.psutil_pid_list()
    if not pids:
        log("[memscan] 未检测到微信进程，跳过内存字面量扫描")
        return 0

    entry = len(key_map)
    total_regions = literals = 0
    for pid in pids:
        if len(key_map) >= len(page1_by_salt):
            break
        h = winproc.open_process(pid)
        if not h:
            # 审计 §3.4：兜底策略对外完全黑盒，open 失败至少 Debug 可见
            dbg(f"[memscan] PID={pid} 打开失败 "
                f"err={winproc._stats.get('open_last_err', 0)}")
            continue
        try:
            regions = winproc.enum_regions(h)
            total_regions += len(regions)
            for base, data in winproc.iter_chunks(
                    h, regions, chunk_size=4 * 1024 * 1024,
                    overlap=CHUNK_OVERLAP):
                for m in HEX_RE.finditer(data):
                    literals += 1
                    hex_str = m.group(1).decode().lower()
                    for key_hex, emb_salt in _key_windows(hex_str):
                        if len(key_map) >= len(page1_by_salt):
                            break
                        try:
                            kb = bytes.fromhex(key_hex)
                        except ValueError:
                            continue
                        if emb_salt and emb_salt in page1_by_salt:
                            targets = [emb_salt] if emb_salt not in key_map else []
                            targets.extend(s for s in page1_by_salt
                                           if s not in key_map and s != emb_salt)
                        else:
                            targets = [s for s in page1_by_salt
                                       if s not in key_map]
                        for salt in targets:
                            if verify_enc_key(kb, page1_by_salt[salt]):
                                log(f"  [memscan] salt={salt[:16]}… 已验证")
                                key_map[salt] = key_hex
                                attrib[salt] = "memscan"
                                break
                    if len(key_map) >= len(page1_by_salt):
                        break
        finally:
            winproc.close_handle(h)

    found = len(key_map) - entry
    # 审计 §3.4：黑盒策略结束时 detailed 汇总一条（含 found==0 的情况）
    dbg(f"[memscan] 扫描汇总: pids={len(pids)} regions={total_regions} "
        f"字面量={literals} 命中={found} RPM失败={winproc._stats.get('rpm_fail', 0)}")
    if found:
        log(f"[memscan] 内存字面量扫描完成: +{found}")
    return found
