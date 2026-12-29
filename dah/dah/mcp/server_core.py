"""MCP server 核心：JSON-RPC 2.0 over stdio 的同步服务端循环（OWNED BY teammate: mcp-server）。

设计要点（与全系统一致：零第三方依赖、确定性、可测试）：
- **复用** `dah.mcp.protocol` 的编解码与消息构造，本文件不重写协议层；
- **顺序处理**：一个请求处理完再读下一条，工具绝不并发（保证确定性、可复现）；
- **stdout 只允许协议消息**：工具执行期间把 `sys.stdout` 重定向到内存缓冲，任何意外
  print 都转写到 stderr，避免污染 stdio 帧流（DSH/官方 SDK 会因此报解析错误）；
- **工具异常不中断会话**：异常统一转成 `isError=true` 的工具结果；协议级错误用
  JSON-RPC error（-32700/-32601/-32602/-32603）返回；
- 日志只走 stderr；EOF（客户端关闭 stdin）时正常退出。

对外接口：
    server = MCPServer(name="dah", version="0.1.0", instructions="...")
    server.register_tool(name, description, properties, required, handler)
    server.run(stdin=None, stdout=None) -> int        # 阻塞服务循环，EOF 返回 0
    server.tool_specs() / server.tool_names() / server.get_tool(name)

handler 约定：`handler(arguments: dict) -> dict`
- 返回 dict 即结构化数据；若含 `summary`（中文摘要字符串）则作为工具文本内容，
  否则自动 JSON 序列化为文本；
- 若返回 dict 含 `is_error: True`，则作为工具级错误结果返回（会话不中断）；
- handler 抛异常 → 自动转 isError（含异常类型与消息），traceback 写 stderr。
"""

from __future__ import annotations

import contextlib
import io
import json
import sys
import traceback
from dataclasses import dataclass
from typing import Any, BinaryIO, Callable

from .protocol import (
    DEFAULT_CAPABILITIES,
    INTERNAL_ERROR,
    INVALID_PARAMS,
    INVALID_REQUEST,
    METHOD_NOT_FOUND,
    PARSE_ERROR,
    MCPError,
    ProtocolError,
    error_response,
    initialize_result,
    is_response,
    read_message,
    text_result,
    tool_error,
    tool_spec,
    write_message,
)

#: 工具 handler 签名：入参 arguments dict，返回结构化 dict
Handler = Callable[[dict[str, Any]], dict[str, Any]]

#: 自动 JSON 文本的最大长度（防止把超大结果塞进上下文）
_MAX_TEXT_ITEMS = 8_000

#: 工具名允许的字符（MCP 工具名通常是 [A-Za-z0-9_-]）
_ALLOWED_NAME_CHARS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-")


@dataclass
class ToolEntry:
    """一个已注册的 MCP 工具：Schema + handler + 元信息。"""

    name: str
    description: str
    properties: dict[str, dict[str, Any]]
    required: list[str]
    handler: Handler

    @property
    def spec(self) -> dict[str, Any]:
        """生成 tools/list 条目（每次现算，保证与注册信息一致）。"""
        return tool_spec(self.name, self.description, self.properties, self.required)


def _format_tool_text(data: dict[str, Any]) -> str:
    """把工具返回的 dict 变成给模型看的文本：优先 summary，否则紧凑 JSON。"""
    summary = data.get("summary")
    if isinstance(summary, str) and summary.strip():
        return summary.strip()
    try:
        text = json.dumps(data, ensure_ascii=False, default=str)
    except (TypeError, ValueError):  # pragma: no cover - 防御
        text = str(data)
    if len(text) > _MAX_TEXT_ITEMS:
        text = text[:_MAX_TEXT_ITEMS] + "…"
    return text


