"""sidecar 发现与状态：规格、可用性探测、BridgeStatus 快照、工具名提示。

不强行启动进程：`available` 只检查模块文件与解释器；`running` 来自连接池里是否已有活连接。
"""

from __future__ import annotations

from typing import Any

from .. import paths
from ..schemas import BridgeStatus
from . import client as client_mod

#: 三个 sidecar 的能力摘要（报告/提示复用，不参与启动）。
SERVER_HINTS: dict[str, str] = {
    "slm": "本地 RAG 检索 / 联网搜索与抓取 / codebank / 插件路由",
    "guard": "项目门禁：契约冻结 / 任务 DAG / 里程碑与 cleanroom / 影响面分析",
    "pc": "Windows 本机：截图 / 屏幕信息 / 窗口 / 键鼠 / 本地视觉理解",
}

#: 常用 slm 工具 -> 失败时的可执行提示（供 wrapper 拼 hint）。
SLM_TOOL_HINTS: dict[str, str] = {
    "rag_search": "检索不到时先 knowledge_ingest 入库，或放宽 trust_min/include_quarantine",
    "rag_agent": "rag_agent 依赖本地索引：先确认 rag_status 里 index/embedding 状态",
    "rag_status": "检查 <slm2-root>\\data\\rag 是否存在、SLM2 服务是否可用",
    "knowledge_ingest": "确认 path/url 可读且未被信任策略拒绝（URL 默认进 T3 隔离区）",
    "web_search": "SearXNG 未部署会走 local-lite 兜底；无结果时换 2~4 组不同角度关键词重试",
    "web_fetch": "抓取受 SSRF/robots/限速限制：确认 URL 可公开访问、正文是 HTML/文本",
    "code_pattern": "codebank 为空时先确认 <slm2-root>\\data\\codebank 目录与索引",
    "plugin_route": "插件目录过期时先调用 plugin_catalog 重建",
    "calc": "表达式必须是纯算术（Decimal 精确计算），复杂逻辑拆成多个 exprs",
    "file_probe": "路径不存在或不可读；先用绝对路径确认文件存在",
    "read_any": "文件可能是二进制/未知编码；先用 file_probe 探测再 read_any",
    "extract_strings": "仅支持二进制/文本文件；找不到目标字符串时放宽 patterns/min_len",
    "shell_triage": "提供 error_text 与 exit_code 才能得到准确分类与恢复策略",
}

#: 常用 pc 工具 -> 失败/安全拒绝时的提示。
PC_TOOL_HINTS: dict[str, str] = {
    "screen_screenshot": "截图失败检查桌面会话是否可用（远程/锁屏会话无法截图）",
    "screen_info": "屏幕信息依赖 Windows 桌面会话；无头环境不可用",
    "window_list": "窗口枚举为空可能没有可见顶层窗口或会话被隔离",
    "window_focus": "聚焦失败：确认目标窗口存在且未最小化（可用 window_list 查 hwnd）",
    "keyboard_type": "先 window_focus 且 verified=True，再输入；中文长文本用 method=clipboard",
    "keyboard_key": "危险组合键默认拒绝；普通组合键仍需先聚焦目标窗口",
    "mouse_click": "坐标必须在屏幕范围内；未知窗口不要盲点",
    "vision_inspect": "本地视觉端点不可用：确认 8082 服务与 image_path 有效",
    "pc_status": "检查 <slm2-root>\\sidecar\\pc_server 与桌面会话",
}


def server_specs() -> dict[str, dict[str, Any]]:
    """返回所有已配置 sidecar 的启动规格（含不可用的）。"""
    specs: dict[str, dict[str, Any]] = {}
    for name in paths.MCP_SERVERS:
        spec = paths.mcp_server_spec(name)
        if spec is not None:
            specs[name] = spec
    return specs


def available_servers() -> list[str]:
    """已安装可用的 sidecar 名列表（稳定顺序）。"""
    return [name for name in paths.MCP_SERVERS if paths.mcp_available(name)]


def server_status(*, probe: bool = False) -> list[dict[str, Any]]:
    """BridgeStatus 快照列表（默认不启动进程；probe=True 时对已启动连接 ping）。"""
    pool = client_mod.get_pool()
    statuses: list[dict[str, Any]] = []
    for item in pool.status():
        name = str(item.get("server", ""))
        available = bool(item.get("available"))
        running = bool(item.get("running"))
        detail = str(item.get("detail", ""))
        if probe and running:
            ping = pool.client(name)
            if ping is not None:
                ping_result = ping.ping()
                if not ping_result.get("ok"):
                    detail = f"ping 失败: {ping_result.get('error', '')}"
                    running = False
        status = BridgeStatus(
            server=name,
            available=available,
            running=running,
            tools=int(item.get("tools") or 0),
            detail=detail,
            last_error=str(item.get("last_error") or ""),
        )
        statuses.append(status.to_dict())
    return statuses


def status_summary() -> dict[str, Any]:
    """紧凑摘要（CLI/报告用）：可用与运行中的 server 名。"""
    statuses = server_status()
    return {
        "available": [item["server"] for item in statuses if item["available"]],
        "running": [item["server"] for item in statuses if item["running"]],
        "unavailable": [item["server"] for item in statuses if not item["available"]],
        "hints": dict(SERVER_HINTS),
    }


def ensure_bridge_dirs() -> None:
    """确保桥接缓存/截图目录存在（data/bridge/{cache/web,screenshots}）。"""
    for directory in paths.bridge_dirs():
        directory.mkdir(parents=True, exist_ok=True)


__all__ = [
    "PC_TOOL_HINTS",
    "SERVER_HINTS",
    "SLM_TOOL_HINTS",
    "available_servers",
    "ensure_bridge_dirs",
    "server_specs",
    "server_status",
    "status_summary",
]
