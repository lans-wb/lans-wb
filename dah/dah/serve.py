"""DAH 本机 HTTP 分发服务：`POST /dispatch` → `dah.toolgroup` 的确定性内核。

用途（契约 `docs/WEB_PROVIDER.md` §2）：DSH 的 `web_search` / `web_fetch` 经
`~/.dsh/plugins/dah-web.js` 调到这里，**复用**现有 32 个 action，不改 DAH 语义，
模型看到的工具名/参数/输出完全不变。所以本文件只做"传输 + 鉴权 + 序列化 + 日志"，
一行业务逻辑都不重复实现。

接口：
    GET  /health    -> {ok, service, version, actions, pid, fingerprint, uptime_s, requests}
    POST /dispatch  -> {ok, payload}
                       payload = 执行内核原样 dict（ok / conclusion / key / evidence / next / data）
                       请求体 {"action": "net", "task": "", "params": {...}, "budget_tokens": 4000}
                       请求头 x-dah-token: <data/serve_token.txt 里的 token>

硬约束（照契约逐条落）：
- 只监听 `127.0.0.1`（默认 8093；`--port 0` 随机端口，测试用）；
- token：首启 `secrets.token_hex(16)`（32 字符）写 `data/serve_token.txt`，已存在就复用；
  比较用 `secrets.compare_digest`（**不做** startswith/长度短路，前缀相同的错 token 必须 401）；
- 请求日志 `data/serve_requests.jsonl`：每行 `{ts, action, sub, ok, ms, chars}`——
  **不落 params 全文**（query 可能很长/含隐私），只落"输入文本长度"；
- 序列化统一 `json.dumps(..., ensure_ascii=False, default=str)`；**任何**序列化失败都退回
  可读错误对象（绝不 500、绝不裸断连接）——provider 宁可拿到 `ok:false` 也不能拿到裸 EOF；
- 启动即预热 `import dah.toolgroup`（首次 import 有可观开销，别让第一个真实 web 请求承担）；
- `--stop` 读 `data/serve.pid`（Windows 用 `taskkill /PID`，POSIX 用 SIGTERM）；
  重启前没清掉的陈旧 pid 文件按"已退出"处理，不谎报成功。

CLI：
    python -m dah.serve [--port 8093] [--host 127.0.0.1] [--quiet] [--print-token] [--stop]
    `--print-token` 只打印 token 后退出（不启动服务，方便脚本/人工取值）。
    `--quiet` 关掉逐请求的 stderr 行（JSONL 请求日志照写）。
"""

from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import secrets
import signal
import socket
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Sequence
from urllib.parse import urlparse

from . import paths

__all__ = [
    "DEFAULT_HOST",
    "DEFAULT_PORT",
    "SERVE_VERSION",
    "ServeConfig",
    "ServeServer",
    "create_server",
    "ensure_token",
    "main",
    "pid_path",
    "requests_log_path",
    "serve",
    "stop_server",
    "token_path",
]

#: 默认监听地址（只本机，provider 也只会连 127.0.0.1）。
DEFAULT_HOST = "127.0.0.1"
#: 默认端口（契约 §4.5 的 Config 默认值，两边必须一致）。
DEFAULT_PORT = 8093
#: 接口版本（provider 用它判断"对面是不是这一版契约"）。
SERVE_VERSION = "1"
#: 单请求 body 上限（防止异常输入打满内存）。
MAX_BODY_BYTES = 4 * 1024 * 1024
#: token 文件名 / pid 文件名 / 请求日志文件名（都在 `data/`）。
TOKEN_NAME = "serve_token.txt"
PID_NAME = "serve.pid"
REQUESTS_NAME = "serve_requests.jsonl"
#: token 字节数：`secrets.token_hex(16)` → 32 个 hex 字符。
TOKEN_BYTES = 16


# ---------------------------------------------------------------------------
# 路径（全部走 dah.paths，测试可用 DAH_DATA_DIR 或 config 覆盖）
# ---------------------------------------------------------------------------
def token_path() -> Path:
    """`data/serve_token.txt`。"""
    return paths.DATA_DIR / TOKEN_NAME


def pid_path() -> Path:
    """`data/serve.pid`。"""
    return paths.DATA_DIR / PID_NAME


