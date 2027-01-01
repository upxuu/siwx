"""按需取图编排：五级来源回退 + wxgf 留档 + 内存缓存写入。"""
import platform
import re
from pathlib import Path

from siwx import logger as _media_logger

from .cache import _IMG_CACHE, _IMG_CACHE_LOCK, _backup_index_for, _facade, _img_cache_put
from .decrypt import (
    DEFAULT_XOR,
    V1_FIXED_KEY,
    V1_MAGIC,
    V2_MAGIC,
    _IMAGE_SIGS,
    _decrypt_any,
    _image_sig,
    _plausible_image,
    _remember_key,
    _safe_child,
    _xor_table,
    candidate_keys,
    decrypt_v2_body,
    event,
    valid_md5,
)
from .locate import attach_paths, bubble_paths, resolve_image_path, thumb_paths
from .wxgf import _finalize


def _candidate_failed(src: str, path, e: BaseException, label: str) -> None:
    """候选级异常留痕（P3-1）：坏图/读取竞态只丢该候选，不打断整张图请求。"""
    m = _facade()
    lg = m._media_logger if m is not None else _media_logger
    try:
        name = getattr(path, "name", None) or str(path)
        lg.detailed(
            "media",
            f"{src}候选异常 {str(name)[:32]}: {type(e).__name__}: {e} ({label})",
            ring=False)
    except Exception:
        pass  # 埋点失败不影响按"候选异常"继续走主流程


