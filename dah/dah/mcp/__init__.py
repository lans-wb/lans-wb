"""MCP（Model Context Protocol）支持：协议层 + 客户端 + 服务端。

- `protocol`：零依赖 JSON-RPC over stdio 编解码（client/server 共用）；
- 客户端（`dah.bridge.client`）：DAH 作为 MCP client 调本地 sidecar（slm/guard/pc）；
- 服务端（`dah.mcp_server`）：DAH 作为 MCP server 暴露给 DSH。
"""

from .protocol import (  # noqa: F401
    MCPError,
    ProtocolError,
    PROTOCOL_VERSION,
    SUPPORTED_PROTOCOL_VERSIONS,
    decode,
    encode,
    initialize_result,
    normalize_tool_result,
    prop,
    read_message,
    text_result,
    tool_error,
    tool_spec,
    write_message,
)

__all__ = [
    "MCPError",
    "ProtocolError",
    "PROTOCOL_VERSION",
    "SUPPORTED_PROTOCOL_VERSIONS",
    "decode",
    "encode",
    "initialize_result",
    "normalize_tool_result",
    "prop",
    "read_message",
    "text_result",
    "tool_error",
    "tool_spec",
    "write_message",
]
