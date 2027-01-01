"""媒体解密 —— 按需解密 + 内存 LRU 缓存（解密图像仅驻内存；wxgf 留档与派生密钥缓存另行落盘）。

原理见 docs/media-decryption-principles.md：
- V2 = AES-128-ECB 头部 + 16 字节分隔 + 单字节 XOR 尾部；账号级密钥由
  MMKV kvcomm 文件名的 code 离线派生：MD5(str(code)+清洗后wxid)[:16]。
- V1 = 固定 key；V0 = 单字节 XOR 自动检测。
- 图片路径解析：消息 XML md5 → hardlink.db → 存储根 + msg/attach/.../Img/<file_name>
"""
import glob
import hashlib
import json
import os
import platform
import re
import sqlite3
import struct
import tempfile
import threading
import time
from collections import OrderedDict
from pathlib import Path

from Crypto.Cipher import AES

from siwx import logger as _media_logger
from siwx.db_utils import open_readonly_db

from .cache import (
    _BACKUP_INDEX,
    _BACKUP_INDEX_LOCK,
    _BACKUP_INDEX_TTL,
    _CACHE_ROOTS_LOCK,
    _CACHE_ROOTS_MEMO,
    _CACHE_ROOTS_TTL,
    _HARDLINK_META_CACHE,
    _HARDLINK_META_LOCK,
    _HARDLINK_META_MAX,
    _IMG_CACHE,
    _IMG_CACHE_BYTES,
    _IMG_CACHE_LOCK,
    _IMG_CACHE_MAX,
    _IMG_CACHE_MAX_BYTES,
    _KEY_CACHE_LOCK,
    _KEY_FILE_MEMO,
    _KVCOMM_CODES_MEMO,
    _KVCOMM_LOCK,
    _VIDEO_IDX_LOCK,
    _VIDEO_IDX_MEMO,
    _backup_dir_sig,
    _backup_index_for,
    _img_cache_put,
    invalidate_backup_index,
)
from .decrypt import (
    DEFAULT_XOR,
    V1_FIXED_KEY,
    V1_MAGIC,
    V2_MAGIC,
    _IMAGE_SIGS,
    _KEY_FILE_NAME,
    _KEY_PERMS_TIGHTENED,
    _MD5_RE,
    _decrypt_any,
    _default_event,
    _image_sig,
    _key_file,
    _load_key_cache,
    _plausible_image,
    _remember_key,
    _safe_child,
    _save_key_cache,
    _tighten_key_perms,
    _within_root,
    _xor_table,
    candidate_keys,
    clean_wxid,
    decrypt_v2_body,
    event,
    extract_md5_from_xml,
    find_kvcomm_codes,
    valid_md5,
    wxid_key_variants,
)
from .fetch import _ImageFetch, _candidate_failed, get_image
from .locate import (
    _hardlink_meta,
    _wechat_cache_roots,
    _wechat_data_roots,
    attach_paths,
    bubble_paths,
    locate_video,
    resolve_image_path,
    thumb_paths,
    video_index,
)
from .wxgf import (
    _VOIP_DLL_MISSING,
    _WXGF_WORKER,
    _finalize,
    _find_voip_dll,
    _wxgf_worker_cmd,
    convert_wxgf,
)