def requests_log_path() -> Path:
    """`data/serve_requests.jsonl`。"""
    return paths.DATA_DIR / REQUESTS_NAME


# ---------------------------------------------------------------------------
# token
# ---------------------------------------------------------------------------
def _read_token(target: Path) -> str:
    try:
        return target.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def ensure_token(path: str | Path | None = None) -> str:
    """读 token 文件；不存在就生成。

    并发安全：用 `O_CREAT|O_EXCL` 抢建，抢输的一方重读对方的成品——两个进程同时
    启动（provider spawn 去抖失效时会发生）也不会各写一半、各信一个 token。
    """

    target = Path(path) if path else token_path()
    for attempt in range(3):
        existing = _read_token(target)
        if existing:
            return existing
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        generated = secrets.token_hex(TOKEN_BYTES)
        try:
            handle_fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            # 文件已存在但内容为空/不可读：最后一轮用覆盖写修好，而不是死循环
            if attempt >= 2:
                try:
                    target.write_text(generated + "\n", encoding="utf-8")
                except OSError:
                    pass
                return generated
            time.sleep(0.01)
            continue
        except OSError:
            # 目录只读等：返回进程内 token，服务仍可跑（客户端只能从启动输出/手工取）
            return generated
        with os.fdopen(handle_fd, "w", encoding="utf-8") as handle:
            handle.write(generated + "\n")
        try:
            os.chmod(target, 0o600)  # Windows 上基本无效，忽略失败
        except OSError:
            pass
        return generated
    return _read_token(target)


def _token_ok(given: str, expected: str) -> bool:
    """恒定时间比较；空 token 一律拒绝（不能让"未配置"变成"免鉴权"）。"""

    if not expected or not given:
        return False
    return secrets.compare_digest(
        given.encode("utf-8", errors="replace"), expected.encode("utf-8", errors="replace")
    )


# ---------------------------------------------------------------------------
# 序列化（永不抛）
# ---------------------------------------------------------------------------
def _dumps(obj: Any) -> str:
    """契约指定的序列化：不转义中文 + `default=str` 兜住 Path/datetime/set。"""

    return json.dumps(obj, ensure_ascii=False, default=str)


def _encode(payload: Any) -> bytes:
    """把任意对象编成 UTF-8 JSON 字节；序列化失败时退回可读错误，**永不抛**。"""

    try:
        return _dumps(payload).encode("utf-8", errors="replace")
    except Exception as exc:  # noqa: BLE001 - 序列化兜底就是为了永不 500
        fallback = {"ok": False, "error": f"serialize: {type(exc).__name__}: {exc}", "payload": None}
        try:
            return _dumps(fallback).encode("utf-8", errors="replace")
        except Exception:  # pragma: no cover - 连错误对象都编不出来（理论上不可能）
            return b'{"ok": false, "error": "serialize failed"}'


def _stub(payload: Any) -> dict[str, Any]:
    """序列化失败时的降级载荷：只留确定可编码的标量字段，`data` 明确标记丢弃。"""

    if not isinstance(payload, dict):
        return {"ok": False, "conclusion": str(payload)[:200], "data": {"omitted": True}}
    stub: dict[str, Any] = {}
    for name in ("ok", "conclusion", "next", "error"):
        value = payload.get(name)
        if isinstance(value, (str, int, float, bool)):
            stub[name] = value
    for name in ("key", "evidence"):
        value = payload.get(name)
        if isinstance(value, (list, tuple)) and all(isinstance(item, str) for item in value):
            stub[name] = list(value)
    stub["data"] = {"omitted": "unserializable payload"}
    return stub


def _encode_dispatch(result: dict[str, Any]) -> bytes:
    """`/dispatch` 的响应编码：优先完整结果，失败则降级但仍返回结构化 JSON。

    两种形状（契约 §2.2）：正常 = `{"ok": true, "payload": {...}}`；
    服务端异常 = `{"ok": false, "error": "..."}`。序列化失败时保留 `ok` 并降级 `payload`。
    """

    try:
        return _dumps(result).encode("utf-8", errors="replace")
    except Exception as exc:  # noqa: BLE001
        reason = f"serialize: {type(exc).__name__}: {exc}"
        fallback: dict[str, Any] = {"ok": bool(result.get("ok")), "error": reason}
        if "payload" in result:
            fallback["payload"] = _stub(result["payload"])
        try:
            return _dumps(fallback).encode("utf-8", errors="replace")
        except Exception:  # pragma: no cover - 理论兜底
            return _dumps({"ok": bool(result.get("ok")), "error": reason}).encode("utf-8")


