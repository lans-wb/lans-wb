"""MCP client：DAH 作为 MCP client 调本地 sidecar（slm / guard / pc）。

设计（与全系统一致：纯标准库、确定性、可测试）：
- 复用 `dah.mcp.protocol` 的 encode/decode/read_message/write_message/normalize_tool_result，
  **不另写编解码**；
- 长连接：一个 sidecar 一个子进程 + 读线程 + queue 分发响应（Windows 下不用 select）；
- 崩溃/超时恢复：进程 EOF 或单次调用超时后标记失效，下次调用自动重启；
- stderr 后台收集尾部（诊断 sidecar 启动失败/崩溃原因）；
- close 时先关 stdin，再 terminate，宽限期后按进程树 kill（Windows 用 taskkill /T /F）；
- 单次热调用（不含工具自身耗时）P50 < 50ms；进程启动成本只付一次。

公开 API：
    MCPClient(name="slm", ...)
        start() / ensure() / list_tools() / call(tool, arguments) / ping()
        alive / pid / stderr_tail / last_error / tool_names
        close() / restart() / 上下文管理器
    MCPClientPool(specs=None, env=None)
        client(name) / call(server, tool, arguments) / status() / close_all()
    get_pool() -> MCPClientPool       # 进程内单例
    mcp_call(server, tool, **arguments) -> dict

所有 public 方法都不抛异常：失败统一返回
    {"ok": False, "error": "...", "hint": "...", ...}
"""

from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import threading
import time
from collections import deque
from typing import Any

from .. import paths, util
from ..mcp import protocol

CLIENT_NAME = "dah-bridge"
CLIENT_VERSION = "1.0.0"

#: 默认单次工具调用超时（秒）；spec 未给时使用。
DEFAULT_TIMEOUT = 120.0
#: 握手超时上限（sidecar 首次 import 较重，允许更久，但不无限等）。
MAX_HANDSHAKE_TIMEOUT = 120.0
#: stderr 尾部保留行数。
STDERR_TAIL_LINES = 80
#: 进程终止宽限期（秒）。
TERMINATE_GRACE_SECONDS = 2.0

UNAVAILABLE_HINT = (
    "本地 MCP sidecar 不可用：检查 <slm2-root>\\sidecar 是否存在、DAH_SIDECAR_ROOT/DAH_PYTHON 环境变量是否正确；"
    "不要伪造检索/截图结果。"
)


def _empty_call(server: str, tool: str, error: str, *, hint: str = "", **extra: Any) -> dict[str, Any]:
    """构造失败调用结果（统一结构，测试/上层都按这个读）。"""
    payload: dict[str, Any] = {
        "ok": False,
        "server": server,
        "tool": tool,
        "text": "",
        "data": {},
        "error": error,
        "hint": hint,
        "duration_ms": 0,
    }
    payload.update(extra)
    return payload


