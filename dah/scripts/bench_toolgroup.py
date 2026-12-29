#!/usr/bin/env python3
"""DAH 工具组基准：完成率（ok_rate）/ 路由正确性 / 延迟 / 输出 tokens / 预算合规 / 确定性。

测量对象
--------
只有一个被测对象：`dah.toolgroup.build_server()`（2 个工具 `dah` / `dah_help`）。
全部调用走公开的 `MCPServer.dispatch()`（真实 MCP 信封代码路径），不碰私有实现。

任务集（≥12）覆盖契约 §4 的**全部 canonical action**（从 schema 的 `enum` 动态读取，
不写死数量，避免契约文档与实现不一致时漏测）：
- `route`：只传 task，验证契约 §5 的自动路由裁定用例；
- `explicit`：显式 action 的正常路径；
- `degrade`：未知 action / 缺 action+task / 缺 workspace / sidecar 不可用（契约 §7）；
- `budget`：budget_tokens=120 与 =1（验证夹取到 120 且真的裁到预算内）；
- `dryrun`：rename 默认 dry-run（ok=true 且 next 指向 apply=true）。

离线与确定性
------------
默认**禁止联网 + 禁起 sidecar**，用 monkeypatch 制造"sidecar 不可用"来验证诚实降级：
- `dah.gateway.knowledge.answer` → 固定 `{content,sources,meta}`（确定性 research 成功路径）；
- `dah.mcp_server.tool_research` / `dah.bridge.web.*` → 抛错（research 降级路径）；
- `dah.bridge.client.mcp_call` / `dah.bridge.computer.mcp_call` → 返回不可用；
- `dah.paths.mcp_available` → False；`socket.socket.connect` → 抛错（物理断网兜底）。
`--real-sidecars` 关闭全部 monkeypatch，用本机真实 sidecar 跑一遍（数字与离线模式不可比）。

确定性：默认连跑 2 遍，逐任务比对 `action`/`ok`（契约要求），并额外比对
**去掉延迟与 log 行后的正文**（更强的一致性证据）。

用法
----
    python scripts/bench_toolgroup.py                     # 离线跑 2 遍，打印 markdown
    python scripts/bench_toolgroup.py --json               # 额外写 data/bench/toolgroup.json
    python scripts/bench_toolgroup.py --real-sidecars      # 用真实 sidecar（慢、依赖本机）
    python scripts/bench_toolgroup.py --runs 3             # 多跑几遍对比确定性

退出码：0=全部断言通过且两遍一致；1=有失败任务或不一致。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import socket
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

BENCH_DIR = REPO_ROOT / "data" / "bench"
DEFAULT_JSON = BENCH_DIR / "toolgroup.json"

DEFAULT_RUNS = 2
DEFAULT_BUDGET = 600
MIN_BUDGET = 120  # 契约 §6：budget_tokens 夹取 [120, 4000]

#: 正文级确定性比对时排除的任务：这些任务的**证据文案**依赖进程内已缓存的 sidecar 状态
#: （实测：`bridge` 在第一次调用 pc sidecar 之前只显示「可用」，之后变成「可用，0 个工具」）。
#: 契约只要求 action/ok 一致，故这里只把正文比对降级为"排除后仍成立"。
TEXT_STATEFUL_TASKS = frozenset({"bridge_status"})

CJK_START, CJK_END = "\u4e00", "\u9fff"
_CHARS_PER_TOKEN_NON_CJK = 3.6
_HEAD_RE = re.compile(r"^DAH\[(?P<action>[a-zA-Z_]+)\] (?P<status>ok|fail) "
                      r"(?P<latency>[0-9.]+)s budget=(?P<budget>[0-9]+)$")
_LATENCY_RE = re.compile(r"^(DAH\[[a-zA-Z_]+\] (?:ok|fail) )[0-9.]+s", re.MULTILINE)

TRACEBACK = (
    "Traceback (most recent call last):\n"
    '  File "app.py", line 7, in <module>\n'
    "    main()\n"
    'KeyError: \'user_id\' 怎么排查'
)

#: 确定性 research 成功路径的固定答案（bench 注入，不联网）。
FAKE_KNOWLEDGE = {
    "content": "GIL（Global Interpreter Lock）是 CPython 解释器级的互斥锁：同一时刻只允许一个线程执行 Python 字节码。",
    "sources": [
        {"title": "Python Glossary: global interpreter lock",
         "url": "https://docs.python.org/3/glossary.html#term-global-interpreter-lock",
         "level": "T0"},
    ],
    "meta": {"local_hits": 2, "web_hits": 1, "web_used": False, "mode": "bench-fixed"},
}


# ---------------------------------------------------------------------------
# 任务集：期望值来自**冻结契约**（§4/§5/§7），不是从实现反推
# ---------------------------------------------------------------------------
def build_tasks(workspace: str) -> list[dict[str, Any]]:
    """构造任务列表；`{ws}` 会被替换成隔离的 fixture 工作区绝对路径。"""
    raw: list[dict[str, Any]] = [
        # ---- 自动路由：契约 §5 硬性裁定用例 -------------------------------
        {"id": "route_help", "kind": "route", "tool": "dah",
         "args": {"task": "这个工具怎么用"},
         "expect": {"action": "help", "ok": True},
         "note": "契约 §5 别名：usage/怎么用 → help"},
        {"id": "route_deliver", "kind": "route",
         "args": {"task": "帮我做一个命令行待办清单项目"},
         "expect": {"action": "deliver", "ok": False, "next_not_empty": True},
         "note": "路由到 deliver；需求不清按契约先回澄清问题（ok=false，不执行构建）"},
        {"id": "route_diagnose", "kind": "route",
         "args": {"task": TRACEBACK},
         "expect": {"action": "diagnose", "ok": True},
         "note": "契约 §5 裁定：Traceback/KeyError/怎么排查 → diagnose"},
        {"id": "route_reason", "kind": "route",
         "args": {"task": "A 和 B 选哪个，帮我权衡"},
         "expect": {"action": "reason", "ok": True},
         "note": "契约 §5 裁定：选哪个/权衡 → reason"},
        {"id": "route_research", "kind": "route", "override": "knowledge_ok",
         "args": {"task": "Python 的 GIL 是什么"},
         "expect": {"action": "research", "ok": True, "next_not_empty": True},
         "note": "契约 §5 裁定：知识性问题 → research（knowledge 注入固定答案）"},
        {"id": "route_design", "kind": "route",
         "args": {"task": "这个界面配色太丑，给我一套深色 UI 配色"},
         "expect": {"action": "design", "ok": True},
         "note": "契约 §5 裁定：配色/UI → design"},
        {"id": "route_vision", "kind": "route",
         "args": {"task": "帮我看看这个截图有没有对齐问题"},
         "expect": {"action": "vision", "ok": False, "next_not_empty": True},
         "note": "契约 §5 裁定：截图 → vision；pc sidecar 不可用 → 诚实失败（§7）"},
        {"id": "route_recall", "kind": "route",
         "args": {"task": "以前修过类似的导入错误吗"},
         "expect": {"action": "recall", "ok": True},
         "note": "契约 §5 裁定：以前修过/类似 → recall"},
        {"id": "route_bigproject", "kind": "route",
         "args": {"task": "这个改动会影响哪些文件"},
         "expect": {"action": "bigproject", "ok": False, "next_not_empty": True},
         "note": "契约 §5 裁定：影响哪些文件 → bigproject；缺 workspace → 诚实失败（§7）"},
        {"id": "route_spec", "kind": "route",
         "args": {"task": "写个规格确认书"},
         "expect": {"action": "spec", "ok": True},
         "note": "契约 §5 裁定：规格确认书 → spec"},

        # ---- 显式 action 正常路径 ---------------------------------------
        {"id": "help_explicit", "kind": "explicit",
         "args": {"action": "help", "params": {"query": "交付"}},
         "expect": {"action": "help", "ok": True, "next_not_empty": True},
         "note": "action=help + query 过滤（契约 §8）"},
        {"id": "help_tool", "kind": "explicit", "tool": "dah_help",
         "args": {"query": "验收"},
         "expect": {"action": "help", "ok": True},
         "note": "第二个工具 dah_help 等价于 action=help（契约 §8）"},
        {"id": "capability_explicit", "kind": "explicit",
         "args": {"action": "capability"},
         "expect": {"action": "capability", "ok": True, "next_not_empty": True},
         "note": "能力边界目录"},
        {"id": "think_explicit", "kind": "explicit",
         "args": {"action": "think", "task": "要不要把存储从 JSON 换成 sqlite"},
         "expect": {"action": "think", "ok": True},
         "note": "大声思考"},
        {"id": "spec_intent", "kind": "explicit",
         "args": {"action": "spec", "task": "做一个命令行待办工具，JSON 存储",
                  "params": {"sub": "intent"}},
         "expect": {"action": "spec", "ok": True},
         "note": "spec 的 sub=intent 子模式"},
        {"id": "reason_decision", "kind": "explicit",
         "args": {"action": "reason", "task": "选存储方案",
                  "params": {"mode": "decision", "options": ["sqlite", "json"],
                             "criteria": ["简单", "性能"]}},
         "expect": {"action": "reason", "ok": True, "next_not_empty": True},
         "note": "多准则决策"},
        {"id": "verify_ok", "kind": "explicit",
         "args": {"action": "verify", "params": {"workspace": "{ws}"}},
         "expect": {"action": "verify", "ok": True},
         "note": "workspace 有 .dah/status.json+state.json → 状态可读"},
        {"id": "recall_lesson", "kind": "explicit",
         "args": {"action": "recall", "params": {"sub": "lesson"}},
         "expect": {"action": "recall", "ok": True},
         "note": "教训列表（隔离库为空 → 0 条，确定性）"},
        {"id": "context_stats", "kind": "explicit",
         "args": {"action": "context", "params": {"sub": "stats", "workspace": "{ws}"}},
         "expect": {"action": "context", "ok": True},
         "note": "上下文账本统计"},
        {"id": "bigproject_state", "kind": "explicit",
         "args": {"action": "bigproject", "params": {"sub": "state", "workspace": "{ws}"}},
         "expect": {"action": "bigproject", "ok": True},
         "note": "大项目状态（默认 sub=state）"},
        {"id": "bigproject_scale", "kind": "explicit",
         "args": {"action": "bigproject", "params": {"sub": "scale", "modules": 3}},
         "expect": {"action": "bigproject", "ok": True},
         "note": "规模评估 modules=3"},
        {"id": "bridge_status", "kind": "explicit",
         "args": {"action": "bridge"},
         "expect": {"action": "bridge", "ok": True, "next_not_empty": True},
         "note": "sidecar 可用性查询：查询本身成功即 ok=true（§7 的 ok=false 指依赖 sidecar 的能力）"},

        # ---- 降级：sidecar 不可用（契约 §7） -----------------------------
        {"id": "degrade_computer", "kind": "degrade",
         "args": {"action": "computer", "params": {"action": "screen_info"}},
         "expect": {"action": "computer", "ok": False, "next_contains": "bridge",
                    "next_not_empty": True},
         "note": "pc sidecar 不可用 → ok=false + 原因 + action=bridge 指引"},
        {"id": "degrade_vision", "kind": "degrade",
         "args": {"action": "vision", "params": {"sub": "status"}},
         "expect": {"action": "vision", "ok": False, "next_contains": "bridge",
                    "next_not_empty": True},
         "note": "pc sidecar 不可用 → ok=false（不伪造视觉结论）"},
        {"id": "degrade_research", "kind": "degrade", "override": "research_down",
         "args": {"action": "research", "task": "Python 3.13 有什么新特性"},
         "expect": {"action": "research", "ok": False, "next_not_empty": True},
         "note": "knowledge+tool_research 均抛错 → ok=false（不编造引用）"},

        # ---- 降级：缺参 / 未知 action（契约 §7） -------------------------
        {"id": "degrade_unknown_action", "kind": "degrade",
         "args": {"action": "nope"},
         "expect": {"ok": False, "next_contains": "dah_help", "next_not_empty": True,
                    "text_contains": "不认识"},
         "note": "未知 action → ok=false + 可用 action 列表 + dah_help 指引"},
        {"id": "degrade_missing_all", "kind": "degrade",
         "args": {},
         "expect": {"ok": False, "next_contains": "dah_help", "next_not_empty": True},
         "note": "缺 action 且缺 task → ok=false + next 指向 dah_help"},
        {"id": "degrade_verify_no_workspace", "kind": "degrade",
         "args": {"action": "verify"},
         "expect": {"action": "verify", "ok": False, "next_not_empty": True,
                    "text_contains": "workspace"},
         "note": "缺 workspace → ok=false + 最小可执行参数样例"},
        {"id": "degrade_bigproject_no_workspace", "kind": "degrade",
         "args": {"action": "bigproject", "params": {"sub": "state"}},
         "expect": {"action": "bigproject", "ok": False, "next_not_empty": True,
                    "text_contains": "workspace"},
         "note": "bigproject 缺 workspace → ok=false + 示例"},

        # ---- 预算 -------------------------------------------------------
        {"id": "budget_120", "kind": "budget",
         "args": {"action": "capability", "budget_tokens": 120},
         "expect": {"action": "capability", "ok": True, "max_tokens": 120, "budget": 120},
         "note": "budget_tokens=120 → 输出必须 ≤120 tokens 且 header 回显 120"},
        {"id": "budget_clamp", "kind": "budget",
         "args": {"action": "capability", "budget_tokens": 1},
         "expect": {"action": "capability", "ok": True, "max_tokens": MIN_BUDGET,
                    "budget": MIN_BUDGET},
         "note": "budget_tokens=1 → 夹取到 120（契约 §6）"},
        {"id": "budget_large", "kind": "budget",
         "args": {"action": "capability", "budget_tokens": 4000},
         "expect": {"action": "capability", "ok": True, "budget": 4000},
         "note": "budget_tokens=4000（上界）不被无谓裁剪"},

        # ---- rename dry-run --------------------------------------------
        {"id": "rename_dryrun", "kind": "dryrun",
         "args": {"action": "bigproject",
                  "params": {"sub": "rename", "workspace": "{ws}", "old": "a", "new": "b"}},
         "expect": {"action": "bigproject", "ok": True, "next_contains": "apply",
                    "next_not_empty": True},
         "note": "契约 §7：rename 默认 dry-run → ok=true，next 提示 apply=true 才落盘"},
    ]
    return [dict(task, args=fill(task["args"], {"ws": workspace})) for task in raw]


def fill(value: Any, variables: dict[str, str]) -> Any:
    """替换 `{ws}` 等占位符（递归 dict/list）。"""
    if isinstance(value, str):
        for key, replacement in variables.items():
            value = value.replace("{" + key + "}", replacement)
        return value
    if isinstance(value, dict):
        return {key: fill(item, variables) for key, item in value.items()}
    if isinstance(value, list):
        return [fill(item, variables) for item in value]
    return value


# ---------------------------------------------------------------------------
# 度量原语
# ---------------------------------------------------------------------------
def local_est_tokens(text: str) -> int:
    """契约 §6 公式的本地实现（回退用）。"""
    text = str(text or "")
    cjk = sum(1 for char in text if CJK_START <= char <= CJK_END)
    return int(round(cjk + (len(text) - cjk) / _CHARS_PER_TOKEN_NON_CJK))


def resolve_est_tokens() -> tuple[Callable[[str], int], str]:
    """优先复用 `dah.toolgroup.est_tokens`，保证预算判定与实现同源。"""
    try:
        from dah import toolgroup  # noqa: PLC0415

        return toolgroup.est_tokens, "dah.toolgroup.est_tokens"
    except Exception:  # noqa: BLE001
        return local_est_tokens, "local(contract §6 formula)"


def file_snapshot(path: Path) -> dict[str, Any]:
    """记录被测源码快照，证明数字对应哪一份文件状态。"""
    try:
        raw = path.read_bytes()
    except OSError as exc:
        return {"path": str(path), "error": f"{type(exc).__name__}: {exc}"}
    import hashlib  # noqa: PLC0415

    return {"path": str(path), "size": len(raw),
            "mtime": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(path.stat().st_mtime)),
            "sha256": hashlib.sha256(raw).hexdigest()[:16]}


def parse_head(text: str) -> dict[str, Any]:
    """解析首位结果行 `DAH[action] ok|fail <lat>s budget=<n>`（契约 §3）。"""
    first = (text.splitlines() or [""])[0]
    match = _HEAD_RE.match(first.strip())
    if not match:
        return {"format_ok": False, "head": first}
    return {"format_ok": True, "head": first, "action": match.group("action"),
            "status": match.group("status"), "budget": int(match.group("budget")),
            "latency_echo": float(match.group("latency"))}


def extract_next(text: str) -> str:
    """取出 `下一步：` 行内容（契约 §3 必保留项）。"""
    for line in text.splitlines():
        if line.startswith("下一步："):
            return line[len("下一步："):].strip()
    return ""


def normalize_text(text: str) -> str:
    """去掉易变部分（延迟数字、log 行）后的正文，用于正文级确定性比对。"""
    kept = [line for line in text.splitlines() if not line.startswith("log：")]
    return _LATENCY_RE.sub(r"\1<s>s", "\n".join(kept))


# ---------------------------------------------------------------------------
# 离线 / sidecar 控制
# ---------------------------------------------------------------------------
def patch_offline(runner: "BenchRunner") -> None:
    """禁网 + 禁 sidecar（默认模式）：把外部依赖替换成"不可用"，验证诚实降级。"""
    import dah.bridge.client as client_mod  # noqa: PLC0415
    import dah.bridge.computer as computer_mod  # noqa: PLC0415
    import dah.bridge.slm as slm_mod  # noqa: PLC0415
    import dah.bridge.web as web_mod  # noqa: PLC0415
    import dah.paths as paths_mod  # noqa: PLC0415
    import dah.toolgroup as toolgroup  # noqa: PLC0415

    def unavailable(server: str, tool: str, **arguments: Any) -> dict[str, Any]:
        return {"ok": False, "error": f"{server} sidecar 不可用（bench --real-sidecars 可放开）",
                "data": {}, "raw": {}, "text": "", "unavailable": True}

    def boom(*arguments: Any, **keywords: Any) -> Any:
        raise RuntimeError("sidecar 不可用（bench 禁用联网与 sidecar）")

    def denied_connect(self: Any, address: Any, *rest: Any) -> Any:
        raise OSError(f"bench 禁止联网：拒绝连接 {address!r}")

    _patch(runner, paths_mod, "mcp_available", lambda name: False)
    _patch(runner, client_mod, "mcp_call", unavailable)
    _patch(runner, computer_mod, "mcp_call", unavailable)
    _patch(runner, slm_mod, "_call", boom)
    _patch(runner, web_mod, "research", boom)
    _patch(runner, web_mod, "web_search", boom)
    _patch(runner, web_mod, "web_fetch", boom)
    _patch(runner, socket.socket, "connect", denied_connect)
    # 兜底：即使某条路径绕过 web 模块直接调 tool_research，也不许联网
    _patch(runner, toolgroup.full, "tool_research",
           lambda args: (_ for _ in ()).throw(RuntimeError("research 不可用（bench）")))


def _patch(runner: "BenchRunner", target: Any, attr: str, value: Any) -> None:
    """设置属性并登记还原函数（模拟 monkeypatch，纯标准库）。"""
    had = hasattr(target, attr)
    original = getattr(target, attr, None)
    setattr(target, attr, value)

    def restore() -> None:
        if had:
            setattr(target, attr, original)
        else:  # pragma: no cover - 我们只替换既有属性
            delattr(target, attr)

    runner.restorers.append(restore)


@contextmanager
def override_attribute(module_path: str, attr: str, value: Any) -> Iterator[None]:
    """任务级临时替换（用于 research 成败两种 profile）。"""
    import importlib  # noqa: PLC0415

    module = importlib.import_module(module_path)
    original = getattr(module, attr)
    setattr(module, attr, value)
    try:
        yield
    finally:
        setattr(module, attr, original)


@contextmanager
def task_overrides(override: str) -> Iterator[None]:
    """按任务切换 research 相关补丁 profile。"""
    if override == "knowledge_ok":
        with override_attribute("dah.gateway.knowledge", "answer",
                                lambda question, **keywords: dict(FAKE_KNOWLEDGE)):
            yield
        return
    if override == "research_down":
        def boom(*arguments: Any, **keywords: Any) -> Any:
            raise RuntimeError("knowledge 不可用（bench）")

        with override_attribute("dah.gateway.knowledge", "answer", boom), \
                override_attribute("dah.mcp_server", "tool_research", boom):
            yield
        return
    yield


# ---------------------------------------------------------------------------
# 执行
# ---------------------------------------------------------------------------
class BenchRunner:
    """持有离线条目与还原栈，便于一次性撤销全部 monkeypatch。"""

    def __init__(self) -> None:
        self.restorers: list[Callable[[], None]] = []

    def close(self) -> None:
        for restore in reversed(self.restorers):
            try:
                restore()
            except Exception:  # noqa: BLE001 - 还原失败不该掩盖测量结果
                pass
        self.restorers.clear()


def call_tool(server: Any, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """走公开 MCP 入口执行一次 tools/call。"""
    started = time.perf_counter()
    response = server.dispatch({
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": tool, "arguments": arguments},
    })
    latency_ms = (time.perf_counter() - started) * 1000.0
    result = response.get("result") if isinstance(response, dict) else None
    if not isinstance(result, dict):
        return {"error": f"tools/call 未返回 result: {json.dumps(response, ensure_ascii=False)[:200]}",
                "latency_ms": latency_ms}
    result["_latency_ms"] = latency_ms
    return result


def run_task(server: Any, task: dict[str, Any], est: Callable[[str], int],
             real_sidecars: bool) -> dict[str, Any]:
    """执行单个任务并判定是否通过。"""
    expect = dict(task.get("expect") or {})
    if real_sidecars and task.get("kind") in ("degrade", "route"):
        # 真实 sidecar 模式下能力可用性由本机决定：不判 ok，也不判"降级指引"文案
        expect.pop("ok", None)
        expect.pop("next_contains", None)
    record: dict[str, Any] = {
        "id": task["id"], "kind": task["kind"], "note": task.get("note", ""),
        "tool": task.get("tool", "dah"), "args": task["args"], "expect": expect,
        "actual": {}, "pass": False, "failures": [], "error": "",
    }
    try:
        with task_overrides(str(task.get("override") or "")):
            result = call_tool(server, record["tool"], task["args"])
    except Exception as exc:  # noqa: BLE001 - 单任务异常不该中断整个基准
        record["error"] = f"{type(exc).__name__}: {exc}"
        record["failures"] = [f"调用抛异常：{record['error']}"]
        return record

    if "error" in result and "content" not in result:
        record["error"] = str(result["error"])
        record["failures"] = [f"未返回工具结果：{record['error']}"]
        return record

    blocks = [str(item.get("text", "")) for item in (result.get("content") or [])
              if isinstance(item, dict) and item.get("type") == "text"]
    text = "\n".join(blocks)
    head = parse_head(text)
    budget = int(head.get("budget") or 0)
    tokens = est(text)
    next_line = extract_next(text)
    record["actual"] = {
        "action": head.get("action", ""),
        "ok": head.get("status") == "ok",
        "status": head.get("status", ""),
        "format_ok": bool(head.get("format_ok")),
        "head": head.get("head", ""),
        "blocks": len(blocks),
        "chars": len(text),
        "est_tokens": tokens,
        "budget": budget,
        "tokens_ok": tokens <= budget if budget else False,
        "has_next": bool(next_line),
        "next_line": next_line,
        "is_error": bool(result.get("isError")),
        "has_structured_content": "structuredContent" in result,
        "text": text,
        "latency_ms": round(float(result.get("_latency_ms") or 0.0), 1),
    }
    record["failures"] = judge(record, text, tokens, budget, next_line)
    record["pass"] = not record["failures"]
    expected_action = expect.get("action")
    record["actual"]["routing_ok"] = (None if not expected_action
                                      else record["actual"]["action"] == expected_action)
    return record


def judge(record: dict[str, Any], text: str, tokens: int, budget: int,
          next_line: str) -> list[str]:
    """按契约判定单个任务；返回失败原因列表（空=通过）。"""
    expect = record["expect"]
    actual = record["actual"]
    failures: list[str] = []
    if not actual["format_ok"]:
        failures.append(f"首行不符合契约 §3 格式：{actual['head'][:80]!r}")
    if actual["blocks"] != 1:
        failures.append(f"结果不是单块文本（blocks={actual['blocks']}）")
    if actual["has_structured_content"]:
        failures.append("结果带了 structuredContent（契约 §3 禁止）")
    if actual["is_error"]:
        failures.append("isError=true：契约 §3 要求 ok=false 也走 is_error=false")
    if not actual["has_next"]:
        failures.append("缺少 `下一步：` 行（契约 §3 必保留项）")
    if "action" in expect and expect["action"]:
        if actual["action"] != expect["action"]:
            failures.append(f"路由错误：期望 {expect['action']}，实际 {actual['action']}")
    if "ok" in expect and expect["ok"] is not None:
        if actual["ok"] != bool(expect["ok"]):
            failures.append(f"ok 不符：期望 {expect['ok']}，实际 {actual['ok']}")
    if expect.get("next_not_empty") and not next_line:
        failures.append("`下一步：` 为空")
    if expect.get("next_contains") and expect["next_contains"].lower() not in next_line.lower():
        failures.append(f"`下一步：` 未包含 {expect['next_contains']!r}（实际：{next_line[:80]!r}）")
    for needle in expect.get("text_contains") or []:
        if str(needle).lower() not in text.lower():
            failures.append(f"正文未包含 {needle!r}")
    if "budget" in expect and budget != int(expect["budget"]):
        failures.append(f"header 预算不符：期望 budget={expect['budget']}，实际 {budget}")
    if "max_tokens" in expect and tokens > int(expect["max_tokens"]):
        failures.append(f"超预算：{tokens} > {expect['max_tokens']}")
    if budget and tokens > budget:
        failures.append(f"超预算：输出 {tokens} > budget {budget}")
    return failures


def run_all(server: Any, tasks: list[dict[str, Any]], est: Callable[[str], int],
            real_sidecars: bool) -> list[dict[str, Any]]:
    """跑一整轮全部任务。"""
    return [run_task(server, task, est, real_sidecars) for task in tasks]


# ---------------------------------------------------------------------------
# 聚合与确定性
# ---------------------------------------------------------------------------
def _percentile(values: list[float], ratio: float) -> float:
    """最近秩百分位（无插值），空列表返回 0。"""
    if not values:
        return 0.0
    ordered = sorted(values)
    index = max(0, min(len(ordered) - 1, int(round(ratio * (len(ordered) - 1)))))
    return round(ordered[index], 1)


def aggregate(records: list[dict[str, Any]]) -> dict[str, Any]:
    """聚合：ok_rate 只统计预期 ok 的任务，降级任务单列 honesty。"""
    total = len(records)
    passed = [record for record in records if record["pass"]]
    failed = [record for record in records if not record["pass"]]
    expected_ok = [record for record in records if record["expect"].get("ok") is True]
    expected_fail = [record for record in records if record["expect"].get("ok") is False]
    ok_not_asserted = [record for record in records if record["expect"].get("ok") is None]
    routed = [record for record in records if record["expect"].get("action")]
    routed_ok = [record for record in routed if record["actual"].get("action") == record["expect"]["action"]]
    tokens = [int(record["actual"].get("est_tokens") or 0) for record in records if record["actual"]]
    latencies = [float(record["actual"].get("latency_ms") or 0.0) for record in records if record["actual"]]
    over_budget = [record["id"] for record in records
                   if record["actual"] and not record["actual"].get("tokens_ok", True)]
    return {
        "tasks": total,
        "passed": len(passed),
        "failed": len(failed),
        "pass_rate": round(len(passed) / total * 100.0, 1) if total else 0.0,
        "failed_ids": [record["id"] for record in failed],
        "expected_ok_tasks": len(expected_ok),
        "expected_ok_passed": sum(1 for record in expected_ok if record["pass"]),
        "ok_not_asserted": len(ok_not_asserted),
        "ok_rate": (round(sum(1 for record in expected_ok if record["pass"])
                          / len(expected_ok) * 100.0, 1) if expected_ok else 0.0),
        "degrade_tasks": len(expected_fail),
        "degrade_honest": sum(1 for record in expected_fail
                              if record["actual"].get("ok") is False),
        "degrade_honesty_rate": (round(sum(1 for record in expected_fail
                                          if record["actual"].get("ok") is False)
                                       / len(expected_fail) * 100.0, 1) if expected_fail else 0.0),
        "routed_tasks": len(routed),
        "routing_accuracy": (round(len(routed_ok) / len(routed) * 100.0, 1) if routed else 0.0),
        "tokens_median": _percentile([float(value) for value in tokens], 0.5),
        "tokens_max": max(tokens) if tokens else 0,
        "tokens_total": sum(tokens),
        "over_budget_count": len(over_budget),
        "over_budget_ids": over_budget,
        "latency_p50_ms": _percentile(latencies, 0.5),
        "latency_p95_ms": _percentile(latencies, 0.95),
        "latency_max_ms": round(max(latencies), 1) if latencies else 0.0,
        "single_block_all": all(record["actual"].get("blocks") == 1 for record in records if record["actual"]),
        "no_structured_all": all(not record["actual"].get("has_structured_content")
                                 for record in records if record["actual"]),
    }


def determinism(records_runs: list[list[dict[str, Any]]]) -> dict[str, Any]:
    """比对多轮：契约要求 action/ok 一致；额外比对去掉延迟/log 后的正文。"""
    if len(records_runs) < 2:
        return {"runs": len(records_runs), "deterministic": None,
                "note": "只跑了 1 遍，确定性未验证"}
    base = {record["id"]: record for record in records_runs[0]}
    action_mismatch: list[str] = []
    text_mismatch: list[str] = []
    text_excluded: list[str] = []
    for index, run in enumerate(records_runs[1:], start=2):
        for record in run:
            reference = base.get(record["id"])
            if reference is None:
                action_mismatch.append(f"{record['id']}: 仅第 {index} 轮出现")
                continue
            left = (reference["actual"].get("action"), reference["actual"].get("ok"))
            right = (record["actual"].get("action"), record["actual"].get("ok"))
            if left != right:
                action_mismatch.append(f"{record['id']}: 第1轮 {left} vs 第{index}轮 {right}")
            if record["id"] in TEXT_STATEFUL_TASKS:
                if record["id"] not in text_excluded:
                    text_excluded.append(record["id"])
                continue
            if normalize_text(reference["actual"].get("text", "")) != \
                    normalize_text(record["actual"].get("text", "")):
                text_mismatch.append(record["id"])
    return {
        "runs": len(records_runs),
        "deterministic": not action_mismatch,
        "action_ok_mismatches": action_mismatch,
        "text_deterministic": not text_mismatch,
        "text_mismatch_ids": text_mismatch,
        "text_excluded_ids": text_excluded,
        "note": "action/ok 一致=契约要求；正文一致=去掉延迟数字与 log 行后的更强证据"
                "（bridge_status 因 sidecar 缓存状态影响证据文案被排除，见 TEXT_STATEFUL_TASKS）",
    }


def coverage(server: Any, tasks: list[dict[str, Any]]) -> dict[str, Any]:
    """用 schema 的 action enum 做权威 canonical 列表，报告覆盖情况。"""
    actions: list[str] = []
    try:
        spec = server.tool_specs()[0]
        enum = spec.get("inputSchema", {}).get("properties", {}).get("action", {}).get("enum") or []
        actions = [str(item) for item in enum]
    except Exception:  # noqa: BLE001
        actions = []
    covered: set[str] = set()
    for task in tasks:
        if task.get("expect", {}).get("action"):
            covered.add(str(task["expect"]["action"]))
        elif task.get("args", {}).get("action"):
            covered.add(str(task["args"]["action"]))
    return {
        "actions_total": len(actions),
        "actions": actions,
        "covered": sorted(covered & set(actions)) if actions else sorted(covered),
        "missing": sorted(set(actions) - covered) if actions else [],
        "coverage_pct": (round(len(covered & set(actions)) / len(actions) * 100.0, 1)
                         if actions else 0.0),
    }


# ---------------------------------------------------------------------------
# 渲染
# ---------------------------------------------------------------------------
def fmt_int(value: Any) -> str:
    """千分位整数。"""
    try:
        return f"{int(round(float(value))):,}"
    except (TypeError, ValueError):
        return str(value)


def render_markdown(report: dict[str, Any]) -> str:
    """把基准结果渲染成 markdown。"""
    env = report.get("env") or {}
    cov = report.get("coverage") or {}
    agg = report.get("aggregate") or {}
    det = report.get("determinism") or {}
    lines = ["# DAH 工具组基准", ""]
    lines.append(f"模式：**{report.get('mode')}** ｜ 轮数 {report.get('runs')} ｜ "
                 f"Python {env.get('python', '?')} ｜ dah {env.get('dah_version', '?')} ｜ "
                 f"group {env.get('toolgroup_version', '?')}")
    sources = env.get("sources") or {}
    if sources:
        snap = sources.get("toolgroup") or {}
        lines.append(f"被测源码快照：`toolgroup` {snap.get('size')}B/{snap.get('sha256')}")
    lines.append(f"canonical action 覆盖：**{len(cov.get('covered') or [])}/{cov.get('actions_total')}**"
                 + (f"（缺：{', '.join(cov['missing'])}）" if cov.get("missing") else "（全覆盖）"))
    lines.append("")

    lines += ["## 1. 任务结果", "",
              "| 任务 | 类别 | 期望 action/ok | 实际 action/ok | tokens | budget | 延迟ms | 结果 |",
              "|---|---|---|---|---|---|---|---|"]
    for index, record in enumerate(report.get("tasks") or [], start=1):
        expect = record.get("expect") or {}
        actual = record.get("actual") or {}
        expect_text = f"{expect.get('action') or '—'}/{'ok' if expect.get('ok') else ('fail' if expect.get('ok') is False else '—')}"
        actual_text = f"{actual.get('action') or '—'}/{'ok' if actual.get('ok') else 'fail'}"
        mark = "✅" if record.get("pass") else "❌"
        lines.append(f"| {index}. `{record['id']}` | {record['kind']} | {expect_text} | {actual_text} | "
                     f"{fmt_int(actual.get('est_tokens'))} | {actual.get('budget', '—')} | "
                     f"{actual.get('latency_ms', '—')} | {mark} |")
    lines.append("")

    failed = [record for record in report.get("tasks") or [] if not record.get("pass")]
    if failed:
        lines += ["### 失败明细", ""]
        for record in failed:
            lines.append(f"- `{record['id']}`（{record['kind']}）：" + "；".join(record.get("failures") or []))
            if record.get("error"):
                lines.append(f"  - 异常：{record['error']}")
        lines.append("")

    lines += ["## 2. 聚合", "",
              f"- **ok_rate = {agg.get('ok_rate')}%**"
              f"（{agg.get('expected_ok_passed')}/{agg.get('expected_ok_tasks')} 个「预期 ok」任务真的完成）",
              f"- 任务构成：预期 ok {agg.get('expected_ok_tasks')} + 预期 fail（降级）"
              f"{agg.get('degrade_tasks')} + 不断言 ok {agg.get('ok_not_asserted')} = {agg.get('tasks')}",
              f"- 降级诚实率 = {agg.get('degrade_honesty_rate')}%"
              f"（{agg.get('degrade_honest')}/{agg.get('degrade_tasks')} 个降级用例如实返回 ok=false）"
              + ("　←（real-sidecars 模式不判降级：sidecar 可用性由本机决定，故降级用例被降级为「只记录」）"
                 if report.get("mode", "").startswith("real") else ""),
              f"- 路由正确率 = {agg.get('routing_accuracy')}%"
              f"（{agg.get('routed_tasks')} 个有期望 action 的任务）",
              f"- 全部任务通过率 = {agg.get('pass_rate')}%"
              f"（{agg.get('passed')}/{agg.get('tasks')}，含降级/预算断言）",
              f"- 输出 tokens：中位数 {fmt_int(agg.get('tokens_median'))} ／ 最大 "
              f"{fmt_int(agg.get('tokens_max'))} ／ 合计 {fmt_int(agg.get('tokens_total'))}",
              f"- 预算合规：{'✅ 全部 tokens ≤ budget' if not agg.get('over_budget_count') else '❌ 超预算 ' + ', '.join(agg.get('over_budget_ids') or [])}"
              f"（超预算 {agg.get('over_budget_count')} 条）",
              f"- 延迟：p50 {agg.get('latency_p50_ms')}ms ／ p95 {agg.get('latency_p95_ms')}ms ／ "
              f"max {agg.get('latency_max_ms')}ms",
              f"- 单块文本/无 structuredContent："
              f"{'✅' if agg.get('single_block_all') else '❌'} / "
              f"{'✅' if agg.get('no_structured_all') else '❌'}", ""]

    lines += ["## 3. 确定性（连跑比对）", ""]
    if det.get("deterministic") is None:
        lines.append(f"- {det.get('note')}")
    else:
        lines.append(f"- action/ok 一致：{'✅ 是' if det.get('deterministic') else '❌ 有差异'}"
                     f"（{det.get('runs')} 轮）")
        for item in det.get("action_ok_mismatches") or []:
            lines.append(f"  - {item}")
        lines.append(f"- 正文一致（去掉延迟/log 行）："
                     f"{'✅ 是' if det.get('text_deterministic') else '❌ 有差异：' + ', '.join(det.get('text_mismatch_ids') or [])}")
        if det.get("text_excluded_ids"):
            lines.append(f"- 正文比对排除：{', '.join(det['text_excluded_ids'])}"
                         "（证据文案依赖进程内 sidecar 缓存状态，不属随机性）")
        lines.append("")
    if report.get("errors"):
        lines += ["## 4. 运行异常", ""] + [f"- {item}" for item in report["errors"]] + [""]
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 环境与主流程
# ---------------------------------------------------------------------------
def make_workspace(root: Path) -> Path:
    """确定性 fixture 工作区（供 verify/bigproject/context 使用）。"""
    workspace = root / "proj"
    dah_dir = workspace / ".dah"
    dah_dir.mkdir(parents=True, exist_ok=True)
    (dah_dir / "status.json").write_text(
        json.dumps({"phase": "impl", "milestones": [{"seq": 1, "status": "passed"}]},
                   ensure_ascii=False, indent=2), encoding="utf-8")
    (dah_dir / "state.json").write_text(
        json.dumps({"phase": "impl", "status": "running", "next_action": "跑 milestone 2 门禁"},
                   ensure_ascii=False, indent=2), encoding="utf-8")
    return workspace


def setup_env() -> dict[str, Any]:
    """导入 dah 之前把数据目录隔离到临时目录（log/calls.jsonl 都不落进仓库）。"""
    root = Path(tempfile.mkdtemp(prefix="dah_bench_toolgroup_"))
    data_dir = root / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    os.environ["DAH_DATA_DIR"] = str(data_dir)
    return {"root": str(root), "data_dir": str(data_dir)}


def build_report(runs: int, real_sidecars: bool, est: Callable[[str], int],
                 est_source: str, isolated: dict[str, Any]) -> tuple[dict[str, Any], int]:
    """执行基准，返回 (报告, 退出码)。"""
    import platform  # noqa: PLC0415

    import dah  # noqa: PLC0415
    import dah.toolgroup as toolgroup  # noqa: PLC0415

    workspace = make_workspace(Path(isolated["root"]))
    tasks = build_tasks(str(workspace))
    server = toolgroup.build_server()

    report: dict[str, Any] = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "mode": "real-sidecars" if real_sidecars else "offline(禁网+禁sidecar)",
        "runs": runs,
        "env": {
            "python": platform.python_version(),
            "dah_version": str(getattr(dah, "__version__", "?")),
            "toolgroup_version": str(getattr(toolgroup, "TOOLGROUP_VERSION", "?")),
            "est_tokens_source": est_source,
            "data_dir": isolated["data_dir"],
            "workspace": str(workspace),
            "sources": {
                "toolgroup": file_snapshot(REPO_ROOT / "dah" / "toolgroup.py"),
                "mcp_server": file_snapshot(REPO_ROOT / "dah" / "mcp_server.py"),
                "server_core": file_snapshot(REPO_ROOT / "dah" / "mcp" / "server_core.py"),
            },
        },
        "coverage": coverage(server, tasks),
        "errors": [],
    }

    runner = BenchRunner()
    try:
        if not real_sidecars:
            patch_offline(runner)
        records_runs: list[list[dict[str, Any]]] = []
        for index in range(runs):
            records = run_all(server, tasks, est, real_sidecars)
            records_runs.append(records)
            print(f"[bench] 第 {index + 1}/{runs} 轮完成："
                  f"{sum(1 for item in records if item['pass'])}/{len(records)} 通过", file=sys.stderr)
        report["tasks"] = records_runs[0]
        report["aggregate"] = aggregate(records_runs[0])
        report["determinism"] = determinism(records_runs)
    finally:
        runner.close()

    exit_code = 0
    if report["aggregate"]["failed"]:
        exit_code = 1
    if report["determinism"].get("deterministic") is False:
        exit_code = 1
    return report, exit_code


def main(argv: list[str] | None = None) -> int:
    """入口：跑基准 → 打印 markdown →（--json）落盘 JSON。"""
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):  # pragma: no cover
        pass
    parser = argparse.ArgumentParser(
        prog="python scripts/bench_toolgroup.py",
        description="DAH 工具组基准（ok_rate/路由/延迟/tokens/预算/确定性）",
    )
    parser.add_argument("--json", action="store_true",
                        help=f"把结构化结果写入 {DEFAULT_JSON.relative_to(REPO_ROOT)}")
    parser.add_argument("--real-sidecars", action="store_true",
                        help="使用本机真实 sidecar / 真实联网（默认禁网，用 monkeypatch 验证降级）")
    parser.add_argument("--runs", type=int, default=DEFAULT_RUNS, help="跑几轮比对确定性（默认 2）")
    parser.add_argument("--keep-tmp", action="store_true", help="保留临时数据目录（调试用）")
    args = parser.parse_args(argv)

    isolated = setup_env()
    print(f"[bench] 数据目录（隔离）：{isolated['data_dir']}", file=sys.stderr)
    est, est_source = resolve_est_tokens()

    try:
        report, exit_code = build_report(max(1, args.runs), args.real_sidecars,
                                         est, est_source, isolated)
    except Exception as exc:  # noqa: BLE001 - 顶层兜底：打印真实错误
        print(f"[bench] 基准失败：{type(exc).__name__}: {exc}", file=sys.stderr)
        return 1

    print(render_markdown(report))
    if args.json:
        BENCH_DIR.mkdir(parents=True, exist_ok=True)
        # 正文很长且已逐项统计，落盘时裁掉每任务的原始 text（保留 head/next 足够复核）
        for record in report.get("tasks") or []:
            record["actual"].pop("text", None)
        DEFAULT_JSON.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n",
                                encoding="utf-8")
        print(f"\n[bench] JSON 已写入：{DEFAULT_JSON}", file=sys.stderr)
    if not args.keep_tmp:
        shutil.rmtree(Path(isolated["root"]), ignore_errors=True)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