# ---------------------------------------------------------------------------
# 请求日志（只落元数据，不落 params）
# ---------------------------------------------------------------------------
class ServeRequestLog:
    """追加式 JSONL 请求日志（线程安全；写失败不影响响应）。"""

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
                    handle.write(_dumps(entry) + "\n")
        except OSError:  # pragma: no cover - 日志失败不影响服务
            return

    def close(self) -> None:
        self._closed = True


# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------
@dataclass
class ServeConfig:
    """服务配置（测试用 port=0 + 注入 token/dispatcher，不碰真实 data/）。"""

    host: str = DEFAULT_HOST
    port: int = DEFAULT_PORT
    #: 显式 token（测试用）；空 = 从 token 文件读/生成。
    token: str = ""
    #: token 文件路径；空 = `data/serve_token.txt`。
    token_path: str = ""
    #: 请求日志路径；空 = `data/serve_requests.jsonl`。
    log_path: str = ""
    #: pid 文件路径；空 = `data/serve.pid`。
    pid_file: str = ""
    enable_log: bool = True
    quiet: bool = False
    #: 执行内核（默认 toolgroup）；测试可注入假实现。
    dispatcher: Callable[[dict[str, Any]], dict[str, Any]] | None = field(default=None)

    def resolved_token_path(self) -> Path:
        return Path(self.token_path) if self.token_path else token_path()

    def resolved_log_path(self) -> Path | None:
        if not self.enable_log:
            return None
        return Path(self.log_path) if self.log_path else requests_log_path()

    def resolved_pid_path(self) -> Path:
        return Path(self.pid_file) if self.pid_file else pid_path()


# ---------------------------------------------------------------------------
# 执行内核（预热 + 参数归一）
# ---------------------------------------------------------------------------
def _clamp_budget(raw: Any, default: int, minimum: int, maximum: int) -> int:
    if raw is None or raw == "":
        return default
    try:
        value = int(float(str(raw).strip()))
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, value))


def _input_chars(params: dict[str, Any], task: str) -> int:
    """请求输入的长度（日志只落长度，不落内容）：query/url/text/queries/task 里最长的那个。"""

    candidates = [str(task or "")]
    for name in ("query", "url", "text"):
        value = params.get(name)
        if isinstance(value, str):
            candidates.append(value)
    many = params.get("queries")
    if isinstance(many, (list, tuple)):
        candidates.extend(str(item) for item in many)
    return max((len(item) for item in candidates), default=0)


def _toolgroup_dispatcher() -> Callable[[dict[str, Any]], dict[str, Any]]:
    """预热 `dah.toolgroup` 并返回 `/dispatch` 处理器（永远返回 dict，不抛到 HTTP 层）。

    这里刻意不复用 `toolgroup.dispatch()`：它返回的是**裁剪过的单块文本**
    （`{"text", "is_error"}`），而 provider 契约要的是结构化 payload
    （`ok`/`data`/`next`）。所以取同一个执行内核 `_execute_payload`，保持语义一致。
    """

    from . import toolgroup as tg

    default_budget = int(getattr(tg, "DEFAULT_BUDGET", 600))
    min_budget = int(getattr(tg, "MIN_BUDGET", 120))
    max_budget = int(getattr(tg, "MAX_BUDGET", 4000))
    execute = getattr(tg, "_execute_payload", None)
    merge = getattr(tg, "_merge_params", None)
    aliases = getattr(tg, "ALIASES", {}) or {}
    classify = getattr(tg, "classify", None)

    def run(args: dict[str, Any]) -> dict[str, Any]:
        raw_action = str(args.get("action") or "").strip().lower()
        action = str(aliases.get(raw_action, raw_action))
        task = str(args.get("task") or "")
        params = merge(args) if callable(merge) else dict(args.get("params") or {})
        if not action:
            if not task:
                return {
                    "ok": False,
                    "conclusion": "需要 action 或 task",
                    "key": ['示例：{"action":"net","params":{"sub":"search","query":"sqlite wal"}}'],
                    "evidence": [],
                    "next": "传 action（32 个之一）或 task 让 DAH 自动路由",
                    "data": {},
                }
            routed, score = "", 0
            if callable(classify):
                routed, score, _ = classify(task)
            if not routed or score <= 0:
                return {
                    "ok": False,
                    "conclusion": f"没能从 task 路由出 action：{task[:80]}",
                    "key": [],
                    "evidence": [],
                    "next": "显式传 action 重试（不确定就 action=help）",
                    "data": {},
                }
            action = str(routed)
        budget = _clamp_budget(args.get("budget_tokens"), default_budget, min_budget, max_budget)
        if callable(execute):
            return execute(action, task, params, budget, raw_action=raw_action)
        # 退化路径：没有执行内核时用单块文本包一层，保证服务可用（不伪造 data）
        result = tg.dispatch(args)
        return {
            "ok": not bool(result.get("is_error")),
            "conclusion": str(result.get("text") or ""),
            "key": [],
            "evidence": [],
            "next": "",
            "data": {},
        }

    return run