class MCPClient:
    """单个 MCP sidecar 的长连接客户端（JSON-RPC over stdio）。"""

    def __init__(
        self,
        name: str,
        *,
        command: str | None = None,
        args: list[str] | None = None,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        timeout: float | None = None,
        handshake_timeout: float | None = None,
        max_restarts: int = 3,
        spec: dict[str, Any] | None = None,
    ) -> None:
        self.name = str(name or "").strip()
        self._explicit_spec = bool(command) or bool(isinstance(spec, dict) and spec.get("command"))
        resolved = dict(spec) if isinstance(spec, dict) else self._resolve_spec(command, args, cwd, timeout)
        self._command = str(resolved.get("command") or "")
        self._args = [str(item) for item in (resolved.get("args") or [])]
        self._cwd = str(resolved.get("cwd") or ".")
        self._timeout = float(resolved.get("timeout") or DEFAULT_TIMEOUT)
        self._spec_env = {str(key): str(value) for key, value in (resolved.get("env") or {}).items() if value is not None}
        self._env_overrides = dict(env or {})
        self._handshake_timeout = float(
            handshake_timeout or min(max(self._timeout, 10.0), MAX_HANDSHAKE_TIMEOUT)
        )
        self._max_restarts = max(0, int(max_restarts))

        self._proc: subprocess.Popen[bytes] | None = None
        self._reader: threading.Thread | None = None
        self._stderr_reader: threading.Thread | None = None
        self._pending: dict[int, queue.Queue[dict[str, Any] | None]] = {}
        self._pending_lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._alive = False
        self._closed = False
        self._starting = False
        self._next_id = 0
        self._notifications: deque[dict[str, Any]] = deque(maxlen=50)
        self._stderr_tail: deque[str] = deque(maxlen=STDERR_TAIL_LINES)
        self._stdout_diag: deque[str] = deque(maxlen=20)
        self.last_error = ""
        self.last_hint = ""
        self.restart_count = 0
        self.server_info: dict[str, Any] = {}
        self.startup_ms = 0
        self._tool_cache: list[dict[str, Any]] = []

    # ------------------------------------------------------------------
    # 规格 / 可用性
    # ------------------------------------------------------------------
    def _resolve_spec(
        self,
        command: str | None,
        args: list[str] | None,
        cwd: str | None,
        timeout: float | None,
    ) -> dict[str, Any]:
        if command:
            return {
                "command": command,
                "args": list(args or []),
                "cwd": cwd or str(paths.REPO_ROOT),
                "timeout": timeout or DEFAULT_TIMEOUT,
                "env": {},
            }
        spec = paths.mcp_server_spec(self.name)
        if spec is None:
            return {}
        resolved = dict(spec)
        if timeout is not None:
            resolved["timeout"] = timeout
        if cwd:
            resolved["cwd"] = cwd
        if args is not None:
            resolved["args"] = list(args)
        return resolved

    @property
    def available(self) -> bool:
        """解释器与启动命令存在（不启动进程）。"""
        if self._explicit_spec:
            return bool(self._command) and os.path.isfile(self._command)
        return paths.mcp_available(self.name)

    @property
    def alive(self) -> bool:
        return self._alive and self._proc is not None and self._proc.poll() is None

    @property
    def pid(self) -> int | None:
        return self._proc.pid if self._proc is not None else None

    @property
    def stderr_tail(self) -> list[str]:
        return list(self._stderr_tail)

    @property
    def diagnostics(self) -> list[str]:
        return list(self._stdout_diag)

    @property
    def tool_names(self) -> list[str]:
        return [str(item.get("name", "")) for item in self._tool_cache if item.get("name")]

    @property
    def command(self) -> list[str]:
        return [self._command, *self._args]

    # ------------------------------------------------------------------
    # 启动 / 握手
    # ------------------------------------------------------------------
    def start(self) -> dict[str, Any]:
        """启动 sidecar 并完成 initialize 握手；失败返回 ok=False（不抛异常）。"""
        if self.alive:
            return {"ok": True, "server": self.name, "pid": self.pid, "reused": True}
        if self._closed:
            return {"ok": False, "server": self.name, "error": "客户端已关闭", "hint": "重新创建 MCPClient 或 close_all 后再用 get_pool()"}
        if not self._command:
            self.last_error = f"未知 server: {self.name}"
            self.last_hint = UNAVAILABLE_HINT
            return {
                "ok": False,
                "server": self.name,
                "error": self.last_error,
                "hint": self.last_hint,
                "unavailable": True,
            }
        if not self._explicit_spec and not self.available:
            self.last_error = f"unavailable: {self.name} sidecar 未安装或不可用"
            self.last_hint = UNAVAILABLE_HINT
            return {"ok": False, "server": self.name, "error": self.last_error, "hint": self.last_hint, "unavailable": True}
        if self.restart_count > self._max_restarts:
            self.last_error = f"{self.name} 连续重启超过上限（{self._max_restarts}）"
            self.last_hint = "sidecar 反复崩溃：检查 stderr 尾部与 <slm2-root>\\sidecar 运行环境"
            return {"ok": False, "server": self.name, "error": self.last_error, "hint": self.last_hint}

        started = time.perf_counter()
        self._starting = True
        env = dict(os.environ)
        env.update(self._spec_env)
        env.update(self._env_overrides)
        env.setdefault("PYTHONIOENCODING", "utf-8")
        env.setdefault("PYTHONUTF8", "1")
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
        try:
            self._proc = subprocess.Popen(
                self.command,
                cwd=self._cwd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
                bufsize=0,
                creationflags=creationflags,
            )
        except (OSError, ValueError) as exc:
            self._starting = False
            self.last_error = f"启动 {self.name} 失败: {type(exc).__name__}: {exc}"
            self.last_hint = UNAVAILABLE_HINT
            return {"ok": False, "server": self.name, "error": self.last_error, "hint": self.last_hint}

        self._alive = True
        self._stderr_tail.clear()
        self._stdout_diag.clear()
        self._reader = threading.Thread(target=self._read_loop, name=f"mcp-{self.name}-reader", daemon=True)
        self._reader.start()
        self._stderr_reader = threading.Thread(
            target=self._stderr_loop, name=f"mcp-{self.name}-stderr", daemon=True
        )
        self._stderr_reader.start()

        handshake = self._handshake()
        self._starting = False
        if not handshake.get("ok"):
            self._write_error(str(handshake.get("error") or "handshake failed"))
            self._kill_process_tree()
            return {
                "ok": False,
                "server": self.name,
                "error": f"initialize 握手失败: {handshake.get('error')}",
                "hint": (handshake.get("hint") or "") or self._startup_hint(),
                "stderr_tail": self.stderr_tail[-10:],
            }
        self.server_info = dict(handshake.get("server_info") or {})
        self.startup_ms = int((time.perf_counter() - started) * 1000)
        self.restart_count = 0
        self.last_error = ""
        self.last_hint = ""
        return {
            "ok": True,
            "server": self.name,
            "pid": self.pid,
            "startup_ms": self.startup_ms,
            "server_info": self.server_info,
        }

    def ensure(self) -> bool:
        """确保连接可用（懒启动/自动重启），返回是否可用。"""
        if self.alive:
            return True
        if self._closed:
            return False
        result = self.start()
        return bool(result.get("ok"))

    def restart(self) -> dict[str, Any]:
        """强制重启（关闭进程树后重新握手）。"""
        self.restart_count += 1
        self._kill_process_tree()
        return self.start()

    def _startup_hint(self) -> str:
        tail = " | ".join(self.stderr_tail[-5:])
        return f"检查 sidecar 是否能独立启动（stderr 尾部: {tail or '空'}）"

    def _handshake(self) -> dict[str, Any]:
        payload = {
            "protocolVersion": protocol.PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": CLIENT_NAME, "version": CLIENT_VERSION},
        }
        response = self._exchange("initialize", payload, timeout=self._handshake_timeout)
        if not response.get("ok"):
            return {"ok": False, "error": response.get("error"), "hint": response.get("hint")}
        result = response.get("result") or {}
        self._send_notification("notifications/initialized", {})
        return {"ok": True, "server_info": result.get("serverInfo") or {}, "result": result}

    # ------------------------------------------------------------------
    # 工具调用
    # ------------------------------------------------------------------
    def list_tools(self, *, refresh: bool = False) -> list[dict[str, Any]]:
        """tools/list（结果缓存；失败返回空列表并记录 last_error）。"""
        if self._tool_cache and not refresh:
            return list(self._tool_cache)
        response = self._request("tools/list", {}, timeout=self._timeout)
        if not response.get("ok"):
            return []
        result = response.get("result") or {}
        tools = result.get("tools") if isinstance(result, dict) else None
        self._tool_cache = [item for item in (tools or []) if isinstance(item, dict)]
        return list(self._tool_cache)

    def call(
        self,
        tool: str,
        arguments: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """调用一个 MCP 工具并归一化结果；失败/超时/崩溃均返回 ok=False，不抛异常。"""
        tool_name = str(tool or "").strip()
        if not tool_name:
            return _empty_call(self.name, "", "工具名为空", hint="检查调用方传入的 tool 参数")
        started = time.perf_counter()
        if not self.ensure():
            return _empty_call(
                self.name,
                tool_name,
                self.last_error or f"unavailable: {self.name} sidecar 不可用",
                hint=self.last_hint or UNAVAILABLE_HINT,
                unavailable=not self.available,
            )
        call_timeout = float(timeout or self._timeout)
        response = self._exchange(
            "tools/call",
            {"name": tool_name, "arguments": arguments or {}},
            timeout=call_timeout,
        )
        duration_ms = int((time.perf_counter() - started) * 1000)
        if not response.get("ok"):
            return _empty_call(
                self.name,
                tool_name,
                str(response.get("error") or "调用失败"),
                hint=str(response.get("hint") or ""),
                duration_ms=duration_ms,
                restarted=bool(response.get("restarted")),
                stderr_tail=self.stderr_tail[-5:],
            )
        normalized = protocol.normalize_tool_result(response.get("result") or {})
        payload = {
            "ok": bool(normalized.get("ok")),
            "server": self.name,
            "tool": tool_name,
            "text": normalized.get("text", ""),
            "data": normalized.get("data", {}),
            "error": normalized.get("error", ""),
            "hint": "",
            "duration_ms": duration_ms,
            "stderr_tail": self.stderr_tail[-5:],
        }
        if not payload["ok"] and not payload["error"]:
            payload["error"] = f"工具 {tool_name} 返回 isError=true"
        return payload

    def ping(self) -> dict[str, Any]:
        """MCP ping（用于健康检查）。"""
        response = self._request("ping", {}, timeout=min(self._timeout, 10.0))
        return {"ok": bool(response.get("ok")), "server": self.name, "error": response.get("error", "")}

    # ------------------------------------------------------------------
    # 协议收发
    # ------------------------------------------------------------------
    def _request(self, method: str, params: dict[str, Any], *, timeout: float) -> dict[str, Any]:
        """发请求并等响应；返回 {"ok":bool,"result"/"error"}。"""
        if not self.alive:
            return {"ok": False, "error": "连接未建立", "hint": UNAVAILABLE_HINT}
        response = self._exchange(method, params, timeout=timeout)
        if response.get("ok"):
            return {"ok": True, "result": response.get("result") or {}}
        return {
            "ok": False,
            "error": response.get("error", ""),
            "hint": response.get("hint", ""),
            "restarted": response.get("restarted", False),
        }

    def _exchange(self, method: str, params: dict[str, Any], *, timeout: float) -> dict[str, Any]:
        """发送 JSON-RPC 请求并等待对应 id 的响应（含超时后的失效处理）。"""
        with self._pending_lock:
            msg_id = self._next_id
            self._next_id += 1
            slot: queue.Queue[dict[str, Any] | None] = queue.Queue(maxsize=1)
            self._pending[msg_id] = slot
        message = protocol.request(msg_id, method, params)
        try:
            with self._write_lock:
                if self._proc is None or self._proc.stdin is None:
                    raise OSError("stdin 不可用")
                protocol.write_message(self._proc.stdin, message)
        except (OSError, ValueError, protocol.ProtocolError) as exc:
            self._unregister(msg_id)
            self._mark_dead(f"写入失败: {type(exc).__name__}: {exc}")
            return {"ok": False, "error": f"sidecar 写入失败: {exc}", "hint": self._startup_hint()}
        try:
            response = slot.get(timeout=max(0.1, float(timeout)))
        except queue.Empty:
            self._unregister(msg_id)
            self._mark_dead(f"{method} 超时（>{timeout}s）")
            self.restart_count += 1
            restarted = self.restart() if not self._starting else {"ok": False}
            return {
                "ok": False,
                "error": f"{method} 超时（>{timeout:g}s），连接已重启",
                "hint": "调大 timeout 或检查 sidecar 是否卡死（stderr 尾部有线索）",
                "restarted": bool(restarted.get("ok")),
            }
        if response is None:
            self._unregister(msg_id)
            error = self.last_error or "sidecar EOF（进程已退出）"
            restarted = self.restart() if (not self._closed and not self._starting) else {"ok": False}
            return {
                "ok": False,
                "error": error,
                "hint": "sidecar 崩溃：下次调用自动重启；若反复崩溃检查 stderr 尾部",
                "restarted": bool(restarted.get("ok")),
            }
        self._unregister(msg_id)
        if "error" in response:
            error = response.get("error") or {}
            message_text = str(error.get("message") or error) if isinstance(error, dict) else str(error)
            return {"ok": False, "error": f"MCP 错误: {message_text}", "hint": ""}
        return {"ok": True, "result": response.get("result") or {}}

    def _send_notification(self, method: str, params: dict[str, Any]) -> None:
        try:
            with self._write_lock:
                if self._proc is not None and self._proc.stdin is not None:
                    protocol.write_message(self._proc.stdin, protocol.notification(method, params))
        except (OSError, ValueError, protocol.ProtocolError):
            pass

    def _unregister(self, msg_id: int) -> None:
        with self._pending_lock:
            self._pending.pop(msg_id, None)

    # ------------------------------------------------------------------
    # 读线程 / stderr
    # ------------------------------------------------------------------
    def _read_loop(self) -> None:
        stream = self._proc.stdout if self._proc is not None else None
        try:
            while True:
                if stream is None:
                    break
                try:
                    message = protocol.read_message(stream)
                except protocol.ProtocolError as exc:
                    # sidecar 可能往 stdout 打非 JSON 日志：记录诊断但不中断连接
                    self._stdout_diag.append(str(exc))
                    continue
                except (OSError, ValueError):
                    break
                if message is None:
                    break
                self._dispatch(message)
        finally:
            self._mark_dead("sidecar EOF（进程已退出）")

    def _dispatch(self, message: dict[str, Any]) -> None:
        if protocol.is_response(message):
            msg_id = message.get("id")
            try:
                key = int(msg_id)  # type: ignore[arg-type]
            except (TypeError, ValueError):
                return
            with self._pending_lock:
                slot = self._pending.get(key)
            if slot is not None:
                try:
                    slot.put_nowait(message)
                except queue.Full:  # pragma: no cover - 防御
                    pass
            return
        if protocol.is_notification(message):
            self._notifications.append(message)

    def _stderr_loop(self) -> None:
        stream = self._proc.stderr if self._proc is not None else None
        if stream is None:
            return
        try:
            for raw in iter(stream.readline, b""):
                line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                if line:
                    self._stderr_tail.append(line[:600])
        except (OSError, ValueError):
            return

    def _mark_dead(self, reason: str) -> None:
        if not self._alive:
            return
        self._alive = False
        self.last_error = reason
        self.last_hint = "sidecar 崩溃/EOF：下次调用自动重启；反复崩溃检查 stderr 尾部"
        with self._pending_lock:
            slots = list(self._pending.values())
            self._pending.clear()
        for slot in slots:
            try:
                slot.put_nowait(None)
            except queue.Full:  # pragma: no cover - 防御
                pass

    def _write_error(self, message: str) -> None:
        self.last_error = message

    # ------------------------------------------------------------------
    # 关闭 / 清理
    # ------------------------------------------------------------------
    def close(self) -> None:
        """关闭连接：关 stdin → terminate → 宽限后按进程树 kill。"""
        self._closed = True
        proc = self._proc
        self._mark_dead("客户端关闭")
        if proc is None:
            self._alive = False
            return
        try:
            if proc.stdin is not None:
                try:
                    proc.stdin.close()
                except (OSError, ValueError):
                    pass
            if proc.poll() is None:
                proc.terminate()
            try:
                proc.wait(timeout=TERMINATE_GRACE_SECONDS)
            except subprocess.TimeoutExpired:
                pass
        except (OSError, ValueError):
            pass
        if proc.poll() is None:
            self._kill_process_tree()
        self._proc = None
        self._reader = None
        self._stderr_reader = None

    def _kill_process_tree(self) -> None:
        """杀进程树（Windows taskkill /T /F；其它平台 killpg/kill）。"""
        proc = self._proc
        if proc is None:
            self._alive = False
            return
        try:
            if proc.poll() is None:
                if sys.platform == "win32":
                    subprocess.run(
                        ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                        capture_output=True,
                        timeout=10,
                        check=False,
                    )
                else:  # pragma: no cover - 本机是 Windows
                    try:
                        os.killpg(os.getpgid(proc.pid), 9)
                    except (AttributeError, OSError):
                        proc.kill()
            try:
                proc.wait(timeout=TERMINATE_GRACE_SECONDS)
            except subprocess.TimeoutExpired:  # pragma: no cover - 防御
                proc.kill()
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
        finally:
            self._alive = False
            for stream in (proc.stdout, proc.stderr):
                try:
                    if stream is not None:
                        stream.close()
                except (OSError, ValueError):
                    pass
            self._proc = None

    # ------------------------------------------------------------------
    # 上下文管理器
    # ------------------------------------------------------------------
    def __enter__(self) -> "MCPClient":
        self.start()
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def __repr__(self) -> str:  # pragma: no cover - 调试用
        state = "alive" if self.alive else "closed"
        return f"MCPClient(name={self.name!r}, {state}, pid={self.pid})"


class MCPClientPool:
    """多 server 连接池：按名字复用长连接、懒启动、健康检查、统一关闭。

    `specs` 可覆盖默认 sidecar 规格（测试注入 fake MCP server 时用）：
        {"fake": {"command": sys.executable, "args": ["fake_server.py"], "cwd": "/tmp", "timeout": 10}}
    """

    def __init__(self, specs: dict[str, dict[str, Any]] | None = None, *, env: dict[str, str] | None = None) -> None:
        self._specs = dict(specs or {})
        self._env = dict(env or {})
        self._clients: dict[str, MCPClient] = {}
        self._lock = threading.Lock()

    def client(self, name: str, *, create: bool = True) -> MCPClient | None:
        """返回（必要时创建，不启动）指定 server 的客户端。"""
        key = str(name or "").strip()
        with self._lock:
            client = self._clients.get(key)
            if client is not None:
                return client
            if not create:
                return None
            spec = self._specs.get(key)
            if spec is not None:
                client = MCPClient(key, spec=spec, env=self._env)
            else:
                client = MCPClient(key, env=self._env)
            self._clients[key] = client
            return client

    def call(self, server: str, tool: str, arguments: dict[str, Any] | None = None, *, timeout: float | None = None) -> dict[str, Any]:
        """调用指定 server 的工具；sidecar 不可用/启动失败返回 ok=False + unavailable。"""
        client = self.client(server)
        if client is None:
            return _empty_call(server, tool, f"unavailable: 未知 server {server!r}", hint=UNAVAILABLE_HINT, unavailable=True)
        return client.call(tool, arguments or {}, timeout=timeout)

    def status(self) -> list[dict[str, Any]]:
        """连接池状态（不强行启动进程）。"""
        names = list(dict.fromkeys([*self._specs.keys(), *paths.MCP_SERVERS.keys()]))
        result: list[dict[str, Any]] = []
        for name in names:
            client = self.client(name, create=False)
            available = client.available if client is not None else paths.mcp_available(name)
            running = bool(client.alive) if client is not None else False
            tools = len(client.tool_names) if client is not None else 0
            detail = ""
            last_error = ""
            if client is not None:
                detail = "running" if running else ("available" if available else "unavailable")
                last_error = client.last_error
            elif available:
                detail = "available（未启动）"
            else:
                detail = "unavailable"
            result.append(
                {
                    "server": name,
                    "available": bool(available),
                    "running": running,
                    "tools": int(tools),
                    "detail": detail,
                    "last_error": last_error,
                }
            )
        return result

    def health_check(self) -> dict[str, bool]:
        """对已启动的连接做 ping（不启动新进程）。"""
        checks: dict[str, bool] = {}
        with self._lock:
            clients = list(self._clients.items())
        for name, client in clients:
            if client.alive:
                checks[name] = bool(client.ping().get("ok"))
        return checks

    def close_all(self) -> None:
        """关闭所有连接（进程树清理）。"""
        with self._lock:
            clients = list(self._clients.values())
            self._clients.clear()
        for client in clients:
            try:
                client.close()
            except Exception:  # noqa: BLE001 - close 永不抛出
                continue


_POOL: MCPClientPool | None = None
_POOL_LOCK = threading.Lock()


def get_pool() -> MCPClientPool:
    """进程内单例连接池。"""
    global _POOL
    with _POOL_LOCK:
        if _POOL is None:
            _POOL = MCPClientPool()
        return _POOL


def reset_pool() -> MCPClientPool:
    """关闭并重建单例（测试/换环境用）。"""
    global _POOL
    close_all()
    with _POOL_LOCK:
        _POOL = MCPClientPool()
        return _POOL


def mcp_call(server: str, tool: str, **arguments: Any) -> dict[str, Any]:
    """便捷函数：`mcp_call("slm", "rag_status")`。"""
    return get_pool().call(server, tool, arguments or {})


def close_all() -> None:
    """关闭单例连接池里的全部 sidecar 进程。"""
    pool = _POOL
    if pool is not None:
        pool.close_all()


def warmup(servers: list[str] | None = None) -> dict[str, Any]:
    """预热启动指定 server（默认全部可用 sidecar），返回每个的启动结果。"""
    pool = get_pool()
    names = servers or [name for name in paths.MCP_SERVERS if paths.mcp_available(name)]
    results: dict[str, Any] = {}
    for name in names:
        client = pool.client(name)
        if client is None:
            results[name] = {"ok": False, "error": "unknown server"}
            continue
        started = time.perf_counter()
        result = client.start()
        result["duration_ms"] = int((time.perf_counter() - started) * 1000)
        results[name] = result
    return results


__all__ = [
    "CLIENT_NAME",
    "CLIENT_VERSION",
    "DEFAULT_TIMEOUT",
    "MAX_HANDSHAKE_TIMEOUT",
    "UNAVAILABLE_HINT",
    "MCPClient",
    "MCPClientPool",
    "close_all",
    "get_pool",
    "mcp_call",
    "reset_pool",
    "warmup",
]
