"""OpenAI 兼容本地 HTTP 服务：SSE 流式输出 thinking（reasoning_content）+ 正文。

OWNED BY teammate: knowledge（task-18）。纯 stdlib：`http.server.ThreadingHTTPServer` +
手写 chunked SSE（每事件一个 chunk，结束 `0\\r\\n\\r\\n`），满足 pi-ai 的
`delta.reasoning_content` / `delta.content` / `finish_reason` / `[DONE]` 解析。

接口：
    GET  /health                    -> {ok, version, uptime_s, requests, provider:"dah"}
    GET  /v1/models | /models       -> {object:"list", data:[dah-core, dah-core-brief]}
    POST /v1/chat/completions       -> stream=true: SSE；stream=false: chat.completion JSON
    GET  /                          -> 服务说明（同为健康信息）

只监听本机（默认 127.0.0.1:8092，端口 0 表示随机端口，测试用）；忽略 Authorization；
请求日志默认写 `data/gateway_requests.jsonl`（可 `--log` 改、`--no-log` 关闭），只落
最后 user 文本前 200 字符，不落全量 prompt。
"""

from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .. import paths, util
from . import protocol
from .router import Responder, describe_routes

__all__ = [
    "DEFAULT_HOST",
    "DEFAULT_PORT",
    "GatewayConfig",
    "GatewayRequestLog",
    "GatewayServer",
    "create_server",
    "serve",
]

#: 默认监听地址（只本机）。
DEFAULT_HOST = "127.0.0.1"
#: 默认端口：8090 被本机 llama-server 占用，改用 8092（Lead 已确认空闲）。
DEFAULT_PORT = 8092
#: 请求日志默认文件名。
DEFAULT_LOG_NAME = "gateway_requests.jsonl"
#: 单请求最大 body（防止异常输入打满内存）。
MAX_BODY_BYTES = 4 * 1024 * 1024
#: prompt 预览截断长度（日志里不落全量 prompt）。
PROMPT_PREVIEW_CHARS = 200


# ---------------------------------------------------------------------------
# 配置 / 请求日志
# ---------------------------------------------------------------------------
@dataclass
class GatewayConfig:
    """服务配置（全部可覆盖，测试用 port=0 + 不写日志）。"""

    host: str = DEFAULT_HOST
    port: int = DEFAULT_PORT
    log_path: str = ""
    enable_log: bool = True
    #: 知识路由是否允许联网兜底（False = 只用本地 RAG；`--no-web`）。
    knowledge_web: bool = True
    responder: Responder | None = field(default=None)

    def resolved_log_path(self) -> Path | None:
        if not self.enable_log:
            return None
        if self.log_path:
            return Path(self.log_path)
        return paths.DATA_DIR / DEFAULT_LOG_NAME


class GatewayRequestLog:
    """追加式请求日志（JSONL；线程安全；写失败不阻塞响应）。"""

    def __init__(self, path: Path | None) -> None:
        self.path = Path(path) if path is not None else None
        self._lock = threading.Lock()
        self._closed = False

    def write(self, entry: dict[str, Any]) -> None:
        if self.path is None or self._closed:
            return
        try:
            with self._lock:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with self.path.open("a", encoding="utf-8", newline="\n") as handle:
                    handle.write(json.dumps(entry, ensure_ascii=False, default=str) + "\n")
        except OSError:  # pragma: no cover - 日志失败不影响服务
            return

    def close(self) -> None:
        self._closed = True


