"""DAH bridge：把本地 MCP sidecar（slm / guard / pc）接成 DAH 的确定性能力。

模块：
- `client`   ：MCPClient / MCPClientPool / mcp_call（JSON-RPC over stdio 长连接，复用 dah.mcp.protocol）
- `servers`  ：sidecar 规格/可用性探测/BridgeStatus 快照/工具提示
- `slm`      ：RAG 检索、知识入库、code pattern、插件路由、calc、文件探测、shell 归类
- `web`      ：多查询搜索、正文抓取、`research()` 确定性研究流水线（权威度排序 + 跨源一致 + gaps）
- `computer` ：pc 工具封装 + 危险键拒绝 + 聚焦校验 + 审计日志 + 截图落盘
- `design`   ：设计系统桥（直读 DSH 插件 dsh-ui-ux-pro-max 离线数据；recommend/css_vars/token_bundle）
- `visual`   ：视觉 QA（截图 → 本地 llama.cpp 多模态 8082 → ui_review；不可用时如实失败）

对外入口（Lead 注册 ToolRegistry / CLI 用）：
    bridge_status() -> list[dict]         # schemas.BridgeStatus.to_dict()
    bridge_summary() -> dict
    close_all() -> None
    warmup(servers=None) -> dict
    mcp_call(server, tool, **arguments) -> dict
    design_recommend / research / web_search / ui_review / capture ... 高层能力
    slm.* / web.* / computer.* / design.* / visual.* 中的封装函数（均为 dict 返回，
    失败 ok=False+error+hint）

硬约束：纯标准库；任何封装失败不抛异常；sidecar 不可用时明确 unavailable，绝不伪造结果。
"""

from __future__ import annotations

from typing import Any

from . import client, computer, design, servers, slm, visual, web
from .client import (
    MCPClient,
    MCPClientPool,
    close_all,
    get_pool,
    mcp_call,
    reset_pool,
    warmup,
)
from .design import css_vars, data_path, load_catalog, recommend, token_bundle
from .servers import available_servers, ensure_bridge_dirs, server_specs, server_status, status_summary
from .slm import rag_agent, rag_search, rag_status
from .visual import capture, capture_and_review, open_url, ui_review
from .web import research, web_fetch, web_search

#: 兼容 DSH 插件命名（design_recommend 与 design.recommend 同一实现；exec-gen/CLI 可直接注册）
design_recommend = recommend

__version__ = "1.2.0"

__all__ = [
    "__version__",
    "MCPClient",
    "MCPClientPool",
    "available_servers",
    "bridge_status",
    "bridge_summary",
    "capture",
    "capture_and_review",
    "close_all",
    "client",
    "computer",
    "css_vars",
    "data_path",
    "design",
    "design_recommend",
    "ensure_bridge_dirs",
    "get_pool",
    "load_catalog",
    "mcp_call",
    "open_url",
    "rag_agent",
    "rag_search",
    "rag_status",
    "recommend",
    "research",
    "reset_pool",
    "server_specs",
    "server_status",
    "servers",
    "slm",
    "status_summary",
    "token_bundle",
    "ui_review",
    "visual",
    "warmup",
    "web",
    "web_fetch",
    "web_search",
]


def bridge_status() -> list[dict[str, Any]]:
    """返回三个 sidecar 的 BridgeStatus 快照（不强行启动进程）。"""
    return server_status()


def bridge_summary() -> dict[str, Any]:
    """紧凑状态摘要（CLI `dah bridge` 用）：可用/运行中/不可用 + 提示。"""
    return status_summary()