class _ImageFetch:
    """单次取图请求：定位参数 + 过程留痕（last_err / label）。

    五级来源依次尝试：备份产物 → attach 原图目录 → hardlink 原图 →
    Bubble 气泡缓存 → Thumb 明文缩略图。各阶段方法命中时返回
    (body, ctype)，未命中返回 None 并把原因写进 last_err。"""

    def __init__(self, account, md5, acc_out_dir, chat, local_id, ts,
                 bubble_md5, hq, cache_key):
        m = _facade()
        valid_fn = m.valid_md5 if m is not None else valid_md5
        self.account = account
        self.md5 = md5
        self.acc_out_dir = acc_out_dir
        self.chat = chat
        self.local_id = local_id
        self.ts = ts
        self.bubble_md5 = bubble_md5
        self.hq = hq
        self.cache_key = cache_key
        self.last_err = "未找到文件"
        # first_err：第一条有诊断价值的错误（wxgf 留档 / V2 密钥未命中 / 解密
        # 不完整…）。后续 from_bubble/from_thumb 的"没找到"类收尾原因不再把
        # 它覆盖成笼统的 missing_local（P1）。
        self.first_err = None
        self.label = (f"{(chat or '')[:12]}… local_id={local_id} "
                      f"md5={(md5 or '')[:8]}… bm={(bubble_md5 or '')[:8]}…")
        # wxgf 留档键：解码失败的原始 wxgf 留档到输出目录供用户离线转换；
        # 优先用消息 md5 命名，缺 md5 时退回会话+消息号。
        if valid_fn(md5):
            self.wxgf_key = md5
        elif chat and local_id:
            self.wxgf_key = re.sub(r"[^\w.-]", "_", f"{chat}_{local_id}")[:80]
        else:
            self.wxgf_key = None

    _GENERIC_ERR_REASONS = frozenset({
        "未找到文件", "文件为空", "本地无原图/气泡/缩略图",
    })

    def _set_err(self, reason: str):
        """记录失败原因：last_err 永远最新，first_err 只保留第一条有意义的。"""
        if not reason:
            return
        self.last_err = reason
        if self.first_err is not None:
            return
        if reason in self._GENERIC_ERR_REASONS or reason.startswith("文件不存在"):
            return
        self.first_err = reason

    def _archive_wxgf(self, key: str, body: bytes):
        if not key or key in (".", "..") or not re.fullmatch(r"[\w.-]{1,80}", key):
            return None
        m = _facade()
        safe_child_fn = m._safe_child if m is not None else _safe_child
        lg = m._media_logger if m is not None else _media_logger
        root = Path(self.acc_out_dir)
        try:
            # 留档路径同样强制落在 acc_out_dir 内（key 被手改/异常时防穿越）
            d = safe_child_fn(root, "wxgf_archive")
            if d is None:
                return None
            d.mkdir(parents=True, exist_ok=True)
            f = safe_child_fn(d, f"{key}.wxgf")
            if f is None:
                return None
            if not (f.is_file() and f.stat().st_size == len(body)):
                f.write_bytes(body)
            return f
        except OSError as e:
            try:
                lg.detailed("media", f"wxgf 留档失败: {type(e).__name__}")
            except Exception:
                pass  # 埋点失败不影响返回解密失败
            return None

    def _emit(self, body: bytes, ext: str):
        """转码 + 缓存。转码失败返回 (None, None)，调用方落到下一级候选。

        失败结果绝不进缓存：否则一次坏 wxgf 会让后续重试永远命中坏缓存。
        转码（含 DLL 子进程/HEIC/sips）与缓存写入的异常一律按"本候选
        不可用"处理——单张坏图不能把整个 HTTP 请求打成 500。"""
        m = _facade()
        fin_fn = m._finalize if m is not None else _finalize
        lg = m._media_logger if m is not None else _media_logger
        put_fn = m._img_cache_put if m is not None else _img_cache_put
        try:
            fin = fin_fn(body, ext, f"image/{ext}")
        except Exception as e:
            try:
                lg.detailed(
                    "media", f"转码异常 ext={ext}: {type(e).__name__}: {e}",
                    ring=False)
            except Exception:
                pass  # 埋点失败不影响返回解密失败
            return None, None
        if fin is None:
            if ext == "wxgf":
                f = self._archive_wxgf(self.wxgf_key, body) if self.wxgf_key else None
                self._set_err((f"wxgf 转码失败（原始文件已留档: "
                               f"wxgf_archive/{self.wxgf_key}.wxgf）" if f
                               else "wxgf 转码失败"))
            return None, None
        body, _ext, ctype = fin
        try:
            put_fn(self.cache_key, body, ctype)
        except Exception:
            pass  # 缓存写失败不影响本次返回（缓存是优化，不是结果）
        return body, ctype

    def _backup_rank(self, p: Path) -> int:
        n = p.name
        is_t = "_t_" in n or "_t." in n
        is_h = "_h" in n and not is_t
        if self.hq:  # 查看大图：高清优先
            return 0 if is_h else (2 if is_t else 1)
        return 2 if is_t else (1 if is_h else 0)  # 默认：主图优先

    def from_backup(self):
        """复用离线全量备份（media_backup.py）已转码好的结果，优先于现场解密+转码。

        wxgf→可预览格式依赖活的微信进程 + LLDB，单张现场转码不像批量备份
        那样能把 attach 开销摊到一批图片上；全量备份往往已经批量转过一遍、
        结果就在磁盘上——有就直接读，"微信没开"时已备份过的图片也能看。"""
        m = _facade()
        valid_fn = m.valid_md5 if m is not None else valid_md5
        idx_fn = m._backup_index_for if m is not None else _backup_index_for
        plausible_fn = m._plausible_image if m is not None else _plausible_image
        ev = m.event if m is not None else event
        lg = m._media_logger if m is not None else _media_logger
        plat = m.platform if m is not None else platform
        fail_fn = m._candidate_failed if m is not None else _candidate_failed

        md5, label = self.md5, self.label
        if not valid_fn(md5):
            return None
        backup_root = self.acc_out_dir / "media_backup" / "images"
        try:
            backup_hits = (
                [p for p in idx_fn(backup_root).get(md5, [])
                 if p.suffix.lstrip(".") in
                 ("jpeg", "jpg", "png", "gif", "heic", "wxgf")]
                if backup_root.is_dir() else [])
        except Exception as e:
            backup_hits = []
            fail_fn("备份索引", backup_root, e, label)
        if not backup_hits:
            return None
        backup_hits.sort(key=self._backup_rank)
        # 备份产物可能是被中断/截断的半成品，复用前必须校验；坏文件绝不进
        # _IMG_CACHE，继续下一个候选，全部坏则落到现场解密来源。
        for p in backup_hits:
            try:
                ext = p.suffix.lstrip(".")
                if ext == "wxgf":  # wxgf 是转码失败时的兜底留档，让它落到
                                   # 下面走一遍现场转码
                    continue
                body = p.read_bytes()
                bad = None
                if ext == "heic":
                    # heic 尾特征不固定，只做"非空 + 长度合理 + ftyp 盒"轻校验
                    if len(body) < 64 or b"ftyp" not in body[:32]:
                        bad = "heic 过短/缺少 ftyp"
                elif not plausible_fn(body):
                    bad = "尾部特征缺失"
                if bad:
                    ev(f"备份产物不完整，跳过({p.name[:24]}): {label} ({len(body)}B)")
                    lg.detailed(
                        "media", f"备份复用跳过坏文件 {p.name[:32]}: {bad} ({len(body)}B)")
                    self._set_err("备份产物不完整")
                    continue
                if ext == "heic":
                    # HEIC 在浏览器 <img> 里原生支持不可靠（Safari 能显示，
                    # Chrome/Firefox 普遍不行），补一次轻量本地 sips 转码
                    if plat.system() == "Darwin":
                        from siwx import media_wxgf_macos
                        jpeg = media_wxgf_macos._heic_to_jpeg(body, log=ev)
                        if jpeg:
                            return self._emit(jpeg, "jpeg")
                    return self._emit(body, "heic")  # sips 失败/非 macOS：原样返回好过没有
                r = self._emit(body, "jpeg" if ext == "jpg" else ext)
                if r[0] is not None:
                    return r
            except OSError as e:
                lg.detailed(
                    "media", f"备份复用读取失败 {p.name[:24]}: {type(e).__name__}")
                self._set_err("未找到文件")
                continue
            except Exception as e:
                fail_fn("备份复用", p, e, label)
                self._set_err("备份产物处理失败")
                continue
        return None

    def from_attach(self):
        """attach 原图目录直查：按消息 XML md5 / packed_info md5 命名，不依赖
        hardlink；hq=True 时优先高清 _h 版，供点击查看大图使用。"""
        m = _facade()
        valid_fn = m.valid_md5 if m is not None else valid_md5
        attach_fn = m.attach_paths if m is not None else attach_paths
        dec_any = m._decrypt_any if m is not None else _decrypt_any
        plausible_fn = m._plausible_image if m is not None else _plausible_image
        ev = m.event if m is not None else event
        lg = m._media_logger if m is not None else _media_logger
        fail_fn = m._candidate_failed if m is not None else _candidate_failed

        chat, md5, bubble_md5 = self.chat, self.md5, self.bubble_md5
        wxid, label = self.account, self.label
        if not (chat and (valid_fn(md5) or valid_fn(bubble_md5))):
            return None
        try:
            cands = attach_fn(wxid, chat, md5, bubble_md5=bubble_md5)
            if self.hq:
                cands = sorted(cands, key=lambda p: (0 if "_h" in p.name else 1))
        except Exception as e:
            cands = []
            fail_fn("attach 枚举", self.acc_out_dir, e, label)
        if not cands:
            ev(f"attach 目录无该图: {label}")
        for path in cands:
            try:
                if not path.is_file():
                    continue
                data = path.read_bytes()
                body, ctype = dec_any(data, wxid)
                if body and not plausible_fn(body):
                    ev(f"attach 产物不完整，跳过({path.name[:24]}): {label} ({len(body)}B)")
                    self._set_err("解密产物不完整")
                    continue
                if body:
                    ev(f"图片attach命中({path.name[:24]}): {label} ({len(body)}B)")
                    r = self._emit(body, ctype.split("/")[1])
                    if r[0] is not None:
                        return r
                    continue
                self._set_err("attach 解密失败")
            except OSError as e:
                lg.detailed(
                    "media", f"attach 读取失败 {path.name[:24]}: {type(e).__name__}")
                self._set_err("未找到文件")
                continue
            except Exception as e:
                fail_fn("attach", path, e, label)
                self._set_err("attach 处理失败")
                continue
        return None

    def from_hardlink(self):
        """hardlink 原图：V2（账号派生密钥）/ V1（固定密钥）/ V0（单字节 XOR）。
        V2 密钥验证成功即记入密钥缓存，后续同账号免派生。"""
        m = _facade()
        valid_fn = m.valid_md5 if m is not None else valid_md5
        resolve_fn = m.resolve_image_path if m is not None else resolve_image_path
        cand_fn = m.candidate_keys if m is not None else candidate_keys
        dec_v2 = m.decrypt_v2_body if m is not None else decrypt_v2_body
        plausible_fn = m._plausible_image if m is not None else _plausible_image
        remember_fn = m._remember_key if m is not None else _remember_key
        xor_fn = m._xor_table if m is not None else _xor_table
        sig_fn = m._image_sig if m is not None else _image_sig
        ev = m.event if m is not None else event
        lg = m._media_logger if m is not None else _media_logger
        fail_fn = m._candidate_failed if m is not None else _candidate_failed

        wxid, label = self.account, self.label
        if not valid_fn(self.md5):
            return None
        try:
            hl_cands = resolve_fn(self.acc_out_dir, self.md5, wxid)
        except Exception as e:
            hl_cands = []
            fail_fn("hardlink 枚举", self.acc_out_dir, e, label)
        if self.hq and hl_cands:
            # 查看大图：高清 _h 版本优先，其次主图，最后 _t 缩略
            hl_cands = sorted(hl_cands, key=self._hardlink_rank)

        for path in hl_cands:
            try:
                if not path.is_file():
                    self._set_err(f"文件不存在: {path.name}")
                    continue
                data = path.read_bytes()
                if not data:
                    self._set_err("文件为空")
                    continue
                head = data[:6]
                if head == V2_MAGIC:
                    for aes_key, xor_key in cand_fn(wxid):
                        body, ctype = dec_v2(data, aes_key, xor_key)
                        if body and not plausible_fn(body):
                            ev(f"hardlink 产物不完整，跳过: {label} ({len(body)}B)")
                            self._set_err("解密产物不完整")
                            continue
                        if body:
                            remember_fn(wxid, aes_key, xor_key)
                            ev(f"图片原图命中 hardlink: {label} ({len(body)}B, {ctype})")
                            r = self._emit(body, ctype.split("/")[1])
                            if r[0] is not None:
                                return r
                            continue
                    self._set_err("V2 密钥未命中（请确认微信已登录过该账号）")
                elif head == V1_MAGIC:
                    body, ctype = dec_v2(data, V1_FIXED_KEY, DEFAULT_XOR)
                    if body and plausible_fn(body):
                        r = self._emit(body, ctype.split("/")[1])
                        if r[0] is not None:
                            return r
                    self._set_err("V1 解密失败")
                else:
                    # V0：单字节 XOR 自动检测（按已知图像首字节推导）
                    for known, ext, ctype in _IMAGE_SIGS:
                        xk = data[0] ^ known[0]
                        body = data.translate(xor_fn(xk))
                        ext2, _ct = sig_fn(body)
                        if ext2 and plausible_fn(body):
                            r = self._emit(body, ext2)
                            if r[0] is not None:
                                return r
                    self._set_err("未知格式")
            except OSError as e:
                lg.detailed(
                    "media", f"原图读取失败 {path.name[:24]}: {type(e).__name__}")
                self._set_err("未找到文件")
                continue
            except Exception as e:
                fail_fn("hardlink", path, e, label)
                self._set_err("原图处理失败")
                continue
        return None

    def _hardlink_rank(self, path) -> int:
        """hardlink 候选质量排序（hq=True：_h 高清 → 主图 → _t 缩略）。"""
        n = getattr(path, "name", "") or ""
        is_t = "_t_" in n or "_t." in n
        is_h = "_h" in n and not is_t
        if self.hq:
            return 0 if is_h else (2 if is_t else 1)
        return 2 if is_t else (1 if is_h else 0)

    def from_bubble(self):
        """Bubble 气泡缓存：packed_info 的 md5 精确映射 + local_id 定位。"""
        m = _facade()
        bubble_fn = m.bubble_paths if m is not None else bubble_paths
        cand_fn = m.candidate_keys if m is not None else candidate_keys
        dec_v2 = m.decrypt_v2_body if m is not None else decrypt_v2_body
        plausible_fn = m._plausible_image if m is not None else _plausible_image
        remember_fn = m._remember_key if m is not None else _remember_key
        sig_fn = m._image_sig if m is not None else _image_sig
        ev = m.event if m is not None else event
        lg = m._media_logger if m is not None else _media_logger
        fail_fn = m._candidate_failed if m is not None else _candidate_failed

        chat, local_id, ts = self.chat, self.local_id, self.ts
        wxid, label = self.account, self.label
        if not (chat and local_id and ts):
            return None
        try:
            cands = bubble_fn(wxid, chat, local_id, ts,
                              bubble_md5=self.bubble_md5, xml_md5=self.md5)
        except Exception as e:
            cands = []
            fail_fn("气泡枚举", self.acc_out_dir, e, label)
        if not cands:
            ev(f"图片气泡未命中: {label}")
        for f in cands:
            try:
                data = f.read_bytes()
                head = data[:6]
                if head == V2_MAGIC:
                    for aes_key, xor_key in cand_fn(wxid):
                        body, ctype = dec_v2(data, aes_key, xor_key)
                        if body and not plausible_fn(body):
                            ev(f"气泡产物不完整，跳过: {label} ({len(body)}B)")
                            self._set_err("解密产物不完整")
                            continue
                        if body:
                            remember_fn(wxid, aes_key, xor_key)
                            ev(f"图片气泡命中: {label} ← {f.name[:20]}… ({len(body)}B)")
                            r = self._emit(body, ctype.split("/")[1])
                            if r[0] is not None:
                                return r
                            continue
                    self._set_err("Bubble V2 密钥未命中")
                else:
                    ext, ctype = sig_fn(data)
                    if ext and plausible_fn(data):
                        ev(f"图片气泡命中(明文): {label} ← {f.name[:20]}…")
                        r = self._emit(data, ext)
                        if r[0] is not None:
                            return r
                    self._set_err("Bubble 未知格式")
            except OSError as e:
                lg.detailed(
                    "media", f"气泡读取失败 {f.name[:24]}: {type(e).__name__}")
                self._set_err("未找到文件")
                continue
            except Exception as e:
                fail_fn("气泡", f, e, label)
                self._set_err("Bubble 处理失败")
                continue
        return None

    def from_thumb(self):
        """Thumb 明文缩略图：最后一级，命中即是缩略图而非原图。"""
        m = _facade()
        thumb_fn = m.thumb_paths if m is not None else thumb_paths
        sig_fn = m._image_sig if m is not None else _image_sig
        plausible_fn = m._plausible_image if m is not None else _plausible_image
        ev = m.event if m is not None else event
        lg = m._media_logger if m is not None else _media_logger
        fail_fn = m._candidate_failed if m is not None else _candidate_failed

        chat, local_id, ts = self.chat, self.local_id, self.ts
        wxid, label = self.account, self.label
        if not (chat and local_id and ts):
            return None
        try:
            thumbs = thumb_fn(wxid, chat, local_id, ts)
        except Exception as e:
            thumbs = []
            fail_fn("缩略图枚举", self.acc_out_dir, e, label)
        if not thumbs:
            ev(f"图片三级来源全部未命中: {label}")
        for f in thumbs:
            try:
                data = f.read_bytes()
                ext, ctype = sig_fn(data)
                if ext and plausible_fn(data):
                    ev(f"缩略图命中: {label} ← {f.name[:20]}…")
                    r = self._emit(data, ext)
                    if r[0] is not None:
                        return r
            except OSError as e:
                lg.detailed(
                    "media", f"缩略图读取失败 {f.name[:24]}: {type(e).__name__}")
                self._set_err("未找到文件")
                continue
            except Exception as e:
                fail_fn("缩略图", f, e, label)
                self._set_err("缩略图处理失败")
                continue
        self._set_err("本地无原图/气泡/缩略图")
        return None


