"""OpenAI 兼容 gateway 入口：`python -m dah.gateway [--host --port --log --no-log --probe]`。

OWNED BY teammate: knowledge（task-18）。`--probe` 会起一个临时服务自测
`/health`、`/v1/models`、一次流式请求（验证 role / reasoning_content / content /
finish_reason=stop / [DONE]），打印 JSON 并以 0/1 退出。
"""

from __future__ import annotations

import argparse
import json
import sys
import threading
import urllib.request
from typing import Any

from . import __version__, protocol
from .server import DEFAULT_HOST, DEFAULT_PORT, GatewayConfig, create_server, serve

__all__ = ["build_parser", "main", "run_probe"]


# ---------------------------------------------------------------------------
# 极简 HTTP 客户端（urllib，纯 stdlib；probe 用）
# ---------------------------------------------------------------------------
def _request(url: str, payload: dict[str, Any] | None = None, *, timeout: float = 15.0) -> urllib.request.Request:
    data = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(url, data=data, method="POST" if data is not None else "GET")
    request.add_header("Authorization", "Bearer dah-local")
    request.add_header("Accept", "application/json, text/event-stream")
    if data is not None:
        request.add_header("Content-Type", "application/json")
    return request


def _get_json(url: str, *, timeout: float = 15.0) -> dict[str, Any]:
    with urllib.request.urlopen(_request(url, None, timeout=timeout), timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8", errors="replace"))


def _post_stream(url: str, payload: dict[str, Any], *, timeout: float = 15.0) -> list[str]:
    events: list[str] = []
    with urllib.request.urlopen(_request(url, payload, timeout=timeout), timeout=timeout) as response:
        for raw in response:
            line = raw.decode("utf-8", errors="replace").strip()
            if not line.startswith("data:"):
                continue
            events.append(line[len("data:"):].strip())
            if events[-1] == "[DONE]":
                break
    return events


def _collect_events(events: list[str]) -> dict[str, Any]:
    """解析 SSE data 事件：role / reasoning_content / content / finish_reason。"""

    reasoning: list[str] = []
    content: list[str] = []
    role_seen = False
    finish_reason = None
    usage: dict[str, Any] | None = None
    for raw in events:
        if raw == "[DONE]":
            continue
        try:
            payload = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(payload, dict):
            continue
        if isinstance(payload.get("usage"), dict):
            usage = payload["usage"]
        for choice in payload.get("choices") or []:
            if not isinstance(choice, dict):
                continue
            delta = choice.get("delta") if isinstance(choice.get("delta"), dict) else {}
            if delta.get("role"):
                role_seen = True
            if delta.get("reasoning_content"):
                reasoning.append(str(delta["reasoning_content"]))
            if delta.get("content"):
                content.append(str(delta["content"]))
            if choice.get("finish_reason"):
                finish_reason = str(choice["finish_reason"])
    return {
        "role_seen": role_seen,
        "reasoning": "".join(reasoning),
        "content": "".join(content),
        "finish_reason": finish_reason,
        "usage": usage,
    }


# ---------------------------------------------------------------------------
# 自测
# ---------------------------------------------------------------------------
def run_probe() -> dict[str, Any]:
    """起一个临时 server（随机端口、关闭日志）自测后关闭；返回检查报告。"""

    config = GatewayConfig(host=DEFAULT_HOST, port=0, enable_log=False)
    server = create_server(config)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    base_url = server.base_url
    root_url = base_url[: -len("/v1")]
    checks: dict[str, bool] = {"health": False, "models": False, "stream": False}
    details: dict[str, Any] = {}
    prompt = (
        "Traceback (most recent call last):\n"
        '  File "main.py", line 3, in <module>\n'
        "    import requests\n"
        "ModuleNotFoundError: No module named 'requests'"
    )
    try:
        health = _get_json(f"{root_url}/health")
        details["health"] = health
        checks["health"] = bool(health.get("ok")) and str(health.get("provider")) == "dah"

        models = _get_json(f"{base_url}/models")
        ids = [str(item.get("id")) for item in (models.get("data") or []) if isinstance(item, dict)]
        details["models"] = ids
        checks["models"] = ids[:2] == list(protocol.MODEL_IDS)

        events = _post_stream(
            f"{base_url}/chat/completions",
            {
                "model": "dah-core",
                "stream": True,
                "messages": [{"role": "user", "content": prompt}],
            },
        )
        collected = _collect_events(events)
        collected["events"] = len(events)
        collected["done"] = bool(events) and events[-1] == "[DONE]"
        details["stream"] = collected
        checks["stream"] = (
            collected["role_seen"]
            and bool(collected["reasoning"])
            and bool(collected["content"])
            and collected["finish_reason"] == "stop"
            and collected["done"]
        )
    except Exception as exc:  # noqa: BLE001 - 自测失败要给出原因，不抛堆栈
        details["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        try:
            server.shutdown()
        except Exception:  # noqa: BLE001
            pass
        server.server_close()
        server.close_log()
        thread.join(timeout=5)

    report = {
        "ok": bool(all(checks.values())),
        "event": "probe",
        "version": __version__,
        "base_url": base_url,
        "checks": checks,
        "details": {
            "provider": (details.get("health") or {}).get("provider"),
            "models": details.get("models"),
            "stream": {
                key: value
                for key, value in (details.get("stream") or {}).items()
                if key in ("role_seen", "finish_reason", "done", "events")
            },
            "stream_preview": {
                "reasoning": (details.get("stream") or {}).get("reasoning", "")[:200],
                "content": (details.get("stream") or {}).get("content", "")[:200],
            },
            "error": details.get("error", ""),
        },
    }
    return report


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m dah.gateway",
        description="OpenAI 兼容本地服务：让 DSH 把 DAH 当模型选中（SSE 流式思考+答案）",
    )
    parser.add_argument("--host", default=DEFAULT_HOST, help="监听地址（默认 127.0.0.1）")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help="监听端口（默认 8092）")
    parser.add_argument("--log", default="", help="请求日志路径（默认 data/gateway_requests.jsonl）")
    parser.add_argument("--no-log", action="store_true", help="关闭请求日志")
    parser.add_argument("--no-web", action="store_true", help="知识路由不联网（只用本地 RAG）")
    parser.add_argument("--probe", action="store_true", help="起临时服务自测后退出（0=通过）")
    parser.add_argument("--compact", action="store_true", help="--probe 输出单行 JSON")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.probe:
        report = run_probe()
        print(json.dumps(report, ensure_ascii=False, indent=None if args.compact else 2), flush=True)
        return 0 if report.get("ok") else 1
    config = GatewayConfig(
        host=args.host,
        port=args.port,
        log_path=args.log,
        enable_log=not args.no_log,
        knowledge_web=not args.no_web,
    )
    serve(config)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:  # pragma: no cover - 交互式退出
        print("已中断", file=sys.stderr)
        raise SystemExit(130)