def _actions_count() -> int:
    try:
        from . import toolgroup

        return len(toolgroup.ACTIONS)
    except Exception:  # noqa: BLE001 - /health 不能因统计失败而挂
        return 0


def _fingerprint() -> str:
    """代码指纹（provider/Lead 据此判断"跑的是不是磁盘上这一版"）。"""

    try:
        from . import freshness

        return str(freshness.disk_fingerprint())
    except Exception:  # noqa: BLE001
        return ""


# ---------------------------------------------------------------------------
# HTTP server
# ---------------------------------------------------------------------------
class ServeServer(ThreadingHTTPServer):
    """带配置/计数/请求日志的 ThreadingHTTPServer。"""

    daemon_threads = True
    block_on_close = False
    #: Windows 的 `SO_REUSEADDR` 语义与 POSIX 不同：Windows 上它允许**第二个进程** bind
    #: 同一个端口（2026-12-08 实测：两个 serve 同时 listen 8093，请求被随机分给其中一个，
    #: `--stop`/pid 文件也对不上）。所以 Windows 关掉它并用 `SO_EXCLUSIVEADDRUSE` 抢独占；
    #: POSIX 仍保留 True，只为重启时能复用 TIME_WAIT 端口（那边 SO_REUSEADDR 不容许抢占）。
    allow_reuse_address = os.name != "nt"

    def server_bind(self) -> None:
        if os.name == "nt":
            try:
                self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            except (AttributeError, OSError):  # pragma: no cover - 老平台没有该选项
                pass
        super().server_bind()

    def __init__(self, config: ServeConfig | None = None) -> None:
        self.config = config or ServeConfig()
        self.host = str(self.config.host or DEFAULT_HOST)
        self.started_at = time.time()
        self.quiet = bool(self.config.quiet)
        self.dispatcher = self.config.dispatcher or _toolgroup_dispatcher()
        self._count_lock = threading.Lock()
        self.request_count = 0
        token = str(self.config.token or "").strip()
        if not token:
            token = ensure_token(self.config.resolved_token_path())
        self.token = token
        self.request_log = ServeRequestLog(self.config.resolved_log_path())
        self.fingerprint = _fingerprint()
        self.actions = _actions_count()
        super().__init__((self.host, int(self.config.port)), ServeHandler)

    # ---------------------------------------------------------------- 生命周期
    @property
    def port(self) -> int:
        return int(self.server_address[1])

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}"

    def bump_request(self) -> int:
        with self._count_lock:
            self.request_count += 1
            return self.request_count

    def health_payload(self) -> dict[str, Any]:
        return {
            "ok": True,
            "service": "dah-serve",
            "version": SERVE_VERSION,
            "actions": int(self.actions),
            "pid": os.getpid(),
            "fingerprint": self.fingerprint,
            "uptime_s": round(time.time() - self.started_at, 3),
            "requests": int(self.request_count),
        }

    def write_log(self, entry: dict[str, Any]) -> None:
        self.request_log.write(entry)

    def close_log(self) -> None:
        self.request_log.close()


