"""轻量媒体解密子进程入口（与 exporter / api_chat / Flask 解耦）。

Windows multiprocessing spawn 模式下，子进程反序列化 worker 函数会导入其所在模块。
把 _decrypt_one 留在独立轻量模块，避免每个 worker 进程重复加载 Flask / openpyxl /
export_stream 等重型依赖。
"""
from __future__ import annotations

from pathlib import Path

from siwx import media


def media_key(md5, bubble_md5, local_id, ts):
    """媒体组合键（同 md5 多消息共享、同 localId 跨分片不撞号）。"""
    return ((md5 or bubble_md5 or ""), int(local_id or 0), int(ts or 0))


def try_decrypt_image(acc_dir, account, chat, md5, bubble_md5, local_id, ts, dst):
    """尝试解密单张图片。成功返回 (实际写出的 Path, "")，失败返回 (None, 原因)。"""
    try:
        body, info = media.get_image(account, md5, Path(acc_dir),
                                     chat=chat or None,
                                     local_id=local_id or None,
                                     ts=ts or None,
                                     bubble_md5=bubble_md5 or None,
                                     hq=True)
        if body:
            if not info or not info.startswith("image/"):
                return None, f"未知媒体类型 {info!r}，不落盘"
            out = Path(dst).with_suffix(f".{info.rsplit('/', 1)[-1]}")
            out.write_bytes(body)
            return out, ""
        return None, str(info or "未找到源文件或解密为空")
    except Exception as e:
        return None, f"{type(e).__name__}: {e}"


def decrypt_one_worker(task):
    """单张图片解密（子进程入口）。返回 (组合键, 相对路径, 是否成功, 失败原因)。"""
    acc_dir, account, chat, md5, bubble_md5, local_id, ts, dst = task
    out, reason = try_decrypt_image(acc_dir, account, chat, md5, bubble_md5,
                                    local_id, ts, Path(dst))
    return (media_key(md5, bubble_md5, local_id, ts),
            f"media/{out.name}" if out else "", out is not None, reason)
