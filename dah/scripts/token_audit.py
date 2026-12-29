#!/usr/bin/env python3
"""DAH 工具组 token 审计：full 23 工具 vs group 2 工具。

测量口径（与 `docs/TOOLGROUP.md` §8 及 `tests/test_toolgroup.py` 的预算断言对齐）
--------------------------------------------------------------------------
1. **schema 成本** = `len(json.dumps(server.tool_specs(), ensure_ascii=False))`
   —— 默认分隔符（`, ` / `: `），与 Lead 基线 `12,590 chars` 完全一致。
   （compact 分隔符会得到 11,804 chars；**两侧必须用同一序列化口径**才可比，
   本脚本对 full/group 一律使用该口径，并在产物里记录 `serialization`。）
2. **est_tokens(text) = cjk*1 + (len-cjk)/3.6**（契约 §6，CJK 判定 `\u4e00-\u9fff`）。
   优先复用 `dah.toolgroup.est_tokens`（保证与实现侧预算判定同源），不可用时回退本地实现。
3. **单次调用输出成本** = 该次 `tools/call` 结果里所有 `content` text 块字符数之和：
   - full 服务器：`text_result(summary, data=...)` → **2 块**（summary + 完整 data JSON）；
   - group 服务器：`ToolgroupServer._tool_result` → **1 块**（受 budget_tokens 裁剪）。
   两侧都走同一个公开入口 `MCPServer.dispatch()`，即真实的 MCP 信封代码路径。
   `structuredContent` 是 full 服务器额外附带的**第三份重复载荷**，单独记录、不计入
   模型可见文本，避免夸大节省。

用法
----
    python scripts/token_audit.py                 # 打印 markdown 表
    python scripts/token_audit.py --json          # 额外写 data/bench/token_audit.json
    python scripts/token_audit.py --no-group      # 只测 full（group 待实现时用）

退出码：0=成功；1=有测量项抛异常（仍会打印已完成部分）。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

BENCH_DIR = REPO_ROOT / "data" / "bench"
DEFAULT_JSON = BENCH_DIR / "token_audit.json"

# --- 契约常量（data/tmp_toolgroup_contract.md） -------------------------------
SCHEMA_CHAR_BUDGET = 1400  # §2 字符预算
SCHEMA_TOKEN_BUDGET = 400  # §2 est tokens 预算
DEFAULT_BUDGET = 600  # §2 budget_tokens 默认值
BASELINE_FULL_SCHEMA_CHARS = 12590  # Lead 基线（同口径复现校验用）
BASELINE_FULL_SCHEMA_TOKENS = 4510
PROJECTION_REQUESTS = (1, 10, 50)  # 1 次 + 10/50 次投影

CJK_START, CJK_END = "\u4e00", "\u9fff"
_CHARS_PER_TOKEN_NON_CJK = 3.6
_HEAD_RE = re.compile(r"^DAH\[(?P<action>[a-zA-Z_]+)\] (?P<status>ok|fail) "
                      r"(?P<latency>[0-9.]+)s budget=(?P<budget>[0-9]+)$")

#: 代表性调用：8 个离线性（不联网/不起 sidecar）、确定性、覆盖高频 canonical action 的调用。
#: 每一项同时给出 full 侧工具+参数与 group 侧 action+参数，两侧处理同一份输入。
#: `full_mode="schema"` 用于 full 侧**没有等价工具**的 action（help）：此时客户端要发现能力
#: 只能加载全部 23 个工具 schema，成本按 schema 计，且不计入每次调用的均值（避免与 schema 重复计费）。
REPRESENTATIVE_CALLS: tuple[dict[str, Any], ...] = (
    {
        "id": "capability",
        "note": "能力边界目录（full 的 data JSON 最大，最能体现双块成本）",
        "full_tool": "capability",
        "full_args": {},
        "group_action": "capability",
        "group_params": {},
    },
    {
        "id": "help",
        "note": "能力目录发现（full 无等价工具 → 模型必须付 23 工具 schema 才能发现能力）",
        "full_mode": "schema",
        "full_tool": "（无等价；以 schema 成本计）",
        "full_args": {},
        "counted_in_average": False,
        "group_action": "help",
        "group_params": {"query": "交付"},
    },
    {
        "id": "diagnose",
        "note": "失败归因（Traceback+KeyError）",
        "full_tool": "reason",
        "full_args": {"mode": "failure", "text": "{err}"},
        "group_action": "diagnose",
        "group_params": {},
        "group_task": "{err}",
    },
    {
        "id": "reason_decision",
        "note": "多准则决策（options+criteria）",
        "full_tool": "reason",
        "full_args": {"mode": "decision", "text": "选存储方案",
                      "options": ["sqlite", "json"], "criteria": ["简单", "性能"]},
        "group_action": "reason",
        "group_params": {"mode": "decision", "options": ["sqlite", "json"],
                         "criteria": ["简单", "性能"]},
        "group_task": "选存储方案",
    },
    {
        "id": "design",
        "note": "设计系统（本地离线设计库，无网络）",
        "full_tool": "design",
        "full_args": {"query": "{design}"},
        "group_action": "design",
        "group_params": {},
        "group_task": "{design}",
    },
    {
        "id": "recall",
        "note": "经验/教训检索（隔离库为空 → 确定性）",
        "full_tool": "lesson",
        "full_args": {"action": "list"},
        "group_action": "recall",
        "group_params": {"sub": "lesson"},
    },
    {
        "id": "context_stats",
        "note": "上下文账本 stats（对照组：full 输出很小，group 固定开销可能更大）",
        "full_tool": "context",
        "full_args": {"action": "stats", "workspace": "{ws}"},
        "group_action": "context",
        "group_params": {"sub": "stats", "workspace": "{ws}"},
    },
    {
        "id": "bigproject_scale",
        "note": "大项目规模评估（modules=3）",
        "full_tool": "bigproject_scale",
        "full_args": {"modules": 3},
        "group_action": "bigproject",
        "group_params": {"sub": "scale", "modules": 3},
    },
)

_FIXTURE_VARS = {
    "ws": "",
    "err": ("Traceback (most recent call last):\n"
            '  File "app.py", line 7, in <module>\n'
            "    main()\n"
            '  File "app.py", line 3, in main\n'
            '    row = data["user_id"]\n'
            "KeyError: 'user_id'"),
    "task": "帮我做一个命令行待办清单项目",
    "design": "深色数据看板 SaaS",
}


# ---------------------------------------------------------------------------
# 度量原语
# ---------------------------------------------------------------------------
def cjk_count(text: str) -> int:
    """统计 CJK 字符数（契约 §6 口径）。"""
    return sum(1 for char in text if CJK_START <= char <= CJK_END)


def local_est_tokens(text: str) -> int:
    """契约 §6 公式的本地实现（`dah.toolgroup` 不可用时的回退）。"""
    text = str(text or "")
    cjk = cjk_count(text)
    return int(round(cjk + (len(text) - cjk) / _CHARS_PER_TOKEN_NON_CJK))


def resolve_est_tokens() -> tuple[Callable[[str], int], str]:
    """返回 (est_tokens 函数, 来源说明)；优先复用实现侧，保证预算判定同源。"""
    try:
        from dah import toolgroup  # noqa: PLC0415 - 延迟导入（先设 DAH_DATA_DIR）

        return toolgroup.est_tokens, "dah.toolgroup.est_tokens"
    except Exception:  # noqa: BLE001 - 未实现/导入失败都回退
        return local_est_tokens, "local(contract §6 formula)"


def json_of(value: Any) -> str:
    """默认分隔符的 JSON（schema 口径，与基线 12,590 一致）。"""
    return json.dumps(value, ensure_ascii=False, default=str)


def text_blocks(result: dict[str, Any]) -> list[str]:
    """取出 tools/call 结果里的全部 text 块（保持顺序）。"""
    blocks: list[str] = []
    for item in result.get("content") or []:
        if isinstance(item, dict) and item.get("type") == "text":
            blocks.append(str(item.get("text", "")))
    return blocks


def parse_head(text: str) -> dict[str, Any]:
    """解析单块结果首行 `DAH[action] ok|fail <lat>s budget=<n>`（契约 §3）。"""
    first = (text.splitlines() or [""])[0]
    match = _HEAD_RE.match(first.strip())
    if not match:
        return {"format_ok": False, "head": first}
    return {
        "format_ok": True,
        "head": first,
        "action": match.group("action"),
        "status": match.group("status"),
        "budget": int(match.group("budget")),
    }


# ---------------------------------------------------------------------------
# schema 段
# ---------------------------------------------------------------------------
def schema_block(server: Any, est: Callable[[str], int]) -> dict[str, Any]:
    """测量一个 server 的 tools/list schema 成本（含每工具明细）。"""
    specs = server.tool_specs()
    blob = json_of(specs)
    per_tool = []
    for spec in specs:
        tool_blob = json_of(spec)
        per_tool.append({
            "name": str(spec.get("name", "")),
            "chars": len(tool_blob),
            "est_tokens": est(tool_blob),
        })
    per_tool.sort(key=lambda item: (-item["est_tokens"], item["name"]))
    return {
        "tool_count": len(specs),
        "tool_names": [item["name"] for item in per_tool],
        "chars": len(blob),
        "est_tokens": est(blob),
        "serialization": "json.dumps(tool_specs(), ensure_ascii=False)  # 默认分隔符",
        "per_tool": per_tool,
    }


def schema_budget_check(group: dict[str, Any]) -> dict[str, Any]:
    """按契约 §2 校验 group schema 的字符/token 预算。"""
    return {
        "char_budget": SCHEMA_CHAR_BUDGET,
        "token_budget": SCHEMA_TOKEN_BUDGET,
        "chars": group["chars"],
        "est_tokens": group["est_tokens"],
        "chars_ok": group["chars"] <= SCHEMA_CHAR_BUDGET,
        "tokens_ok": group["est_tokens"] <= SCHEMA_TOKEN_BUDGET,
        "tokens_over_by": max(0, group["est_tokens"] - SCHEMA_TOKEN_BUDGET),
    }


# ---------------------------------------------------------------------------
# 单次调用段
# ---------------------------------------------------------------------------
def make_fixture_workspace(root: Path) -> Path:
    """构造确定性 fixture 工作区（让 status/bigproject 有真实规模的输出）。"""
    workspace = root / "proj"
    dah_dir = workspace / ".dah"
    dah_dir.mkdir(parents=True, exist_ok=True)
    status = {
        "phase": "impl",
        "milestones": [
            {"seq": 1, "name": "scaffold", "status": "passed"},
            {"seq": 2, "name": "core", "status": "pending"},
        ],
        "updated_at": "2026-01-01T00:00:00",
    }
    state = {
        "phase": "impl",
        "status": "running",
        "next_action": "跑 milestone 2 门禁",
        "tasks": [
            {"id": index, "status": "done" if index <= 6 else "pending"}
            for index in range(1, 13)
        ],
    }
    (dah_dir / "status.json").write_text(
        json.dumps(status, ensure_ascii=False, indent=2), encoding="utf-8")
    (dah_dir / "state.json").write_text(
        json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    return workspace


def fill(value: Any, variables: dict[str, str]) -> Any:
    """把 `{ws}` / `{task}` 等占位符替换成 fixture 值（递归 dict/list）。"""
    if isinstance(value, str):
        for key, replacement in variables.items():
            value = value.replace("{" + key + "}", replacement)
        return value
    if isinstance(value, dict):
        return {key: fill(item, variables) for key, item in value.items()}
    if isinstance(value, list):
        return [fill(item, variables) for item in value]
    return value


def dispatch_call(server: Any, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """走公开 MCP 入口执行一次 tools/call，返回 result（失败时返回错误 dict）。"""
    started = time.perf_counter()
    response = server.dispatch({
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": tool, "arguments": arguments},
    })
    latency_ms = (time.perf_counter() - started) * 1000.0
    result = response.get("result") if isinstance(response, dict) else None
    if not isinstance(result, dict):
        error = (response or {}).get("error") if isinstance(response, dict) else None
        return {"error": f"tools/call 未返回 result: {json_of(error)[:300]}", "latency_ms": latency_ms}
    result["_latency_ms"] = latency_ms
    return result


def measure_full(server: Any, est: Callable[[str], int],
                 tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """测量 full 服务器一次调用：summary + 完整 data JSON 两块。"""
    try:
        result = dispatch_call(server, tool, arguments)
        if "error" in result and "content" not in result:
            return {"tool": tool, "error": str(result["error"]), "blocks": 0,
                    "chars": 0, "est_tokens": 0}
        blocks = text_blocks(result)
        joined = "\n".join(blocks)
        structured = result.get("structuredContent")
        return {
            "tool": tool,
            "blocks": len(blocks),
            "block_chars": [len(item) for item in blocks],
            "chars": len(joined),
            "est_tokens": est(joined),
            "is_error": bool(result.get("isError")),
            "structured_content_chars": len(json_of(structured)) if structured is not None else 0,
            "latency_ms": round(float(result.get("_latency_ms") or 0.0), 1),
            "error": "",
        }
    except Exception as exc:  # noqa: BLE001 - 测量脚本必须跑完其余项
        return {"tool": tool, "error": f"{type(exc).__name__}: {exc}",
                "blocks": 0, "chars": 0, "est_tokens": 0}


def measure_group(server: Any, est: Callable[[str], int], arguments: dict[str, Any],
                  budget: int = DEFAULT_BUDGET) -> dict[str, Any]:
    """测量 group 服务器一次调用：单块文本 + 预算合规。"""
    action = str(arguments.get("action") or "(auto)")
    try:
        call_args = dict(arguments)
        call_args.setdefault("budget_tokens", budget)
        result = dispatch_call(server, "dah", call_args)
        if "error" in result and "content" not in result:
            return {"action": action, "error": str(result["error"]), "blocks": 0,
                    "chars": 0, "est_tokens": 0}
        blocks = text_blocks(result)
        joined = "\n".join(blocks)
        tokens = est(joined)
        head = parse_head(joined)
        return {
            "action": head.get("action") or action,
            "blocks": len(blocks),
            "chars": len(joined),
            "est_tokens": tokens,
            "budget": int(head.get("budget") or budget),
            "tokens_ok": tokens <= int(head.get("budget") or budget),
            "single_block": len(blocks) == 1,
            "no_structured_content": "structuredContent" not in result,
            "status": head.get("status", ""),
            "head": head.get("head", ""),
            "format_ok": bool(head.get("format_ok")),
            "has_next": "下一步：" in joined,
            "has_log": "log：" in joined,
            "truncated": ("…（另有" in joined) or ("…" in joined),
            "latency_ms": round(float(result.get("_latency_ms") or 0.0), 1),
            "error": "",
        }
    except Exception as exc:  # noqa: BLE001
        return {"action": action, "error": f"{type(exc).__name__}: {exc}",
                "blocks": 0, "chars": 0, "est_tokens": 0}


def savings(full: dict[str, Any], group: dict[str, Any]) -> dict[str, Any]:
    """计算单次调用的节省。"""
    full_tokens = int(full.get("est_tokens") or 0)
    group_tokens = int(group.get("est_tokens") or 0)
    delta = full_tokens - group_tokens
    pct = (delta / full_tokens * 100.0) if full_tokens else 0.0
    return {
        "chars": int(full.get("chars") or 0) - int(group.get("chars") or 0),
        "est_tokens": delta,
        "pct": round(pct, 1),
    }


def calls_section(full_server: Any, group_server: Any | None, est: Callable[[str], int],
                  variables: dict[str, str], full_schema: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """跑 8 个代表性调用，返回逐项测量结果。"""
    rows: list[dict[str, Any]] = []
    for spec in REPRESENTATIVE_CALLS:
        full_args = fill(spec["full_args"], variables)
        if spec.get("full_mode") == "schema":
            full = {
                "tool": str(spec.get("full_tool") or "（schema）"),
                "mode": "schema",
                "blocks": None,
                "chars": int((full_schema or {}).get("chars") or 0),
                "est_tokens": int((full_schema or {}).get("est_tokens") or 0),
                "note": "full 服务器没有 help 工具：客户端要发现能力只能读取 23 工具 schema",
                "error": "",
            }
        else:
            full = measure_full(full_server, est, str(spec["full_tool"]), full_args)
        row: dict[str, Any] = {
            "id": spec["id"],
            "note": spec["note"],
            "counted_in_average": bool(spec.get("counted_in_average", True)),
            "full": full,
            "group": None,
            "full_args": full_args,
        }
        if group_server is not None:
            group_args: dict[str, Any] = {"action": spec["group_action"]}
            task = spec.get("group_task")
            if task:
                group_args["task"] = fill(task, variables)
            group_args["params"] = fill(spec.get("group_params") or {}, variables)
            group = measure_group(group_server, est, group_args)
            row["group"] = group
            row["group_args"] = {key: value for key, value in group_args.items() if key != "budget_tokens"}
            row["savings"] = savings(full, group)
        rows.append(row)
    return rows


# ---------------------------------------------------------------------------
# 汇总与投影
# ---------------------------------------------------------------------------
def summarize_calls(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """聚合 8 个调用：总计/均值/最大输出/超预算计数（均值只算 counted_in_average 的项）。"""
    counted = [row for row in rows if row.get("counted_in_average", True)]
    full_tokens_all = [int(row["full"].get("est_tokens") or 0) for row in rows if row.get("full")]
    full_tokens = [int(row["full"].get("est_tokens") or 0) for row in counted if row.get("full")]
    full_total = sum(full_tokens_all)
    summary: dict[str, Any] = {
        "count": len(rows),
        "counted_in_average": len(counted),
        "full_total_est_tokens": full_total,
        "full_avg_est_tokens": round(sum(full_tokens) / len(full_tokens), 1) if full_tokens else 0.0,
        "full_max_est_tokens": max(full_tokens_all) if full_tokens_all else 0,
        "full_block_counts": sorted({int(row["full"].get("blocks") or 0) for row in rows
                                     if row.get("full") and row["full"].get("blocks") is not None}),
    }
    group_rows = [row["group"] for row in rows if row.get("group")]
    if group_rows:
        group_tokens = [int(item.get("est_tokens") or 0) for item in group_rows]
        group_total = sum(group_tokens)
        over = [row["id"] for row in rows
                if row.get("group") and not row["group"].get("tokens_ok", True)]
        counted_group = [int(row["group"].get("est_tokens") or 0) for row in counted if row.get("group")]
        summary.update({
            "group_total_est_tokens": group_total,
            "group_avg_est_tokens": (round(sum(counted_group) / len(counted_group), 1)
                                     if counted_group else 0.0),
            "group_max_est_tokens": max(group_tokens) if group_tokens else 0,
            "group_median_est_tokens": _median(group_tokens),
            "group_over_budget": over,
            "group_has_over_budget": bool(over),
            "group_single_block_all": all(bool(item.get("single_block")) for item in group_rows),
            "group_no_structured_all": all(bool(item.get("no_structured_content")) for item in group_rows),
            "group_format_ok_all": all(bool(item.get("format_ok")) for item in group_rows),
            "saved_total_est_tokens": full_total - group_total,
            "saved_pct": round((full_total - group_total) / full_total * 100.0, 1) if full_total else 0.0,
            "saved_median_est_tokens": _median([row["savings"]["est_tokens"] for row in rows
                                                if row.get("savings")]),
            "saved_max_est_tokens": max((row["savings"]["est_tokens"] for row in rows
                                         if row.get("savings")), default=0),
            "group_larger_calls": [row["id"] for row in rows
                                   if row.get("savings", {}).get("est_tokens", 0) < 0],
        })
        counted_full_sum = sum(int(row["full"].get("est_tokens") or 0) for row in counted if row.get("full"))
        counted_group_sum = sum(int(row["group"].get("est_tokens") or 0) for row in counted if row.get("group"))
        summary["counted_full_subtotal_est_tokens"] = counted_full_sum
        summary["counted_group_subtotal_est_tokens"] = counted_group_sum
        summary["counted_saved_est_tokens"] = counted_full_sum - counted_group_sum
        summary["counted_saved_pct"] = (round((counted_full_sum - counted_group_sum)
                                              / counted_full_sum * 100.0, 1)
                                        if counted_full_sum else 0.0)
    return summary


def _median(values: list[int | float]) -> float:
    """中位数（偶数个取中间两数均值）；空列表返回 0。"""
    if not values:
        return 0.0
    ordered = sorted(values)
    middle = len(ordered) // 2
    if len(ordered) % 2:
        return float(ordered[middle])
    return round((ordered[middle - 1] + ordered[middle]) / 2.0, 1)


def projection(full_schema_tokens: int, group_schema_tokens: int,
               calls_summary: dict[str, Any]) -> dict[str, Any]:
    """按 1/10/50 次请求投影总 token 成本（schema 只付一次 + 每次调用输出）。"""
    full_avg = float(calls_summary.get("full_avg_est_tokens") or 0.0)
    group_avg = float(calls_summary.get("group_avg_est_tokens") or full_avg)
    rows: dict[str, Any] = {}
    for requests in PROJECTION_REQUESTS:
        full_total = full_schema_tokens + requests * full_avg
        group_total = group_schema_tokens + requests * group_avg
        delta = full_total - group_total
        rows[str(requests)] = {
            "requests": requests,
            "full_total": round(full_total),
            "group_total": round(group_total),
            "saved": round(delta),
            "saved_pct": round(delta / full_total * 100.0, 1) if full_total else 0.0,
        }
    return rows


# ---------------------------------------------------------------------------
# 渲染
# ---------------------------------------------------------------------------
def fmt_int(value: Any) -> str:
    """千分位整数。"""
    try:
        return f"{int(round(float(value))):,}"
    except (TypeError, ValueError):
        return str(value)


def fmt_signed(value: Any) -> str:
    """带符号千分位整数（节省为正、变大为负，避免出现 `--23`）。"""
    try:
        number = int(round(float(value)))
    except (TypeError, ValueError):
        return str(value)
    return f"{number:+,}".replace("+", "")


def file_snapshot(path: Path) -> dict[str, Any]:
    """记录被测源码的快照（mtime/size/sha256），证明数字对应哪一份文件状态。"""
    try:
        raw = path.read_bytes()
    except OSError as exc:
        return {"path": str(path), "error": f"{type(exc).__name__}: {exc}"}
    import hashlib  # noqa: PLC0415 - 仅此处需要

    return {
        "path": str(path),
        "size": len(raw),
        "mtime": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(path.stat().st_mtime)),
        "sha256": hashlib.sha256(raw).hexdigest()[:16],
    }


def render_markdown(report: dict[str, Any]) -> str:
    """把审计结果渲染成 markdown 表。"""
    lines: list[str] = ["# DAH 工具组 token 审计", ""]
    env = report.get("env") or {}
    lines.append(f"解释器：Python {env.get('python', '?')} ｜ dah {env.get('dah_version', '?')} ｜ "
                 f"group {env.get('toolgroup_version', '?')} ｜ est_tokens 来源：`{env.get('est_tokens_source', '?')}`")
    sources = env.get("sources") or {}
    if sources:
        parts = []
        for key, snap in sources.items():
            if snap.get("sha256"):
                parts.append(f"`{key}` {snap.get('size')}B/{snap.get('sha256')}")
            else:
                parts.append(f"`{key}` 缺失")
        lines.append("被测源码快照：" + " ｜ ".join(parts))
    lines.append("")

    schema = report.get("schema") or {}
    full = schema.get("full") or {}
    group = schema.get("group") or {}
    lines += ["## 1. Schema 成本（tools/list 一次性）", "",
              "| 形态 | 工具数 | chars | est_tokens | 相对 full |",
              "|---|---|---|---|---|"]
    if full:
        lines.append(f"| full（23 工具） | {full.get('tool_count')} | {fmt_int(full.get('chars'))} | "
                     f"{fmt_int(full.get('est_tokens'))} | — |")
    if group:
        saved_tokens = int(full.get("est_tokens") or 0) - int(group.get("est_tokens") or 0)
        pct = (saved_tokens / full["est_tokens"] * 100.0) if full.get("est_tokens") else 0.0
        lines.append(f"| **group（2 工具）** | {group.get('tool_count')} | {fmt_int(group.get('chars'))} | "
                     f"{fmt_int(group.get('est_tokens'))} | **-{fmt_int(saved_tokens)} "
                     f"(-{pct:.1f}%)** |")
    elif report.get("group_pending"):
        lines.append(f"| group（2 工具） | — | — | — | {report['group_pending']} |")
    lines.append("")
    check = schema.get("budget_check") or {}
    if check:
        char_mark = "✅" if check.get("chars_ok") else "❌"
        token_mark = "✅" if check.get("tokens_ok") else "❌"
        line = (f"契约 §2 预算：chars {fmt_int(check.get('chars'))}/{check.get('char_budget')} {char_mark} ｜ "
                f"est_tokens {fmt_int(check.get('est_tokens'))}/{check.get('token_budget')} {token_mark}")
        if not check.get("tokens_ok"):
            line += f"（超出 {check.get('tokens_over_by')} tokens）"
        lines += [line, ""]

    per_tool = full.get("per_tool") or []
    if per_tool:
        lines += ["### 每工具 schema 明细（full，按 est_tokens 降序）", "",
                  "| 工具 | chars | est_tokens |", "|---|---|---|"]
        for item in per_tool:
            lines.append(f"| `{item['name']}` | {fmt_int(item['chars'])} | {fmt_int(item['est_tokens'])} |")
        lines.append("")

    rows = report.get("calls") or []
    if rows:
        lines += ["## 2. 单次调用输出成本（full 双块 vs group 单块）", "",
                  "| 调用 | full 工具 | group action | full 块/字符/令牌 | group 字符/令牌 | 节省令牌 | 节省% |",
                  "|---|---|---|---|---|---|---|"]
        for row in rows:
            full_m = row.get("full") or {}
            group_m = row.get("group") or {}
            save = row.get("savings") or {}
            if group_m:
                group_cell = (f"{fmt_int(group_m.get('chars'))} / {fmt_int(group_m.get('est_tokens'))}"
                              + ("" if group_m.get("tokens_ok", True) else " ⚠超预算"))
                save_cell = f"{fmt_signed(save.get('est_tokens'))}"
                pct_cell = f"{save.get('pct')}%"
            else:
                group_cell = "—"
                save_cell = "—"
                pct_cell = "—"
            lines.append(
                f"| `{row['id']}` | `{full_m.get('tool', '?')}` | `{group_m.get('action') or '—'}` | "
                f"{full_m.get('blocks') if full_m.get('blocks') is not None else 'schema'} / "
                f"{fmt_int(full_m.get('chars'))} / "
                f"{fmt_int(full_m.get('est_tokens'))} | {group_cell} | {save_cell} | {pct_cell} |")
        lines.append("")
        lines.append("> `help` 行：full 服务器没有 help 工具，客户端要发现能力只能付 23 工具 schema，"
                     "故 full 侧按 schema 成本计，且**不计入调用均值**（避免与一次性 schema 重复计费）。")
        lines.append("")

    summary = report.get("calls_summary") or {}
    if summary.get("group_total_est_tokens") is not None:
        lines += ["## 3. 汇总与投影", "",
                  f"- 8 行合计（含 help 的 schema 成本）：full **{fmt_int(summary.get('full_total_est_tokens'))}** tokens → "
                  f"group **{fmt_int(summary.get('group_total_est_tokens'))}** tokens，"
                  f"节省 **{fmt_int(summary.get('saved_total_est_tokens'))}**（{summary.get('saved_pct')}%）",
                  f"- 其中 **{summary.get('counted_in_average')} 个有等价工具的调用**（不含 help）："
                  f"full **{fmt_int(summary.get('counted_full_subtotal_est_tokens'))}** → "
                  f"group **{fmt_int(summary.get('counted_group_subtotal_est_tokens'))}** tokens，"
                  f"节省 **{fmt_int(summary.get('counted_saved_est_tokens'))}**"
                  f"（{summary.get('counted_saved_pct')}%）",
                  f"- 单次调用节省：中位数 **{fmt_int(summary.get('saved_median_est_tokens'))}** tokens ／ "
                  f"最大 **{fmt_int(summary.get('saved_max_est_tokens'))}** tokens",
                  f"- 最大单次输出：full {fmt_int(summary.get('full_max_est_tokens'))} tokens ／ "
                  f"group {fmt_int(summary.get('group_max_est_tokens'))} tokens；"
                  f"group 单次输出中位数 {fmt_int(summary.get('group_median_est_tokens'))} tokens",
                  f"- 预算合规：{'✅ 全部在 budget 内' if not summary.get('group_has_over_budget') else '❌ 超预算调用：' + ', '.join(summary.get('group_over_budget') or [])}",
                  f"- group 单块/无 structuredContent/格式合规："
                  f"{'✅' if summary.get('group_single_block_all') else '❌'} / "
                  f"{'✅' if summary.get('group_no_structured_all') else '❌'} / "
                  f"{'✅' if summary.get('group_format_ok_all') else '❌'}"]
        if summary.get("group_larger_calls"):
            lines.append(f"- ⚠ group 反而更大的调用（固定开销 > 节省）："
                         f"{', '.join(summary['group_larger_calls'])}")
        lines.append("")

    projection_rows = report.get("projection") or {}
    if projection_rows:
        lines += ["| 请求次数 | full 总 tokens | group 总 tokens | 节省 | 节省率 |",
                  "|---|---|---|---|---|"]
        for key in sorted(projection_rows, key=lambda item: int(item)):
            item = projection_rows[key]
            lines.append(f"| {item['requests']} | {fmt_int(item['full_total'])} | "
                         f"{fmt_int(item['group_total'])} | {fmt_int(item['saved'])} | "
                         f"{item['saved_pct']}% |")
        lines += ["", "> 口径：schema 只付一次 + 每次请求付该次调用的输出文本；"
                      "两侧使用同一序列化与同一 est_tokens 公式。", ""]

    errors = report.get("errors") or []
    if errors:
        lines += ["## 测量异常", ""] + [f"- {item}" for item in errors] + [""]

    measure = report.get("measure") or {}
    caveats = measure.get("caveats") or []
    baseline = schema.get("baseline_match") or {}
    if caveats or baseline:
        lines += ["## 口径与假设", ""]
        if baseline:
            ok = "✅" if baseline.get("chars_match") and baseline.get("tokens_match") else "—"
            lines.append(f"- 基线复现：full schema {fmt_int(baseline.get('actual_chars'))} chars / "
                         f"{fmt_int(baseline.get('actual_tokens'))} tokens（Lead 基线 "
                         f"{fmt_int(baseline.get('expected_chars'))} / {fmt_int(baseline.get('expected_tokens'))}）{ok}")
        lines += [f"- {item}" for item in caveats]
        lines.append("")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 环境与主流程
# ---------------------------------------------------------------------------
def setup_env(data_dir: Path | None) -> dict[str, Any]:
    """在导入 dah 之前把数据目录隔离到临时目录（避免污染仓库 data/）。"""
    target = data_dir or Path(tempfile.mkdtemp(prefix="dah_token_audit_")) / "data"
    target.mkdir(parents=True, exist_ok=True)
    os.environ["DAH_DATA_DIR"] = str(target)
    return {"data_dir": str(target), "isolated": data_dir is None}


def build_report(use_group: bool, variables: dict[str, str]) -> dict[str, Any]:
    """执行全部测量，返回结构化报告。"""
    import platform  # noqa: PLC0415 - 与 dah 导入解耦

    from dah import mcp_server as full_module  # noqa: PLC0415

    est, est_source = resolve_est_tokens()
    report: dict[str, Any] = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "env": {
            "python": platform.python_version(),
            "est_tokens_source": est_source,
            "data_dir": os.environ.get("DAH_DATA_DIR", ""),
        },
        "measure": {
            "schema": "len(json.dumps(tool_specs(), ensure_ascii=False))  # 默认分隔符，与基线同口径",
            "est_tokens": "cjk*1 + (len-cjk)/3.6，CJK=U+4E00..U+9FFF",
            "call_output": "sum(len(text) for text in result.content 的所有 text 块)",
            "baseline_full_schema_chars": BASELINE_FULL_SCHEMA_CHARS,
            "baseline_full_schema_tokens": BASELINE_FULL_SCHEMA_TOKENS,
            "caveats": [
                "est_tokens 是字符级估算（cjk*1 + 非cjk/3.6），不是真实分词器计数；"
                "它用于**同口径对比**，绝对值会与具体 tokenizer 有偏差。",
                "fixture 工作区是确定性小样本；recall/context 命中隔离空库时输出很小，"
                "真实项目库里这两个调用的 full 成本会更大 → 这两行『group 反而更大』是 fixture 特定结论。",
                "help 的 full 侧按 schema 成本计（full 服务器没有 help 工具），且不计入调用均值，"
                "避免与一次性 schema 重复计费。",
                "schema 口径统一为 json.dumps(..., ensure_ascii=False) 默认分隔符；"
                "真实线上是紧凑分隔符，绝对字符数会略小（约 -786 chars），两侧等比例缩小，节省比例不变。",
            ],
        },
        "errors": [],
    }
    report["env"]["sources"] = {
        "mcp_server": file_snapshot(REPO_ROOT / "dah" / "mcp_server.py"),
        "toolgroup": file_snapshot(REPO_ROOT / "dah" / "toolgroup.py"),
        "server_core": file_snapshot(REPO_ROOT / "dah" / "mcp" / "server_core.py"),
    }
    try:
        import dah  # noqa: PLC0415

        report["env"]["dah_version"] = str(getattr(dah, "__version__", "?"))
    except Exception:  # noqa: BLE001
        report["env"]["dah_version"] = "?"

    full_server = full_module.build_server()
    full_schema = schema_block(full_server, est)
    report["schema"] = {"full": full_schema}
    report["schema"]["baseline_match"] = {
        "expected_chars": BASELINE_FULL_SCHEMA_CHARS,
        "actual_chars": full_schema["chars"],
        "chars_match": full_schema["chars"] == BASELINE_FULL_SCHEMA_CHARS,
        "expected_tokens": BASELINE_FULL_SCHEMA_TOKENS,
        "actual_tokens": full_schema["est_tokens"],
        "tokens_match": full_schema["est_tokens"] == BASELINE_FULL_SCHEMA_TOKENS,
    }

    group_server = None
    if use_group:
        try:
            from dah import toolgroup  # noqa: PLC0415

            group_server = toolgroup.build_server()
            group_schema = schema_block(group_server, est)
            report["schema"]["group"] = group_schema
            report["schema"]["budget_check"] = schema_budget_check(group_schema)
            report["env"]["toolgroup_version"] = str(
                getattr(toolgroup, "TOOLGROUP_VERSION", "") or getattr(toolgroup, "VERSION", "?"))
        except ImportError as exc:
            report["group_pending"] = f"待实现：dah/toolgroup.py 不可用（{exc}）"
            report["env"]["toolgroup_version"] = "（未实现）"
        except Exception as exc:  # noqa: BLE001 - group 侧任何异常都不影响 full 侧数字
            report["errors"].append(f"group 服务器构建失败：{type(exc).__name__}: {exc}")
            report["group_pending"] = f"构建失败：{type(exc).__name__}"
            report["env"]["toolgroup_version"] = "（构建失败）"
    else:
        report["group_pending"] = "--no-group：已跳过"
        report["env"]["toolgroup_version"] = "（跳过）"

    rows = calls_section(full_server, group_server, est, variables, full_schema)
    report["calls"] = rows
    report["calls_summary"] = summarize_calls(rows)

    if "group" in report["schema"]:
        report["projection"] = projection(
            int(report["schema"]["full"].get("est_tokens") or 0),
            int(report["schema"]["group"].get("est_tokens") or 0),
            report["calls_summary"],
        )
    return report


def main(argv: list[str] | None = None) -> int:
    """入口：测量 → 打印 markdown →（--json）落盘 JSON。"""
    try:  # Windows 控制台默认 cp936，中文表头会乱码
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):  # pragma: no cover
        pass
    parser = argparse.ArgumentParser(
        prog="python scripts/token_audit.py",
        description="DAH 工具组 token 审计（full 23 工具 vs group 2 工具）",
    )
    parser.add_argument("--json", action="store_true",
                        help=f"把结构化结果写入 {DEFAULT_JSON.relative_to(REPO_ROOT)}")
    parser.add_argument("--no-group", action="store_true", help="跳过 group 侧（group 未实现时用）")
    parser.add_argument("--data-dir", default="", help="复用指定数据目录（默认隔离到临时目录）")
    parser.add_argument("--keep-tmp", action="store_true", help="保留临时数据目录（调试用）")
    args = parser.parse_args(argv)

    data_dir = Path(args.data_dir).resolve() if args.data_dir else None
    env = setup_env(data_dir)
    variables = dict(_FIXTURE_VARS)
    variables["ws"] = str(make_fixture_workspace(Path(env["data_dir"]).parent))
    print(f"[token_audit] 数据目录（隔离）：{env['data_dir']}", file=sys.stderr)

    exit_code = 0
    try:
        report = build_report(not args.no_group, variables)
    except Exception as exc:  # noqa: BLE001 - 顶层兜底：打印真实错误而不是静默
        print(f"[token_audit] 审计失败：{type(exc).__name__}: {exc}", file=sys.stderr)
        return 1

    print(render_markdown(report))

    if args.json:
        BENCH_DIR.mkdir(parents=True, exist_ok=True)
        DEFAULT_JSON.write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"\n[token_audit] JSON 已写入：{DEFAULT_JSON}", file=sys.stderr)

    if report.get("errors"):
        exit_code = 1
        for item in report["errors"]:
            print(f"[token_audit] 异常：{item}", file=sys.stderr)

    if not args.keep_tmp:
        shutil.rmtree(Path(env["data_dir"]).parent, ignore_errors=True)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
