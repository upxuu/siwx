"""MCP 配置 API —— 工具开关 + 客户端接入配置生成 + 调用日志。"""
import json
import sys

from flask import Blueprint, jsonify, request

from siwx import logger as _logger
from siwx import paths
from siwx.log_view import tail_mcp_log_lines
from siwx.mcp_server import (TOOLS, _all_tools, _mcp_log_path,
                            config_path, load_config, parse_bool,
                            update_config_tools)

bp = Blueprint("mcp_api", __name__, url_prefix="/api/mcp")


def _builtin_names() -> set:
    return {t["name"] for t in TOOLS}


def _command() -> dict:
    """MCP 客户端拉起本服务器的命令。"""
    if getattr(sys, "frozen", False):
        return {"command": sys.executable, "args": ["mcp"]}
    return {"command": sys.executable,
            "args": [str(paths.app_root() / "run.py"), "mcp"]}


@bp.get("/info")
def info():
    cmd = _command()
    client_cfg = {"mcpServers": {"stories-in-wx": cmd}}
    cfg = load_config()
    tools_cfg = cfg.get("tools")
    if not isinstance(tools_cfg, dict):
        tools_cfg = {}
    builtin = _builtin_names()
    tools = [{"name": t["name"], "description": t["description"],
              "owner": "" if t["name"] in builtin else "plugin",
              "enabled": parse_bool(tools_cfg.get(t["name"], True), True)}
             for t in _all_tools()]
    return jsonify({
        "command": cmd,
        "client_config": json.dumps(client_cfg, ensure_ascii=False, indent=2),
        "config_path": str(config_path()),
        "tools": tools,
    })


@bp.post("/config")
def save():
    data = request.get_json(silent=True)
    if data is None:
        data = {}
    if not isinstance(data, dict):
        return jsonify({"error": "请求体必须为 JSON 对象"}), 400
    tools = data.get("tools")
    if tools is None:
        tools = {}
    if not isinstance(tools, dict):
        return jsonify({"error": "tools 必须为对象"}), 400
    update_config_tools(tools)
    return jsonify({"saved": True})


@bp.get("/logs")
def logs():
    """返回 MCP 调用日志（最近 N 行，返回前统一脱敏）。"""
    try:
        limit = max(1, min(int(request.args.get("limit", "200") or 200), 2000))
    except (TypeError, ValueError):
        return jsonify({"error": "limit 参数无效（必须是整数）"}), 400
    p = _mcp_log_path()
    if not p.is_file():
        return jsonify({"logs": [], "path": str(p)})
    try:
        p, lines = tail_mcp_log_lines(limit)
        # 旧日志文件可能早于落盘 Filter 生效（含明文手机号/邮箱/wxid），
        # API 出口再脱敏一次，确保日志页/接口不泄露。
        safe_lines = [_logger.desensitize_msg(ln) for ln in lines]
        return jsonify({"logs": safe_lines, "path": str(p),
                        "total": len(safe_lines)})
    except Exception as e:
        return jsonify({"logs": [_logger.desensitize_msg(f"读取日志失败: {e}")],
                        "path": str(p)})