class MCPServer:
    """确定性 MCP stdio server（顺序执行，工具可注册/可列举）。"""

    def __init__(
        self,
        *,
        name: str = "dah",
        version: str = "0.1.0",
        instructions: str = "",
        capabilities: dict[str, Any] | None = None,
        log_prefix: str = "[dah-mcp]",
    ) -> None:
        self.name = str(name)
        self.version = str(version)
        self.instructions = str(instructions)
        self.capabilities = capabilities or dict(DEFAULT_CAPABILITIES)
        self.log_prefix = str(log_prefix)
        self._tools: dict[str, ToolEntry] = {}
        self._initialized = False
        self._protocol_version: str = ""
        self._client_info: dict[str, Any] = {}

    # ------------------------------------------------------------------
    # 注册与列举
    # ------------------------------------------------------------------
    def register_tool(
        self,
        name: str,
        description: str,
        properties: dict[str, dict[str, Any]] | None = None,
        required: list[str] | tuple[str, ...] | None = None,
        handler: Handler | None = None,
    ) -> ToolEntry:
        """注册一个工具；名字非法/重复/缺 handler 时抛 ValueError（程序错误，不静默）。"""
        if handler is None:
            raise ValueError(f"工具 {name!r} 缺少 handler")
        if not isinstance(name, str) or not name or any(char not in _ALLOWED_NAME_CHARS for char in name):
            raise ValueError(f"非法工具名: {name!r}（只允许字母/数字/下划线/连字符）")
        if name in self._tools:
            raise ValueError(f"工具重复注册: {name!r}")
        if not isinstance(properties, dict):
            raise ValueError(f"工具 {name!r} 的 properties 必须是 dict")
        required_list = [str(item) for item in (required or [])]
        unknown_required = [item for item in required_list if item not in properties]
        if unknown_required:
            raise ValueError(f"工具 {name!r} 的 required 含未声明属性: {unknown_required}")
        entry = ToolEntry(
            name=name,
            description=str(description or ""),
            properties=dict(properties),
            required=required_list,
            handler=handler,
        )
        self._tools[name] = entry
        return entry

    def get_tool(self, name: str) -> ToolEntry | None:
        return self._tools.get(str(name))

    def tool_names(self) -> list[str]:
        """按注册顺序返回工具名（确定性）。"""
        return list(self._tools)

    def tool_specs(self) -> list[dict[str, Any]]:
        """按注册顺序返回 tools/list 条目（确定性）。"""
        return [entry.spec for entry in self._tools.values()]

    # ------------------------------------------------------------------
    # 日志（只写 stderr，绝不污染 stdout）
    # ------------------------------------------------------------------
    def _log(self, message: str) -> None:
        try:
            print(f"{self.log_prefix} {message}", file=sys.stderr, flush=True)
        except (ValueError, OSError):  # pragma: no cover - stderr 被关闭时静默
            pass

    @staticmethod
    def _reconfigure_stderr() -> None:
        """把 stderr 切到 UTF-8（Windows 默认 cp936 会把中文日志写乱）；失败静默跳过。

        只影响日志文本流，协议帧走 `sys.stdout.buffer` 的 UTF-8 字节，不受影响。
        """
        try:
            sys.stderr.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
        except (AttributeError, ValueError, OSError):
            pass

    # ------------------------------------------------------------------
    # 方法分发
    # ------------------------------------------------------------------
    def dispatch(self, message: dict[str, Any]) -> dict[str, Any] | None:
        """处理一条 JSON-RPC 消息，返回响应 dict；通知/客户端响应返回 None。"""
        if not isinstance(message, dict):
            return error_response(None, INVALID_REQUEST, "JSON-RPC 消息必须是对象")
        method = message.get("method")
        msg_id = message.get("id")
        has_id = "id" in message
        if not isinstance(method, str):
            if has_id:
                return error_response(msg_id, INVALID_REQUEST, "缺少字符串 method")
            if is_response(message):
                return None  # 客户端回给 server 的响应：server 未发起请求，忽略
            return None
        if not has_id:
            self._on_notification(method, message.get("params"))
            return None
        try:
            result = self._call_method(method, message.get("params"))
        except MCPError as exc:
            self._log(f"请求 {method} 失败: {exc.code} {exc.message}")
            return error_response(msg_id, exc.code, exc.message, exc.data)
        except Exception as exc:  # noqa: BLE001 - 协议循环不能因未预期异常退出
            traceback.print_exc(file=sys.stderr)
            return error_response(
                msg_id, INTERNAL_ERROR, f"服务端内部错误: {type(exc).__name__}: {exc}"
            )
        return {"jsonrpc": "2.0", "id": msg_id, "result": result}

    def _call_method(self, method: str, params: Any) -> Any:
        """执行一个请求方法，返回 result 对象；协议错误抛 MCPError。"""
        if method == "initialize":
            return self._on_initialize(params)
        if method == "ping":
            return {}
        if method == "tools/list":
            return {"tools": self.tool_specs()}
        if method == "tools/call":
            return self._on_tools_call(params)
        if method == "resources/list":
            return {"resources": []}
        if method == "resources/templates/list":
            return {"resourceTemplates": []}
        if method == "prompts/list":
            return {"prompts": []}
        if method == "logging/setLevel":
            return {}
        raise MCPError(f"未知方法: {method}", code=METHOD_NOT_FOUND, data={"method": method})

    def _on_notification(self, method: str, params: Any) -> None:
        """通知一律不回响应；只记录关键状态。"""
        if method == "notifications/initialized":
            self._initialized = True
            self._log("客户端完成初始化")
        elif method in ("notifications/cancelled", "notifications/roots/list_changed"):
            return
        else:
            self._log(f"忽略未知通知: {method}")

    def _on_initialize(self, params: Any) -> dict[str, Any]:
        """initialize：回显客户端 protocolVersion（不支持时回退默认版本）。"""
        if params is None:
            params = {}
        if not isinstance(params, dict):
            raise MCPError("initialize 的 params 必须是对象", code=INVALID_PARAMS)
        requested = params.get("protocolVersion")
        requested_version = requested if isinstance(requested, str) and requested else None
        result = initialize_result(
            self.name,
            self.version,
            protocol_version=requested_version,
            capabilities=self.capabilities,
            instructions=self.instructions,
        )
        self._initialized = True
        self._protocol_version = str(result["protocolVersion"])
        client_info = params.get("clientInfo")
        self._client_info = client_info if isinstance(client_info, dict) else {}
        client_name = str(self._client_info.get("name") or "unknown")
        self._log(
            f"initialize: client={client_name} requested={requested_version or '-'} "
            f"negotiated={self._protocol_version}"
        )
        return result

    def _on_tools_call(self, params: Any) -> dict[str, Any]:
        """tools/call：参数校验 → 执行 → 统一包装成工具结果（不抛到协议层）。"""
        if not isinstance(params, dict):
            raise MCPError("tools/call 的 params 必须是对象", code=INVALID_PARAMS)
        name = params.get("name")
        if not isinstance(name, str) or not name:
            raise MCPError("tools/call 缺少字符串 name", code=INVALID_PARAMS)
        arguments = params.get("arguments")
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            raise MCPError("tools/call 的 arguments 必须是对象", code=INVALID_PARAMS)

        entry = self._tools.get(name)
        if entry is None:
            return tool_error(
                f"未知工具: {name}（可用工具: {', '.join(self._tools)}）",
                data={"error": "unknown_tool", "tool": name, "available": list(self._tools)},
            )
        missing = [key for key in entry.required if key not in arguments]
        if missing:
            return tool_error(
                f"工具 {name} 缺少必需参数: {', '.join(missing)}",
                data={"error": "missing_arguments", "tool": name, "missing": missing},
            )
        try:
            data = self._invoke(entry, arguments)
        except MCPError as exc:
            return tool_error(f"工具 {name} 参数/执行错误: {exc.message}", data={"error": "mcp_error", "tool": name})
        except Exception as exc:  # noqa: BLE001 - 工具失败必须转 isError，不能打断会话
            traceback.print_exc(file=sys.stderr)
            return tool_error(
                f"工具 {name} 执行失败: {type(exc).__name__}: {exc}",
                data={
                    "error": "tool_exception",
                    "tool": name,
                    "exception": type(exc).__name__,
                    "message": str(exc),
                },
            )
        return self._tool_result(data)

    # ------------------------------------------------------------------
    # 结果包装（子类钩子：例如「工具组」只回单块文本，省 token）
    # ------------------------------------------------------------------
    def _tool_result(self, data: dict[str, Any]) -> dict[str, Any]:
        """把 handler 返回的 dict 包装成 tools/call 结果；子类可覆盖以裁剪输出。"""
        return text_result(
            _format_tool_text(data),
            is_error=bool(data.get("is_error")),
            data=data,
        )

    def _invoke(self, entry: ToolEntry, arguments: dict[str, Any]) -> dict[str, Any]:
        """执行 handler，并把任何意外的 stdout 输出转写到 stderr（保护协议流）。"""
        captured = io.StringIO()
        with contextlib.redirect_stdout(captured):
            output = entry.handler(dict(arguments))
        stray = captured.getvalue()
        if stray.strip():
            self._log(f"工具 {entry.name} 产生了意外 stdout 输出，已转写 stderr: {stray[:2000]}")
        if not isinstance(output, dict):
            return {"summary": f"工具 {entry.name} 返回了非 dict 结果：{type(output).__name__}", "value": output}
        return output

    # ------------------------------------------------------------------
    # 服务循环
    # ------------------------------------------------------------------
    def run(self, stdin: BinaryIO | None = None, stdout: BinaryIO | None = None) -> int:
        """阻塞服务循环：读 stdin 一行 → 处理 → 写 stdout；EOF 返回 0。"""
        self._reconfigure_stderr()
        reader = stdin if stdin is not None else sys.stdin.buffer
        writer = stdout if stdout is not None else sys.stdout.buffer
        self._log(f"启动 {self.name} v{self.version}，工具 {len(self._tools)} 个: {', '.join(self._tools)}")
        while True:
            try:
                message = read_message(reader)
            except ProtocolError as exc:
                self._log(f"协议错误（继续服务）: {exc.message}")
                try:
                    write_message(writer, error_response(None, PARSE_ERROR, exc.message))
                except (BrokenPipeError, OSError):
                    return 1
                continue
            except (BrokenPipeError, OSError):
                return 0
            if message is None:
                break
            response = self.dispatch(message)
            if response is None:
                continue
            try:
                write_message(writer, response)
            except (BrokenPipeError, OSError):
                self._log("stdout 已关闭（客户端断开）")
                return 0
        self._log("stdin EOF，退出")
        return 0


__all__ = ["Handler", "MCPServer", "ToolEntry"]