# ---------------------------------------------------------------------------
# HTTP server
# ---------------------------------------------------------------------------
class GatewayServer(ThreadingHTTPServer):
    """带配置/计数/日志的 ThreadingHTTPServer。"""

    daemon_threads = True
    allow_reuse_address = True
    block_on_close = False

    def __init__(self, config: GatewayConfig | None = None) -> None:
        self.config = config or GatewayConfig()
        self.host = str(self.config.host or DEFAULT_HOST)
        self.responder = self.config.responder or Responder(knowledge_web=self.config.knowledge_web)
        self.started_at = time.time()
        self.request_count = 0
        self._count_lock = threading.Lock()
        self.request_log = GatewayRequestLog(self.config.resolved_log_path())
        super().__init__((self.host, int(self.config.port)), GatewayHandler)

    # ---------------------------------------------------------------- 生命周期
    @property
    def port(self) -> int:
        return int(self.server_address[1])

    @property
    def base_url(self) -> str:
        """本服务 provider baseURL（OpenAI 兼容：`{base}/chat/completions`）。"""

        return f"http://{self.host}:{self.port}/v1"

    def bump_request(self) -> int:
        with self._count_lock:
            self.request_count += 1
            return self.request_count

    def health_payload(self) -> dict[str, Any]:
        from . import __version__

        return {
            "ok": True,
            "version": __version__,
            "uptime_s": round(time.time() - self.started_at, 3),
            "requests": int(self.request_count),
            "provider": "dah",
            "base_url": self.base_url,
            "routes": list(describe_routes().split(" → ")),
        }

    def write_log(self, entry: dict[str, Any]) -> None:
        self.request_log.write(entry)

    def close_log(self) -> None:
        self.request_log.close()


class GatewayHandler(BaseHTTPRequestHandler):
    """OpenAI 兼容路由（GET health/models，POST chat/completions）。"""

    protocol_version = "HTTP/1.1"
    server: GatewayServer

    # 静默默认 stderr 日志（服务自身写 JSONL 请求日志）
    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - 覆盖标准签名
        return None

    def handle_one_request(self) -> None:
        try:
            super().handle_one_request()
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
        except Exception:  # noqa: BLE001 - 单请求异常不应拖垮服务线程
            self.close_connection = True

    # ---------------------------------------------------------------- GET
    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler 约定
        path = _normalized_path(self.path)
        if path in ("/health", "/"):
            self._send_json(200, self.server.health_payload())
            return
        if path in ("/v1/models", "/models"):
            self._send_json(200, protocol.model_list())
            return
        self._send_json(404, protocol.error_payload(f"未知路径: {path}", error_type="not_found"))

    # ---------------------------------------------------------------- POST
    def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler 约定
        path = _normalized_path(self.path)
        if path not in ("/v1/chat/completions", "/chat/completions"):
            self._send_json(404, protocol.error_payload(f"未知路径: {path}", error_type="not_found"))
            return
        try:
            payload = self._read_json()
        except ValueError as exc:
            self._send_json(400, protocol.error_payload(str(exc)))
            return
        if not isinstance(payload, dict):
            self._send_json(400, protocol.error_payload("请求体必须是 JSON 对象"))
            return
        messages = payload.get("messages")
        if not isinstance(messages, list) or not messages:
            self._send_json(400, protocol.error_payload("messages 必须是非空数组"))
            return

        model = str(payload.get("model") or protocol.DEFAULT_MODEL)
        stream = bool(payload.get("stream"))
        reasoning_effort = str(payload.get("reasoning_effort") or "")
        user_text = protocol.last_user_text(messages)
        prompt_chars = len(user_text)
        started = time.perf_counter()
        self.server.bump_request()
        error = ""
        ok = True
        route = ""
        thought_count = 0
        response_chars = 0
        try:
            response = self.server.responder.respond(
                messages, model=model, reasoning_effort=reasoning_effort
            )
            route = response.route
            thought_count = len(response.thoughts)
            response_chars = len(response.content) + sum(len(item["detail"]) for item in response.thoughts)
            if stream:
                self._send_stream(response, prompt_chars=prompt_chars)
            else:
                self._send_completion(response, prompt_chars=prompt_chars)
        except (BrokenPipeError, ConnectionResetError):
            ok = False
            error = "client_disconnected"
            self.close_connection = True
        except Exception as exc:  # noqa: BLE001 - 业务异常返回 5xx，不泄露堆栈
            ok = False
            error = f"{type(exc).__name__}: {exc}"
            try:
                self._send_json(500, protocol.error_payload(error, error_type="server_error"))
            except (BrokenPipeError, ConnectionResetError):
                self.close_connection = True
        finally:
            self.server.write_log(
                {
                    "ts": util.now_iso(),
                    "model": model,
                    "route": route,
                    "stream": stream,
                    "prompt_chars": prompt_chars,
                    "response_chars": response_chars,
                    "thought_count": thought_count,
                    "ms": round((time.perf_counter() - started) * 1000, 3),
                    "ok": ok,
                    "error": error,
                    "prompt_preview": user_text[:PROMPT_PREVIEW_CHARS].replace("\n", " "),
                }
            )

    # ---------------------------------------------------------------- 响应
    def _read_json(self) -> Any:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except (TypeError, ValueError):
            length = 0
        if length <= 0:
            raise ValueError("请求体为空")
        if length > MAX_BODY_BYTES:
            raise ValueError(f"请求体超过上限 {MAX_BODY_BYTES} 字节")
        raw = self.rfile.read(length)
        try:
            return json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise ValueError(f"请求体不是合法 JSON: {exc}") from exc

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
        self.send_response(int(status))
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)
        self.wfile.flush()

    def _send_completion(self, response: Any, *, prompt_chars: int) -> None:
        request_id = protocol.completion_id("completion", response.model, response.content)
        created = int(time.time())
        usage = protocol.usage(
            prompt_chars,
            len(response.content) + sum(len(item["detail"]) for item in response.thoughts),
        )
        payload = protocol.completion_payload(
            response.model,
            response.content,
            request_id=request_id,
            created=created,
            usage_payload=usage,
        )
        self._send_json(200, payload)

    def _send_stream(self, response: Any, *, prompt_chars: int) -> None:
        request_id = protocol.completion_id("stream", response.model, response.content)
        created = int(time.time())
        thought_lines = protocol.format_thoughts(response.thoughts)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()

        self._write_chunk(protocol.sse(protocol.role_chunk(response.model, request_id=request_id, created=created)))
        for line in thought_lines:
            self._write_chunk(
                protocol.sse(
                    protocol.reasoning_chunk(response.model, line + "\n", request_id=request_id, created=created)
                )
            )
        for piece in protocol.split_content(response.content):
            self._write_chunk(
                protocol.sse(
                    protocol.content_chunk(response.model, piece, request_id=request_id, created=created)
                )
            )
        completion_chars = len(response.content) + sum(len(line) for line in thought_lines)
        usage = protocol.usage(prompt_chars, completion_chars)
        self._write_chunk(
            protocol.sse(
                protocol.finish_chunk(
                    response.model, request_id=request_id, created=created, usage_payload=usage
                )
            )
        )
        self._write_chunk(protocol.sse_done())
        self._write_chunk_end()
        self.close_connection = True

    def _write_chunk(self, data: bytes) -> None:
        frame = f"{len(data):X}\r\n".encode("ascii") + data + b"\r\n"
        self.wfile.write(frame)
        self.wfile.flush()

    def _write_chunk_end(self) -> None:
        self.wfile.write(b"0\r\n\r\n")
        self.wfile.flush()


