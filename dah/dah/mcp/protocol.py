"""最小 MCP 协议层：JSON-RPC 2.0 over stdio（换行分隔 JSON）。

设计目标（与全系统一致）：**零依赖、确定性、可测试**。
- 不引入官方 `mcp` SDK（venv 里虽然有），保证任何 Python 3.10+ 都能跑；
- 只实现 DSH / Claude Desktop / 官方 SDK 都会用的核心方法：
  initialize / notifications/initialized / ping / tools/list / tools/call /
  resources/list / prompts/list；
- 同一份编解码同时服务 **client（bridge 调本地 sidecar）** 与 **server（DAH 给 DSH 调）**，
  两边协议必须由 tests/test_mcp_protocol.py 与真实 SDK 对测。

本文件 OWNED BY Lead：client / server 改动必须同步本文件与测试。
"""

from __future__ import annotations

import json
from typing import Any, BinaryIO, Iterable

JSONRPC_VERSION = "2.0"

#: 服务端在 initialize 里回给客户端的协议版本；客户端请求的版本若在支持列表内则原样回显。
PROTOCOL_VERSION = "2025-06-18"
SUPPORTED_PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")

DEFAULT_CAPABILITIES: dict[str, Any] = {"tools": {"listChanged": False}}

#: 单行 JSON 上限（防止恶意/异常输入把内存打满）。
MAX_LINE_BYTES = 8 * 1024 * 1024

# JSON-RPC 错误码
PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603