class ServeHandler(BaseHTTPRequestHandler):
    """`GET /health` + `POST /dispatch`（其余 404/405）。"""

    protocol_version = "HTTP/1.1"
    server: ServeServer

    # 自身写 JSONL 请求日志，不往 stderr 打标准访问日志
    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - 覆盖标准签名
        return None

    def handle_one_request(self) -> None:
        try:
            super().handle_one_request()
        except ConnectionError:
            # **用基类 ConnectionError，不要只列举子类**（2026-12-12 修）：
            # 原来只写了 BrokenPipeError / ConnectionResetError，漏了 Windows 上
            # 客户端提前断开抛的 `ConnectionAbortedError: [WinError 10053]
            # 你的主机中的软件中止了一个已建立的连接`——401/400 早退时（鉴权在解析
            # body 之前，body 还没读完就 close）客户端会先走，服务端读循环就撞上它，
            # 表现为全量跑时 401 用例随机失败（两次分别命中 test_wrong_token_401 与
            # test_token_prefix_401，隔离跑必过）。三种子类都属于 ConnectionError。
            self.close_connection = True
        except Exception:  # noqa: BLE001 - 单请求异常不拖垮服务线程
            self.close_connection = True

    # ---------------------------------------------------------------- GET
    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler 约定
        path = _normalized_path(self.path)
        if path in ("/health", "/"):
            self._send_json(200, self.server.health_payload())
            return
        if path == "/dispatch":
            self._send_json(
                405,
                {"ok": False, "error": "method not allowed: /dispatch 只接受 POST"},
                allow="POST",
            )
            return
        self._send_json(404, {"ok": False, "error": f"unknown path: {path}"})

    # ---------------------------------------------------------------- POST
    def do_POST(self) -> None:  # noqa: N802
        path = _normalized_path(self.path)
        if path != "/dispatch":
            self._drain_body()  # 同上：不读体就 close 会给客户端 RST
            self._send_json(404, {"ok": False, "error": f"unknown path: {path}"})
            return
        # 鉴权在解析 body **之前**：错 token 不该消耗 CPU/内存去解 JSON
        given = str(self.headers.get("x-dah-token") or "").strip()
        if not _token_ok(given, self.server.token):
            # 先把 body 读掉再回 401：否则 close 会让客户端收到 RST（WinError 10053）
            self._drain_body()
            self._send_json(401, {"ok": False, "error": "bad token"})
            return
        try:
            args = self._read_json()
        except ValueError as exc:
            self._send_json(400, {"ok": False, "error": str(exc)})
            return
        if not isinstance(args, dict):
            self._send_json(400, {"ok": False, "error": "请求体必须是 JSON 对象"})
            return

        raw_action = str(args.get("action") or "")
        params = args.get("params") if isinstance(args.get("params"), dict) else {}
        sub = str(params.get("sub") or "")
        started = time.perf_counter()
        error = ""
        payload_ok = False
        try:
            payload = self.server.dispatcher(args)
        except Exception as exc:  # noqa: BLE001 - 服务端异常必须变成可读 JSON
            error = f"{type(exc).__name__}: {exc}"
            result: dict[str, Any] = {"ok": False, "error": error}
        else:
            if isinstance(payload, dict):
                payload_ok = bool(payload.get("ok"))
                # 顶层 ok 表示"这次 dispatch 调用本身成功返回了结构"；业务成败在 payload.ok
                result = {"ok": True, "payload": payload}
            else:
                error = f"内核返回 {type(payload).__name__}，不是 dict"
                result = {"ok": False, "error": error}
        ms = round((time.perf_counter() - started) * 1000, 3)
        self.server.bump_request()
        self._send_bytes(200, _encode_dispatch(result))
        self.server.write_log(
            {
                "ts": _dt.datetime.now().astimezone().isoformat(timespec="milliseconds"),
                "action": raw_action,
                "sub": sub,
                "ok": payload_ok,
                "ms": ms,
                "chars": _input_chars(params, str(args.get("task") or "")),
            }
        )
        if not self.server.quiet:
            note = f" error={error}" if error else ""
            print(
                f"[dah-serve] {raw_action or '-'}/{sub or '-'} ok={payload_ok} {ms:.0f}ms{note}",
                file=sys.stderr,
                flush=True,
            )

    def _reject_method(self) -> None:
        self._send_json(405, {"ok": False, "error": f"method not allowed: {self.command}"}, allow="GET, POST")

    do_PUT = _reject_method
    do_DELETE = _reject_method
    do_PATCH = _reject_method
    do_OPTIONS = _reject_method

    # ---------------------------------------------------------------- 收发
    def _drain_body(self, limit: int = 1_048_576) -> None:
        """把请求体读掉丢弃（有界），**在提前退出的分支里必须先调**。

        为什么（2026-12-12 修）：401/404 分支不需要 body，原实现直接回响应并 close。
        但客户端此时还在写 body，服务端一 close，Windows 就给客户端一个 RST，
        客户端读响应时抛 `ConnectionAbortedError: [WinError 10053]`——表现是全量跑
        时 401 用例随机失败（两次分别命中 `test_wrong_token_401` 与
        `test_token_prefix_401`，隔离跑必过），真实场景里则是"token 过期时报连接失败
        而不是干净的 401"。先把 body 读掉再回响应，连接就是正常关闭而不是被复位。
        """
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except (TypeError, ValueError):
            return
        remaining = min(max(length, 0), limit)
        while remaining > 0:
            try:
                chunk = self.rfile.read(min(remaining, 65536))
            except (ConnectionError, OSError):
                return
            if not chunk:
                return
            remaining -= len(chunk)

    def _read_json(self) -> Any:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except (TypeError, ValueError):
            length = 0
        if length <= 0:
            raise ValueError("请求体为空（需要 Content-Length 与 JSON body）")
        if length > MAX_BODY_BYTES:
            raise ValueError(f"请求体超过上限 {MAX_BODY_BYTES} 字节")
        raw = self.rfile.read(length)
        try:
            return json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise ValueError(f"请求体不是合法 JSON: {exc}") from exc

    def _send_json(self, status: int, payload: dict[str, Any], *, allow: str = "") -> None:
        self._send_bytes(status, _encode(payload), allow=allow)

    def _send_bytes(self, status: int, body: bytes, *, allow: str = "") -> None:
        try:
            self.send_response(int(status))
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            if allow:
                self.send_header("Allow", allow)
            self.end_headers()
            self.wfile.write(body)
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            # 一律单请求单连接：401/400 早退时 body 可能没读完，keep-alive 会让下一个请求错位
            self.close_connection = True