# ---------------------------------------------------------------------------
# 工厂 / 启动
# ---------------------------------------------------------------------------
def create_server(config: GatewayConfig | None = None) -> GatewayServer:
    """创建（不启动）GatewayServer；config.port=0 时由系统分配端口。"""

    return GatewayServer(config)


def serve(config: GatewayConfig | None = None, **kwargs: Any) -> None:
    """启动服务（阻塞）：打印一行 listening JSON 后 serve_forever。"""

    resolved = config or GatewayConfig(**kwargs)
    server = create_server(resolved)
    print(
        json.dumps(
            {
                "event": "listening",
                "url": f"{server.base_url}/chat/completions",
                "base_url": server.base_url,
                "models": list(protocol.MODEL_IDS),
                "provider": "dah",
                "log": str(server.config.resolved_log_path() or ""),
            },
            ensure_ascii=False,
        ),
        flush=True,
    )
    try:
        server.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:  # pragma: no cover - 交互式退出
        pass
    finally:
        try:
            server.shutdown()
        except Exception:  # noqa: BLE001
            pass
        server.server_close()
        server.close_log()


def _normalized_path(raw_path: str) -> str:
    path = urlparse(raw_path).path or "/"
    if len(path) > 1 and path.endswith("/"):
        path = path.rstrip("/")
    return path or "/"