def get_image(account: str, md5: str, acc_out_dir: Path,
              chat: str = None, local_id: int = None, ts: int = None,
              bubble_md5: str = None, hq: bool = False):
    """按需解密一张图 → (bytes, content_type) 或 (None, error_reason)。

    依次尝试五级来源（见 _ImageFetch），命中即返回；全部未命中时
    error_reason 优先返回第一条有诊断价值的原因（保留 wxgf 留档/V2 密钥
    未命中等信息，不被最后一级的笼统"未找到"覆盖）。"""
    m = _facade()
    valid_fn = m.valid_md5 if m is not None else valid_md5
    lock = m._IMG_CACHE_LOCK if m is not None else _IMG_CACHE_LOCK
    cache = m._IMG_CACHE if m is not None else _IMG_CACHE
    fetch_cls = m._ImageFetch if m is not None else _ImageFetch

    # 入口统一校验 md5 形态：非法值直接空结果，杜绝通配符/路径穿越拼进候选路径。
    if md5 and not valid_fn(md5):
        return None, "md5 参数非法"
    if bubble_md5 and not valid_fn(bubble_md5):
        return None, "bubble_md5 参数非法"
    # 缓存键必须带 ts：同一 (chat, local_id) 在不同 ts 下是不同消息，
    # 缺 ts 时先命中的那张图会粘住后续请求（错图 + 缓存放大错误）
    cache_key = f"{account}:{chat}:{local_id}:{ts}:{md5}:{bubble_md5}:{hq}"
    with lock:
        if cache_key in cache:
            cache.move_to_end(cache_key)
            b, ct = cache[cache_key]
            return b, ct

    fetch = fetch_cls(account, md5, acc_out_dir, chat, local_id, ts,
                      bubble_md5, hq, cache_key)
    for phase in (fetch.from_backup, fetch.from_attach, fetch.from_hardlink,
                  fetch.from_bubble, fetch.from_thumb):
        hit = phase()
        if hit is not None:
            return hit
    return None, fetch.first_err or fetch.last_err