def _normalized_path(raw_path: str) -> str:
    path = urlparse(raw_path).path or "/"
    if len(path) > 1 and path.endswith("/"):
        path = path.rstrip("/")
    return path or "/"


# ---------------------------------------------------------------------------
# 工厂 / 启停
# ---------------------------------------------------------------------------
def create_server(config: ServeConfig | None = None) -> ServeServer:
    """创建（不启动）ServeServer；`config.port=0` 时由系统分配端口（测试用）。"""

    return ServeServer(config)


def _pid_alive(pid: int) -> bool:
    """进程是否还活着（Windows 上**不能**用 `os.kill(pid, 0)`：那会 TerminateProcess）。"""

    if pid <= 0:
        return False
    if os.name == "nt":  # pragma: no cover - 平台分支，Windows 上会走到
        try:
            result = subprocess.run(
                ["tasklist", "/FI", f"PID eq {pid}", "/NH"],
                capture_output=True,
                text=True,
                timeout=15,
            )
        except (OSError, subprocess.SubprocessError):
            return True  # 判不了就别谎报"已退出"
        return str(pid) in (result.stdout or "")
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


def stop_server(pid_file: str | Path | None = None) -> int:
    """按 pid 文件停服务：成功（或本来就没在跑）退 0，停不掉退 1。"""

    target = Path(pid_file) if pid_file else pid_path()
    try:
        pid = int(target.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        print(_dumps({"ok": False, "error": f"没有可用的 pid 文件：{target}"}), flush=True)
        return 2
    if not _pid_alive(pid):
        try:
            target.unlink()
        except OSError:
            pass
        print(_dumps({"ok": True, "stopped": False, "pid": pid, "note": "进程已不在"}), flush=True)
        return 0
    detail = ""
    if os.name == "nt":  # pragma: no cover - 平台分支
        try:
            result = subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                capture_output=True,
                text=True,
                timeout=20,
            )
            detail = (result.stdout or result.stderr or "").strip()
        except (OSError, subprocess.SubprocessError) as exc:
            detail = f"{type(exc).__name__}: {exc}"
    else:
        try:
            os.kill(pid, signal.SIGTERM)
            detail = "SIGTERM"
        except OSError as exc:
            detail = f"{type(exc).__name__}: {exc}"
    for _ in range(50):
        if not _pid_alive(pid):
            break
        time.sleep(0.1)
    alive = _pid_alive(pid)
    if not alive:
        try:
            target.unlink()
        except OSError:
            pass
    print(
        _dumps({"ok": not alive, "stopped": not alive, "pid": pid, "detail": detail}),
        flush=True,
    )
    return 0 if not alive else 1


