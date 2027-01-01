"""恢复引擎包：.siwxpack → SIWX 缓存库（output/<wxid>/）；微信真库合并见 wechat.py。

安全模型（「最安全的恢复」）：
  1. 分三阶段：stage（解包到独立暂存目录 + 逐文件 SHA-256 对账）→
     analyze（**只读** diff 报告，不写 output 一个字节）→ 用户确认后 apply；
  2. apply 永不触碰微信源库（db_storage）——只写 SIWX 自己的解密产物目录；
  3. 消息写入**专用恢复分片** message/message_restore_0.db：它不是任何微信
     源库的镜像名，后续「重新解密」只按源文件名写 message_0..N.db，永远不会
     覆盖它——恢复的数据一次写入、永久存活；
  4. session/contact 属增强信息（会话摘要/联系人名），按 username 合并进
     对应库；这两个文件名与源库同名，源库变化触发重解密时合并内容会回退
     （消息不受影响，会话仍会经「session.db ∪ Msg 表」出现在列表里），
     重跑一次恢复即可补回——报告会明示；
  5. apply 前被改写的目标文件先冷备到 data_dir/restore_backup/<stamp>/。

diff/去重口径：server_id（消息服务端 id，收发双方与各分片一致）；
local_id 在恢复分片内统一重编号；real_sender_id 经 Name2Id 按 username
重映射（分片内 rowid 不通用，实测同一人跨分片 rowid 1/6/46 各不相同）。
"""
import hashlib
import json
import os
import re
import shutil
import sqlite3
import time
import uuid
from datetime import datetime
from pathlib import Path

from siwx import keystore
from siwx import logger as _slog
from siwx import paths as _paths
from siwx import validate as _validate
from siwx.pack import read_pack
from siwx.sqlcipher import (
    collect_db_files,
    decrypt_database,
    encrypt_database,
    verify_enc_key,
)

from siwx.restore.cache_merge import (
    _MergeState,
    _calibrate_sequence,
    _clone_restore_base,
    _install_fresh,
    _merge_contact,
    _merge_messages,
    _merge_pack_shard,
    _merge_session,
    analyze,
    apply,
)
from siwx.restore.common import (
    INSERT_COLS,
    MSG_COLUMNS,
    RESTORE_SHARD,
    STAGE_ID_RE,
    STAGE_TTL,
    RestoreError,
    _clone_ddl,
    _conn,
    _ensure_backup,
    _finish,
    _out_root,
    _stage_root,
    _table_exists,
    _table_rows,
    _unique_dir,
    _validated_account,
    cleanup_sidecars,
    msg_table_of,
    sid_i,
)
from siwx.restore.dedup import (
    _FP_COL_IDX,
    _FP_CONTENT_COLS,
    _SENDER_IDX,
    _content_digest,
    _dedup_sid,
    _pack_table_stats,
    _row_fingerprint,
    _row_fp_values,
    _server_ids,
    _shard_sender_map,
    _table_sid_stats,
    _target_dedup_state,
    _target_server_ids,
    _zero_fps_from_conn,
)
from siwx.restore.staging import (
    _display_names,
    _pack_msg_shards,
    _pack_tables,
    _reverse_usernames,
    _target_shards,
    load_stage,
    stage_pack,
)
from siwx.restore.wechat import (
    analyze_wechat,
    apply_wechat,
)
from siwx.restore.wechat_rewrite import (
    _apply_ddl_statements,
    _cleanup_wechat_prep,
    _commit_wechat_rewrite,
    _decrypt_to,
    _fix_wechat_session,
    _merge_rows_into_plain,
    _prepare_wechat_rewrite,
    _rewrite_wechat_db,
    _rollback_wechat_rewrite,
    _snapshot_wechat_tables,
    _wechat_account_dir,
    _wechat_msg_shards,
    _wechat_require_closed,
    _wechat_sidecars,
)
