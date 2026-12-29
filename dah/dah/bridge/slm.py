"""本地 RAG / 检索 / 确定性工具封装（slm sidecar）。

约定：
- 全部走 MCP（`mcp_call("slm", tool, **args)`），**不重写** RAG/检索逻辑；
- 所有函数返回普通 dict，失败统一 `ok=False + error + hint`，**不抛异常**；
- `data` 保留 sidecar 原始结构化结果，另给常用摘要字段（hits/count/...）方便上层/CLI 直接读；
- sidecar 不可用时明确 `unavailable=True`，绝不伪造结果。

公开 API：
    rag_search(query, top_k=8, ...) / rag_agent(question, ...) / rag_status()
    knowledge_ingest(paths=..., urls=...) / code_pattern(query) / plugin_route(task)
    plugin_catalog(query) / calc(expression|exprs) / file_probe(path) / read_any(path)
    extract_strings(path) / shell_triage(command, error_text, exit_code)
"""

from __future__ import annotations

from typing import Any

from .client import UNAVAILABLE_HINT, mcp_call
from .servers import SLM_TOOL_HINTS

SERVER = "slm"


def _call(tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """调用 slm 工具并归一化（不抛异常）。"""
    try:
        raw = mcp_call(SERVER, tool, **arguments)
    except Exception as exc:  # noqa: BLE001 - 封装层不允许把异常抛给调度层
        return {
            "ok": False,
            "server": SERVER,
            "tool": tool,
            "text": "",
            "data": {},
            "error": f"{type(exc).__name__}: {exc}",
            "hint": SLM_TOOL_HINTS.get(tool, "检查 sidecar 状态（server_status）"),
            "elapsed_ms": 0,
            "unavailable": False,
        }
    return _normalize(tool, raw)


def _normalize(tool: str, raw: Any) -> dict[str, Any]:
    """把 MCPClient.call 的结果归一成 wrapper 统一结构。"""
    if not isinstance(raw, dict):
        raw = {"ok": False, "error": f"非预期返回类型: {type(raw).__name__}"}
    data = raw.get("data") if isinstance(raw.get("data"), dict) else {}
    ok = bool(raw.get("ok"))
    error = str(raw.get("error") or "")
    hint = str(raw.get("hint") or "")
    unavailable = bool(raw.get("unavailable")) or error.startswith("unavailable")
    if not ok and not error:
        error = f"工具 {tool} 调用失败"
    if not ok and not hint:
        hint = UNAVAILABLE_HINT if unavailable else SLM_TOOL_HINTS.get(tool, "检查 server_status 后重试")
    if ok and isinstance(data, dict) and data.get("ok") is False:
        # sidecar 工具在 payload 里报告业务失败（MCP 层不是 isError）
        ok = False
        error = str(data.get("error") or data.get("hint") or error or f"{tool} 业务失败")
        hint = hint or str(data.get("hint") or SLM_TOOL_HINTS.get(tool, ""))
    return {
        "ok": ok,
        "server": SERVER,
        "tool": tool,
        "text": str(raw.get("text") or ""),
        "data": data,
        "error": error,
        "hint": hint,
        "elapsed_ms": int(raw.get("duration_ms") or 0),
        "unavailable": unavailable,
    }


# ---------------------------------------------------------------------------
# RAG
# ---------------------------------------------------------------------------
def rag_search(
    query: str,
    *,
    top_k: int = 8,
    mode: str = "hybrid",
    trust_min: str = "T0",
    include_quarantine: bool = False,
    multi_hop: bool = False,
) -> dict[str, Any]:
    """本地知识库混合检索：返回带 citation 的证据片段（不联网）。"""
    result = _call(
        "rag_search",
        {
            "query": str(query or ""),
            "top_k": max(1, int(top_k)),
            "mode": str(mode or "hybrid"),
            "trust_min": str(trust_min or "T0"),
            "include_quarantine": bool(include_quarantine),
            "multi_hop": bool(multi_hop),
        },
    )
    hits = result["data"].get("hits")
    result["hits"] = hits if isinstance(hits, list) else []
    result["count"] = len(result["hits"])
    result["confidence"] = result["data"].get("confidence")
    return result


def rag_agent(question: str, *, budget_chars: int = 4000, mode: str = "all") -> dict[str, Any]:
    """确定性 Agentic RAG：规则抽实体 → 混合召回 → rerank → 预算内打包 citation 证据。"""
    result = _call(
        "rag_agent",
        {
            "question": str(question or ""),
            "mode": str(mode or "all"),
            "budget_chars": max(500, int(budget_chars)),
        },
    )
    evidence = result["data"].get("evidence")
    result["evidence"] = evidence if isinstance(evidence, list) else []
    result["count"] = len(result["evidence"])
    result["next_hint"] = str(result["data"].get("next_hint") or "")
    return result


def rag_status() -> dict[str, Any]:
    """索引/embedding/rerank/SearXNG/隔离区/代码图状态（判断 RAG 是否可用）。"""
    result = _call("rag_status", {})
    result["status"] = result["data"]
    return result


def knowledge_ingest(
    *,
    paths: list[str] | None = None,
    urls: list[str] | None = None,
    tags: list[str] | None = None,
    trust: str | None = None,
) -> dict[str, Any]:
    """把本地文件/目录或 URL 入库（本地默认 T0，URL 默认 T3 隔离区）。"""
    arguments: dict[str, Any] = {"recursive": True}
    if paths:
        arguments["paths"] = [str(item) for item in paths]
    if urls:
        arguments["urls"] = [str(item) for item in urls]
    if tags:
        arguments["tags"] = [str(item) for item in tags]
    if trust:
        arguments["trust"] = str(trust)
    result = _call("knowledge_ingest", arguments)
    documents = result["data"].get("documents") or result["data"].get("results")
    result["documents"] = documents if isinstance(documents, list) else []
    result["count"] = len(result["documents"])
    return result


# ---------------------------------------------------------------------------
# 代码经验 / 插件路由
# ---------------------------------------------------------------------------
def code_pattern(query: str, *, limit: int = 2, include_experience: bool = True) -> dict[str, Any]:
    """检索本地验证过的代码模式/经验（实现任务前先查，只作参考）。"""
    result = _call(
        "code_pattern",
        {"query": str(query or ""), "limit": max(1, int(limit)), "include_experience": bool(include_experience)},
    )
    patterns = result["data"].get("patterns") or result["data"].get("results")
    result["patterns"] = patterns if isinstance(patterns, list) else []
    result["count"] = len(result["patterns"])
    return result


def plugin_route(task: str, *, limit: int = 5) -> dict[str, Any]:
    """按任务文本路由到已安装插件能力。"""
    result = _call("plugin_route", {"task": str(task or ""), "limit": max(1, int(limit))})
    result["routes"] = result["data"].get("routes") or result["data"].get("plugins") or []
    return result


def plugin_catalog(query: str | None = None, *, limit: int = 12) -> dict[str, Any]:
    """插件能力目录（query 为空=全量）。"""
    arguments: dict[str, Any] = {"limit": max(1, int(limit))}
    if query:
        arguments["query"] = str(query)
    result = _call("plugin_catalog", arguments)
    return result


# ---------------------------------------------------------------------------
# 通用确定性工具
# ---------------------------------------------------------------------------
def calc(expression: str | None = None, *, exprs: list[str] | None = None, precision: int = 2) -> dict[str, Any]:
    """精确计算（Decimal）：数值/预算/占比/增速禁止心算。"""
    arguments: dict[str, Any] = {"precision": int(precision)}
    if expression is not None:
        arguments["expression"] = str(expression)
    if exprs:
        arguments["exprs"] = [str(item) for item in exprs]
    result = _call("calc", arguments)
    result["value"] = result["data"].get("value")
    result["sum"] = result["data"].get("sum")
    return result


def file_probe(path: str) -> dict[str, Any]:
    """探测文件类型/编码/二进制/INI 段（读文件前先探测）。"""
    result = _call("file_probe", {"path": str(path or "")})
    result["kind"] = result["data"].get("kind")
    result["encoding"] = result["data"].get("encoding")
    return result


def read_any(
    path: str,
    *,
    encoding: str | None = None,
    offset: int = 0,
    max_bytes: int = 65536,
) -> dict[str, Any]:
    """按检测编码解码文本；二进制自动转 strings/hexdump。"""
    arguments: dict[str, Any] = {"path": str(path or ""), "offset": max(0, int(offset)), "max_bytes": max(1, int(max_bytes))}
    if encoding:
        arguments["encoding"] = str(encoding)
    result = _call("read_any", arguments)
    result["text"] = str(result["data"].get("text") or result["text"] or "")
    return result


def extract_strings(
    path: str,
    *,
    patterns: list[str] | None = None,
    min_len: int = 4,
    limit: int = 200,
) -> dict[str, Any]:
    """从 exe/dll/二进制提取 URL/host/version/ini_key 字符串。"""
    arguments: dict[str, Any] = {"path": str(path or ""), "min_len": max(1, int(min_len)), "limit": max(1, int(limit))}
    if patterns:
        arguments["patterns"] = [str(item) for item in patterns]
    result = _call("extract_strings", arguments)
    strings = result["data"].get("strings")
    result["strings"] = strings if isinstance(strings, list) else []
    result["count"] = len(result["strings"])
    return result


def shell_triage(
    command: str,
    *,
    error_text: str = "",
    exit_code: int | None = None,
    prior_failures: list[Any] | None = None,
) -> dict[str, Any]:
    """命令失败后的错误分类 + 最小验证命令 + 恢复策略。"""
    arguments: dict[str, Any] = {"command": str(command or ""), "error_text": str(error_text or "")}
    if exit_code is not None:
        arguments["exit_code"] = int(exit_code)
    if prior_failures:
        arguments["prior_failures"] = prior_failures
    result = _call("shell_triage", arguments)
    result["category"] = result["data"].get("category")
    result["recovery"] = result["data"].get("recovery") or result["data"].get("recovery_strategy")
    return result


__all__ = [
    "calc",
    "code_pattern",
    "extract_strings",
    "file_probe",
    "knowledge_ingest",
    "plugin_catalog",
    "plugin_route",
    "rag_agent",
    "rag_search",
    "rag_status",
    "read_any",
    "shell_triage",
]