class MCPError(Exception):
    """协议/业务错误；server 会把它转成 JSON-RPC error 或 isError 工具结果。"""

    def __init__(self, message: str, *, code: int = INTERNAL_ERROR, data: Any = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data


class ProtocolError(MCPError):
    """编解码/帧格式错误。"""


# ---------------------------------------------------------------------------
# 编解码
# ---------------------------------------------------------------------------
def encode(message: dict[str, Any]) -> bytes:
    """编码为一行 UTF-8 JSON（不带缩进，性能优先）。"""
    try:
        text = json.dumps(message, ensure_ascii=False, separators=(",", ":"), default=str)
    except (TypeError, ValueError) as exc:  # pragma: no cover - 防御
        raise ProtocolError(f"无法编码消息: {exc}", code=INTERNAL_ERROR) from exc
    return text.encode("utf-8") + b"\n"


def decode(line: bytes | str) -> dict[str, Any]:
    """解码一行 JSON；空行/非对象直接报协议错误。"""
    if isinstance(line, bytes):
        try:
            text = line.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ProtocolError(f"消息不是合法 UTF-8: {exc}") from exc
    else:
        text = line
    text = text.strip()
    if not text:
        raise ProtocolError("空消息")
    if len(text.encode("utf-8")) > MAX_LINE_BYTES:
        raise ProtocolError("消息超过大小上限")
    try:
        message = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ProtocolError(f"JSON 解析失败: {exc}") from exc
    if not isinstance(message, dict):
        raise ProtocolError("JSON-RPC 消息必须是对象")
    return message


def read_message(stream: BinaryIO) -> dict[str, Any] | None:
    """从二进制流读一行消息；EOF 返回 None。"""
    raw = stream.readline(MAX_LINE_BYTES + 1)
    if not raw:
        return None
    if len(raw) > MAX_LINE_BYTES:
        raise ProtocolError("消息超过大小上限")
    if raw.strip() == b"":
        return read_message(stream)
    return decode(raw)


def write_message(stream: BinaryIO, message: dict[str, Any]) -> None:
    """写一行消息并 flush（stdio 必须立即刷出，否则客户端会阻塞）。"""
    stream.write(encode(message))
    stream.flush()


# ---------------------------------------------------------------------------
# 消息构造
# ---------------------------------------------------------------------------
def request(msg_id: int | str, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    message: dict[str, Any] = {"jsonrpc": JSONRPC_VERSION, "id": msg_id, "method": method}
    if params is not None:
        message["params"] = params
    return message


def notification(method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    message: dict[str, Any] = {"jsonrpc": JSONRPC_VERSION, "method": method}
    if params is not None:
        message["params"] = params
    return message


def response(msg_id: int | str | None, result: Any) -> dict[str, Any]:
    return {"jsonrpc": JSONRPC_VERSION, "id": msg_id, "result": result}


def error_response(
    msg_id: int | str | None,
    code: int,
    message: str,
    data: Any = None,
) -> dict[str, Any]:
    error: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        error["data"] = data
    return {"jsonrpc": JSONRPC_VERSION, "id": msg_id, "error": error}


def is_request(message: dict[str, Any]) -> bool:
    return "method" in message and "id" in message


def is_notification(message: dict[str, Any]) -> bool:
    return "method" in message and "id" not in message


def is_response(message: dict[str, Any]) -> bool:
    return "id" in message and ("result" in message or "error" in message)


# ---------------------------------------------------------------------------
# initialize / 工具描述
# ---------------------------------------------------------------------------
def initialize_result(
    server_name: str,
    server_version: str = "1.2.0",
    *,
    protocol_version: str | None = None,
    capabilities: dict[str, Any] | None = None,
    instructions: str = "",
) -> dict[str, Any]:
    """构造 initialize 响应；回显客户端版本以保证兼容。"""
    version = protocol_version or PROTOCOL_VERSION
    if version not in SUPPORTED_PROTOCOL_VERSIONS:
        version = PROTOCOL_VERSION
    result: dict[str, Any] = {
        "protocolVersion": version,
        "capabilities": capabilities or DEFAULT_CAPABILITIES,
        "serverInfo": {"name": server_name, "version": server_version},
    }
    if instructions:
        result["instructions"] = instructions
    return result


def prop(
    kind: str = "string",
    description: str = "",
    *,
    enum: Iterable[Any] | None = None,
    default: Any = None,
    items: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """生成一个 JSON Schema 属性（够用即可，不追求完整规范）。"""
    schema: dict[str, Any] = {"type": kind}
    if description:
        schema["description"] = description
    if enum is not None:
        schema["enum"] = list(enum)
    if default is not None:
        schema["default"] = default
    if items is not None:
        schema["items"] = items
    return schema


def tool_spec(
    name: str,
    description: str,
    properties: dict[str, dict[str, Any]] | None = None,
    required: Iterable[str] = (),
) -> dict[str, Any]:
    """生成 MCP tools/list 条目。"""
    schema: dict[str, Any] = {
        "type": "object",
        "properties": properties or {},
        "additionalProperties": False,
    }
    required_list = list(required)
    if required_list:
        schema["required"] = required_list
    return {"name": name, "description": description, "inputSchema": schema}


def text_result(text: str, *, is_error: bool = False, data: Any = None) -> dict[str, Any]:
    """构造 tools/call 结果；data 同时进 structuredContent 与第二个文本块（兼容旧客户端）。"""
    content: list[dict[str, Any]] = [{"type": "text", "text": text}]
    result: dict[str, Any] = {"content": content, "isError": bool(is_error)}
    if data is not None:
        result["structuredContent"] = data
        try:
            extra = json.dumps(data, ensure_ascii=False, separators=(",", ":"), default=str)
        except (TypeError, ValueError):  # pragma: no cover - 防御
            extra = str(data)
        content.append({"type": "text", "text": extra})
    return result


def normalize_tool_result(result: dict[str, Any], *, limit: int = 20_000) -> dict[str, Any]:
    """把 tools/call 结果归一化为 bridge/测试好用的结构。"""
    ok = not bool(result.get("isError"))
    texts = [
        str(item.get("text", ""))
        for item in result.get("content", [])
        if isinstance(item, dict) and item.get("type") == "text"
    ]
    text = "\n".join(texts)
    structured = result.get("structuredContent")
    if structured is None and len(texts) >= 2:
        try:
            structured = json.loads(texts[-1])
        except (json.JSONDecodeError, TypeError):
            structured = None
    error = ""
    if not ok:
        error = text.strip() or "工具返回 isError=true"
    return {
        "ok": ok,
        "text": text[:limit],
        "data": structured if isinstance(structured, (dict, list)) else {},
        "error": error,
        "raw": result,
    }


def tool_error(message: str, *, data: Any = None) -> dict[str, Any]:
    """server 内部把异常转成工具级错误（不中断会话）。"""
    return text_result(message, is_error=True, data=data)


__all__ = [
    "JSONRPC_VERSION",
    "PROTOCOL_VERSION",
    "SUPPORTED_PROTOCOL_VERSIONS",
    "DEFAULT_CAPABILITIES",
    "MAX_LINE_BYTES",
    "PARSE_ERROR",
    "INVALID_REQUEST",
    "METHOD_NOT_FOUND",
    "INVALID_PARAMS",
    "INTERNAL_ERROR",
    "MCPError",
    "ProtocolError",
    "encode",
    "decode",
    "read_message",
    "write_message",
    "request",
    "notification",
    "response",
    "error_response",
    "is_request",
    "is_notification",
    "is_response",
    "initialize_result",
    "prop",
    "tool_spec",
    "text_result",
    "normalize_tool_result",
    "tool_error",
]