def serve(config: ServeConfig | None = None) -> int:
    """启动服务（阻塞）。打印一行 listening JSON 后 `serve_forever`。"""

    resolved = config or ServeConfig()
    try:
        server = create_server(resolved)
    except OSError as exc:
        print(
            _dumps(
                {
                    "event": "error",
                    "error": f"{type(exc).__name__}: {exc}",
                    "host": resolved.host,
                    "port": resolved.port,
                    "hint": "端口被占用：换 --port，或先 python -m dah.serve --stop",
                }
            ),
            flush=True,
        )
        return 1
    target = resolved.resolved_pid_path()
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(f"{os.getpid()}\n", encoding="utf-8")
    except OSError:
        target = None
    log_file = server.config.resolved_log_path()
    print(
        _dumps(
            {
                "event": "listening",
                "service": "dah-serve",
                "url": server.base_url,
                "port": server.port,
                "pid": os.getpid(),
                "actions": int(server.actions),
                "fingerprint": server.fingerprint,
                "token_file": str(server.config.resolved_token_path()),
                "log": str(log_file or ""),
            }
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
        if target is not None:
            try:
                if target.read_text(encoding="utf-8").strip() == str(os.getpid()):
                    target.unlink()
            except OSError:
                pass
    return 0


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def main(argv: Sequence[str] | None = None) -> int:
    """`python -m dah.serve` 的入口。"""

    parser = argparse.ArgumentParser(
        prog="python -m dah.serve",
        description="DAH 本机 HTTP 分发服务（GET /health + POST /dispatch，x-dah-token 鉴权）",
    )
    parser.add_argument("--host", default=DEFAULT_HOST, help=f"监听地址（默认 {DEFAULT_HOST}，只本机）")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"端口（默认 {DEFAULT_PORT}；0=随机，测试用）")
    parser.add_argument("--quiet", action="store_true", help="不逐请求打 stderr 行（JSONL 请求日志照写）")
    parser.add_argument(
        "--print-token",
        action="store_true",
        dest="print_token",
        help="打印 token 后退出（不启动服务）",
    )
    parser.add_argument("--stop", action="store_true", help="按 pid 文件停止正在运行的服务")
    parser.add_argument("--token-file", default="", help=f"token 文件路径（默认 data/{TOKEN_NAME}）")
    parser.add_argument("--log", default="", help=f"请求日志路径（默认 data/{REQUESTS_NAME}）")
    parser.add_argument("--no-log", action="store_true", help="不写请求日志")
    parser.add_argument("--pid-file", default="", help=f"pid 文件路径（默认 data/{PID_NAME}）")
    args = parser.parse_args(argv)

    if args.print_token:
        target = Path(args.token_file) if args.token_file else token_path()
        print(ensure_token(target))
        return 0
    if args.stop:
        return stop_server(Path(args.pid_file) if args.pid_file else pid_path())
    return serve(
        ServeConfig(
            host=args.host,
            port=args.port,
            quiet=args.quiet,
            token_path=args.token_file,
            log_path=args.log,
            enable_log=not args.no_log,
            pid_file=args.pid_file,
        )
    )


if __name__ == "__main__":
    raise SystemExit(main())
