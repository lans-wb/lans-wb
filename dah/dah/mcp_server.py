"""DAH MCP server 入口：`python -m dah.mcp_server`（OWNED BY teammate: mcp-server）。

把 DAH 的确定性能力暴露给 DSH（通过 @deepseek-ai/dsh-mcp-client 拉起 stdio 传输）。
工具前缀在 DSH 侧是 `mcp__dah__*`。

设计约定：
- **零第三方依赖**：只 import 标准库 + dah 自身；工具 handler 内部懒导入 dah 子系统，
  某个子系统没装好/没实现时只让该工具返回 isError，不拖垮整个 server；
- **stdout 只写协议消息**：日志一律 stderr（server_core 还会把工具意外的 stdout 重定向掉）；
- **结构化返回**：每个工具返回 dict（含中文 `summary` + 结构化字段），server_core 统一包装；
- **长任务**：`run`/`gate`/`research` 这类长任务由 DSH 客户端用 toolCallTimeoutMs 控制总超时；
  工具自身对子进程（sidecar）调用有显式 timeout_s 参数，默认值保守（120s）。

工具清单（23 个）：
    intent / clarify / spec / plan / run / gate / status / capability /
    reason / context / experience / research / bridge_status / computer /
    bigproject_state / bigproject_resume / bigproject_impact / bigproject_scale / bigproject_rename /
    think / design / visual / lesson
"""

from __future__ import annotations

import argparse
import inspect
import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Sequence

from . import paths, util
from .mcp.protocol import (
    encode,
    normalize_tool_result,
    notification,
    prop,
    request,
)
from .mcp.server_core import MCPServer

#: MCP 服务名（DSH 侧 serverName: dah → 工具前缀 mcp__dah__*）
SERVER_NAME = "dah"
SERVER_VERSION = "1.2.0"

#: 给模型看的服务说明（会进 initialize 的 instructions）：23 个工具速查 + 推荐调用顺序
INSTRUCTIONS = """DAH v0.6 是本地确定性 Agent 内核（纯 Python，不调用任何 LLM/外部 API）。共 23 个 MCP 工具（前缀 mcp__dah__*）：

【需求与规格】intent（意图门控：需求是否够明确）→ clarify（澄清问题，按 VoI 排序）→ spec（生成/冻结 SPEC.md）
【计划与交付】plan（SPEC→任务 DAG）→ run（真实交付：生成→里程碑门禁→归因修复→报告）→ gate（重跑门禁）→ status（断点状态）
【推理与思考】reason（真实规则引擎：mode=failure 失败归因 / spec 规格评审 / risk 计划风险登记 / decision 多准则决策）→ think（把推理/决策步骤逐条展开成「大声思考」，非 LLM 生发）→ experience（L0/L1/L2 经验检索）
【反思学习】lesson（失败→修复→结构化经验→自动检查项：list/search/stats/govern/probe）
【设计与视觉】design（复用 DSH ui-ux-pro-max 离线数据给出配色/字体/版式/UX 规则）→ visual（本机截图 + 本地多模态视觉评审）
【上下文与能力】context（事实账本 add/search/pack，跨会话保真）→ capability（能力边界）
【大项目】bigproject_state（阶段/里程碑/漂移）→ bigproject_resume（断点续跑计划）→ bigproject_impact（改动影响面与建议任务）→ bigproject_scale（SPEC 或合成项目规模规划）→ bigproject_rename（默认 dry-run，apply=true 才改文件）
【本地副脑】research（多查询研究：本地 RAG + Web、跨源一致、证据缺口）→ bridge_status（slm/guard/pc 状态）→ computer（本机屏幕/窗口/键鼠）

推荐顺序：先 intent 判断需求是否明确；不明确就用 clarify 提问、用 spec 冻结规格；然后 plan 规划、run 交付（失败用 reason(mode=failure) 归因、gate 复验）；需要解释「为什么这么判断」用 think；失败修复成功后用 lesson 查经验、probe 做预防检查；做界面先用 design 拿设计系统、再用 visual 做视觉验收；跨轮细节用 context 保存/检索；大项目排查按 bigproject_state→bigproject_resume→bigproject_impact→bigproject_rename 的顺序（rename 默认只预览）；需要外部资料用 research；需要操作本机用 computer（危险动作先确认）。长任务（run/gate/research）超时由客户端 toolCallTimeoutMs 控制。"""

#: 上下文工具在未提供 workspace 时使用的全局库（与 CLI `dah context` 一致）
_DEFAULT_CONTEXT_DB_LABEL = "data/context.db"

#: sidecar 工具清单缓存（同一 server：进程内只拉一次；bridge_status(probe) 可强制刷新）
_SIDECAR_TOOL_CACHE: dict[str, list[dict[str, Any]]] = {}

#: Windows 下隐藏子进程控制台窗口（sidecar 拉起时不闪窗）
_CREATION_FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0

#: sidecar 子进程统一 UTF-8 输出，避免 Windows 控制台代码页干扰协议流
_SIDECAR_ENV = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUNBUFFERED": "1"}


class ToolUnavailable(RuntimeError):
    """子系统/依赖不可用（例如某 sidecar 未安装）；server 会把它转成 isError。"""


# ---------------------------------------------------------------------------
# 参数归一化（MCP 客户端可能传 int/bool/str/list，统一在这里收口）
# ---------------------------------------------------------------------------
def _as_text(value: Any, default: str = "") -> str:
    if value is None:
        return default
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (int, float, bool)):
        return str(value)
    return default


def _as_int(value: Any, default: int, *, minimum: int | None = None, maximum: int | None = None) -> int:
    if isinstance(value, bool):
        result = int(value)
    else:
        try:
            result = int(value)
        except (TypeError, ValueError):
            result = default
    if minimum is not None:
        result = max(minimum, result)
    if maximum is not None:
        result = min(maximum, result)
    return result


def _as_float(value: Any, default: float, *, minimum: float | None = None, maximum: float | None = None) -> float:
    try:
        result = float(value)
    except (TypeError, ValueError):
        result = default
    if minimum is not None:
        result = max(minimum, result)
    if maximum is not None:
        result = min(maximum, result)
    return result


def _as_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "y", "on")
    return default


def _as_str_list(value: Any) -> list[str]:
    """接受字符串 / 字符串数组，返回去空白、去重保序的字符串列表。"""
    if value is None:
        return []
    if isinstance(value, str):
        items = [value]
    elif isinstance(value, (list, tuple)):
        items = [str(item) for item in value]
    else:
        items = [str(value)]
    result: list[str] = []
    for item in items:
        text = item.strip()
        if text and text not in result:
            result.append(text)
    return result


def _parse_answers(raw: Any) -> dict[str, str]:
    """把 ["key=value", ...] 解析成 dict（也接受 dict 输入）。"""
    if raw is None:
        return {}
    if isinstance(raw, dict):
        return {str(key).strip(): str(value).strip() for key, value in raw.items() if str(key).strip()}
    answers: dict[str, str] = {}
    for item in _as_str_list(raw):
        if "=" in item:
            key, value = item.split("=", 1)
            if key.strip():
                answers[key.strip()] = value.strip()
    return answers


def _require(args: dict[str, Any], key: str, *, kind: str = "text") -> Any:
    """取必需参数（server_core 已检查存在性，这里再做非空校验）。"""
    value = args.get(key)
    if kind == "text":
        text = _as_text(value)
        if not text:
            raise ValueError(f"参数 {key} 不能为空")
        return text
    return value


# ---------------------------------------------------------------------------
# sidecar（slm / guard / pc）stdio MCP 调用：复用 dah.mcp.protocol，不重写协议
# ---------------------------------------------------------------------------
def _sidecar_spec(server: str) -> dict[str, Any]:
    """返回 sidecar 启动规格；模块/解释器缺失时抛 ToolUnavailable（明确原因）。"""
    spec = paths.mcp_server_spec(server)
    if spec is None:
        raise ToolUnavailable(f"未知 sidecar: {server}（可选: {', '.join(sorted(paths.MCP_SERVERS))}）")
    module_path = paths.SIDECAR_ROOT / (str(spec["module"]).replace(".", "/") + ".py")
    if not module_path.is_file():
        raise ToolUnavailable(f"{server} sidecar 模块不存在: {module_path}")
    if not Path(str(spec["command"])).is_file():
        raise ToolUnavailable(f"{server} sidecar 解释器不存在: {spec['command']}")
    return spec


def _sidecar_roundtrip(
    server: str, messages: Sequence[dict[str, Any]], *, timeout: float
) -> tuple[list[dict[str, Any]], str]:
    """交互式 stdio 往返：发消息 → 读到期望响应 → 关 stdin 收尾。

    注意不能"一次性写完就关 stdin"：sidecar 里像 rag_search/web_search 这类工具会走
    内部 HTTP 服务，stdin 提前 EOF 会触发服务端收尾、把在途连接掐断（表现为
    "Connection closed"）。这里保持管道打开，边读 stdout 边排空 stderr，拿到响应后再收。
    """
    spec = _sidecar_spec(server)
    command = [str(spec["command"]), *[str(item) for item in spec["args"]]]
    cwd = str(spec.get("cwd") or "") or None
    try:
        process = subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=cwd,
            env=_SIDECAR_ENV,
            creationflags=_CREATION_FLAGS,
        )
    except OSError as exc:
        raise ToolUnavailable(f"{server} sidecar 启动失败: {type(exc).__name__}: {exc}") from exc

    stdout_queue: queue.Queue[bytes | None] = queue.Queue()
    stderr_chunks: list[bytes] = []

    def _pump_stdout() -> None:
        try:
            assert process.stdout is not None
            while True:
                line = process.stdout.readline()
                if not line:
                    break
                stdout_queue.put(line)
        finally:
            stdout_queue.put(None)

    def _pump_stderr() -> None:
        try:
            assert process.stderr is not None
            while True:
                chunk = process.stderr.readline()
                if not chunk:
                    break
                stderr_chunks.append(chunk)
                if len(stderr_chunks) > 400:  # 防止 sidecar 日志把内存打满
                    del stderr_chunks[:200]
        except (OSError, ValueError):
            pass

    threading.Thread(target=_pump_stdout, daemon=True).start()
    threading.Thread(target=_pump_stderr, daemon=True).start()
    expected_ids = {message["id"] for message in messages if isinstance(message.get("id"), int)}
    responses: list[dict[str, Any]] = []
    found: set[int] = set()
    try:
        assert process.stdin is not None
        process.stdin.write(b"".join(encode(message) for message in messages))
        process.stdin.flush()
        deadline = time.monotonic() + timeout
        while expected_ids - found:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ToolUnavailable(f"{server} sidecar 调用超时（{timeout:.0f}s）")
            try:
                line = stdout_queue.get(timeout=remaining)
            except queue.Empty:
                raise ToolUnavailable(f"{server} sidecar 调用超时（{timeout:.0f}s）") from None
            if line is None:
                break  # sidecar 已退出，交给上层按"无响应"报错
            try:
                message = json.loads(line.decode("utf-8", "replace"))
            except ValueError:
                continue  # 非协议输出（启动日志等）忽略
            if not isinstance(message, dict):
                continue
            responses.append(message)
            msg_id = message.get("id")
            if isinstance(msg_id, int) and msg_id in expected_ids:
                found.add(msg_id)
    finally:
        try:
            process.stdin.close()
        except (OSError, ValueError):
            pass
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:  # pragma: no cover - 极端情况
                pass
    return responses, b"".join(stderr_chunks).decode("utf-8", "replace")


def _find_response(responses: Sequence[dict[str, Any]], msg_id: int) -> dict[str, Any] | None:
    for message in responses:
        if message.get("id") != msg_id:
            continue
        if "result" in message or "error" in message:
            return message
    return None


def _sidecar_initialize_messages() -> list[dict[str, Any]]:
    """sidecar 只用于一次性取数：initialize 用保守版本，随后直接 tools/call。"""
    return [
        request(
            1,
            "initialize",
            {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "dah-mcp-server", "version": SERVER_VERSION},
            },
        ),
        notification("notifications/initialized"),
    ]


def call_sidecar_tool(
    server: str, tool: str, arguments: dict[str, Any], *, timeout: float = 120.0
) -> dict[str, Any]:
    """调用 sidecar 的一个 MCP 工具，返回 normalize_tool_result 结果（ok/text/data/error）。"""
    messages = [
        *_sidecar_initialize_messages(),
        request(2, "tools/call", {"name": tool, "arguments": dict(arguments)}),
    ]
    responses, stderr = _sidecar_roundtrip(server, messages, timeout=timeout)
    init = _find_response(responses, 1)
    if init is None or "error" in init:
        detail = ""
        if init and isinstance(init.get("error"), dict):
            detail = str(init["error"].get("message") or "")
        raise ToolUnavailable(f"{server} sidecar initialize 失败: {detail or stderr[-400:] or '无响应'}")
    call = _find_response(responses, 2)
    if call is None:
        raise ToolUnavailable(f"{server} sidecar 未返回 tools/call 响应: {stderr[-400:] or '无输出'}")
    if "error" in call:
        error = call.get("error") or {}
        message = str(error.get("message") or error)
        return {"ok": False, "text": f"{server}.{tool} 失败: {message}", "data": {}, "error": message, "raw": call}
    normalized = normalize_tool_result(call.get("result") or {})
    if stderr.strip():
        normalized["stderr_tail"] = stderr.strip()[-400:]
    return normalized


def list_sidecar_tools(server: str, *, timeout: float = 60.0, force: bool = False) -> list[dict[str, Any]]:
    """列出 sidecar 的工具定义（进程内缓存；force=True 强制重新拉起）。"""
    if not force and server in _SIDECAR_TOOL_CACHE:
        return _SIDECAR_TOOL_CACHE[server]
    messages = [*_sidecar_initialize_messages(), request(2, "tools/list", {})]
    responses, stderr = _sidecar_roundtrip(server, messages, timeout=timeout)
    init = _find_response(responses, 1)
    if init is None or "error" in init:
        raise ToolUnavailable(f"{server} sidecar initialize 失败: {stderr[-400:] or '无响应'}")
    listing = _find_response(responses, 2)
    if listing is None or "error" in listing:
        raise ToolUnavailable(f"{server} sidecar tools/list 失败: {stderr[-400:] or '无响应'}")
    tools = (listing.get("result") or {}).get("tools")
    if not isinstance(tools, list):
        raise ToolUnavailable(f"{server} sidecar tools/list 返回结构异常")
    _SIDECAR_TOOL_CACHE[server] = tools
    return tools


def _sidecar_sources(result: dict[str, Any], *, limit: int) -> list[dict[str, Any]]:
    """从 sidecar 结果里尽量抽取来源条目（url/title/snippet）。"""
    data = result.get("data")
    candidates: list[Any] = []
    if isinstance(data, list):
        candidates = data
    elif isinstance(data, dict):
        for key in ("sources", "results", "citations", "evidence", "hits", "items"):
            value = data.get(key)
            if isinstance(value, list):
                candidates = value
                break
    if not candidates and result.get("text"):
        candidates = [{"title": str(result["text"])[:200]}]
    sources: list[dict[str, Any]] = []
    for item in candidates[: max(1, limit)]:
        if isinstance(item, dict):
            url = item.get("url") or item.get("source") or item.get("path") or ""
            title = item.get("title") or item.get("citation") or item.get("name") or ""
            snippet = (
                item.get("snippet")
                or item.get("text")
                or item.get("excerpt")
                or item.get("content")
                or ""
            )
            sources.append({"url": str(url), "title": str(title)[:200], "snippet": str(snippet)[:300]})
        elif isinstance(item, str):
            sources.append({"url": "", "title": item[:200], "snippet": ""})
    return sources


# ---------------------------------------------------------------------------
# 工具实现（每个都在 handler 内部懒导入 dah 子系统）
# ---------------------------------------------------------------------------
def tool_intent(args: dict[str, Any]) -> dict[str, Any]:
    """① 意图门控：判断需求是否明确、缺哪些澄清维度。"""
    from .intent import detect, explain

    text = _require(args, "text")
    result = detect(text, context=_as_text(args.get("context")))
    return {"summary": explain(result), "intent": result.to_dict()}


def tool_clarify(args: dict[str, Any]) -> dict[str, Any]:
    """② 澄清问题（VoI 排序）+ 规格文档草稿。"""
    from .clarify import build_spec, questions_for, render_questions
    from .intent import detect

    text = _require(args, "text")
    limit = _as_int(args.get("limit"), 5, minimum=1, maximum=20)
    answers = _parse_answers(args.get("answers"))
    intent = detect(text)
    questions = questions_for(intent, limit=limit)
    spec = build_spec(text, answers, intent=intent)
    return {
        "summary": render_questions(questions),
        "intent": intent.to_dict(),
        "questions": [item.to_dict() for item in questions],
        "spec": spec.to_dict(),
    }


def tool_spec(args: dict[str, Any]) -> dict[str, Any]:
    """② 生成/冻结规格确认书（SPEC.md 文本 + 校验问题）。"""
    from .clarify import build_spec
    from .intent import detect
    from .spec import freeze, to_markdown, validate

    text = _require(args, "text")
    answers = _parse_answers(args.get("answers"))
    intent = detect(text)
    blueprint = None
    try:
        from .patterns import parse_blueprint

        parsed = parse_blueprint(text)
        if parsed.modules:
            blueprint = parsed.to_dict()
    except Exception:  # noqa: BLE001 - 没有 blueprint 也能生成规格
        blueprint = None
    spec = build_spec(text, answers, intent=intent, blueprint=blueprint)
    problems = validate(spec)
    if not problems:
        spec = freeze(spec)
    markdown = to_markdown(spec)
    out = _as_text(args.get("out"))
    if out:
        util.write_text(out, markdown)
    summary = (
        f"规格 {spec.project_key}：status={spec.status}，校验问题 {len(problems)} 条"
        + (f"，已写入 {out}" if out else "（未落盘；需要文件可传 out）")
    )
    return {
        "summary": summary,
        "markdown": markdown,
        "spec": spec.to_dict(),
        "problems": problems,
        "out": out,
    }


def tool_plan(args: dict[str, Any]) -> dict[str, Any]:
    """③ 从 SPEC.md 生成任务 DAG（只规划不执行）。"""
    from .patterns import parse_blueprint
    from .planner import plan_project, plan_to_guard_tasks, validate_plan
    from .spec import from_markdown

    spec_path = Path(_require(args, "spec_path"))
    if not spec_path.is_file():
        raise FileNotFoundError(f"SPEC 文件不存在: {spec_path}")
    spec_text = util.read_text(spec_path)
    spec = from_markdown(spec_text)
    blueprint = None
    try:
        parsed = parse_blueprint(spec_text)
        if parsed.modules:
            blueprint = parsed
    except Exception:  # noqa: BLE001
        blueprint = None
    plan = plan_project(spec, blueprint=blueprint)
    problems = validate_plan(plan)
    guard_tasks = plan_to_guard_tasks(plan)
    workspace = _as_text(args.get("workspace"))
    written = ""
    if workspace:
        target = Path(workspace) / ".dah"
        util.write_json(target / "plan.json", plan.to_dict())
        util.write_json(target / "guard_tasks.json", guard_tasks)
        written = str(target / "plan.json")
    summary = (
        f"计划 {plan.plan_id}：{len(plan.tasks)} 个任务 / {len(plan.layers)} 层（mode={plan.mode}），"
        f"校验问题 {len(problems)} 条" + (f"，已写入 {written}" if written else "")
    )
    return {
        "summary": summary,
        "plan": plan.to_dict(),
        "guard_tasks": guard_tasks,
        "problems": problems,
        "spec_path": str(spec_path),
        "plan_path": written,
    }


def tool_run(args: dict[str, Any]) -> dict[str, Any]:
    """③④⑤⑥ 真实交付项目：生成 → 里程碑门禁 → 归因修复 → 报告（长任务）。"""
    from .patterns import parse_blueprint
    from .project import ProjectDriver
    from .spec import from_markdown

    spec_path = Path(_require(args, "spec_path"))
    if not spec_path.is_file():
        raise FileNotFoundError(f"SPEC 文件不存在: {spec_path}")
    spec_text = util.read_text(spec_path)
    spec = from_markdown(spec_text)
    blueprint = None
    try:
        parsed = parse_blueprint(spec_text)
        if parsed.modules:
            blueprint = parsed
    except Exception:  # noqa: BLE001
        blueprint = None
    workspace = _as_text(args.get("workspace")) or str(
        paths.workspace_for(spec.project_key or spec_path.stem)
    )
    reporter = lambda message: print(f"[dah-run] {message}", file=sys.stderr, flush=True)  # noqa: E731
    driver = ProjectDriver(
        workspace,
        spec,
        blueprint=blueprint,
        cleanroom=_as_bool(args.get("cleanroom"), False),
        max_repairs=_as_int(args.get("max_repairs"), 2, minimum=0, maximum=10),
        spec_text=spec_text,
        reporter=reporter,
    )
    result = driver.run()
    summary = (
        f"项目交付状态: {result.status}（阶段 {result.phase}，用时 {result.duration_ms}ms）\n"
        f"工作区: {result.workspace}\n"
        f"门禁: {[(gate.kind, gate.status) for gate in result.gates]}"
    )
    if result.next_actions:
        summary += "\n下一步: " + "；".join(result.next_actions[:3])
    return {"summary": summary, "result": result.to_dict()}


def tool_gate(args: dict[str, Any]) -> dict[str, Any]:
    """④ 对项目工作区跑门禁（milestone / cleanroom）。"""
    from .guard_bridge import GuardBridge, summarize_gate

    workspace = Path(_require(args, "workspace")).resolve()
    if not workspace.is_dir():
        raise FileNotFoundError(f"工作区不存在: {workspace}")
    bridge = GuardBridge(workspace)
    if _as_bool(args.get("cleanroom"), False):
        raw = bridge.gate("cleanroom", keep_env=_as_bool(args.get("keep_env"), False))
        gate = summarize_gate(raw, kind="cleanroom")
        label = "cleanroom"
    else:
        milestone = _as_int(args.get("milestone"), 1, minimum=1, maximum=99)
        raw = bridge.gate("milestone", milestone)
        gate = summarize_gate(raw, kind="milestone")
        label = f"milestone L{milestone}"
    util.write_json(workspace / ".dah" / f"gate_mcp_{label.replace(' ', '_')}.json", raw)
    # 门禁**跑不起来**时（例如"该工作区还没有项目，先 project_init"），真实原因在 raw.error/hint，
    # 而 summarize_gate 只给出 status=failed + 空的 failed_checks → 正文只剩「门禁 failed」，
    # 模型拿不到任何可操作信息（第 57 轮实测）。这里把底层原因透到 gate 上并写进 summary。
    bridge_error = ""
    bridge_hint = ""
    if isinstance(raw, dict) and not raw.get("ok", True):
        bridge_error = str(raw.get("error") or "").strip()
        bridge_hint = str(raw.get("hint") or "").strip()
    gate_payload = gate.to_dict()
    if bridge_error:
        gate_payload["error"] = bridge_error
    if bridge_hint:
        gate_payload["hint"] = bridge_hint
    # guard 侧最有价值的可操作信息在 raw 的 reason/next_action/extra_hint 里
    # （例如 status=blocked 时「项目还没有登记计划（project_plan）」+「先调用 project_plan」），
    # 而 summarize_gate 不保留这三个键 → verify 正文只剩「blocked」，模型不知该做什么。
    if isinstance(raw, dict):
        for key in ("reason", "next_action", "extra_hint"):
            value = str(raw.get(key) or "").strip()
            if value and not gate_payload.get(key):
                gate_payload[key] = value
    summary = f"门禁 {label}：{gate.status}"
    if bridge_error:
        summary += f"\n未能执行: {bridge_error[:400]}"
    if gate_payload.get("reason"):
        summary += f"\n未通过原因: {str(gate_payload['reason'])[:400]}"
    if bridge_hint or gate_payload.get("next_action") or gate_payload.get("extra_hint"):
        hint_text = bridge_hint or str(gate_payload.get("next_action")
                                       or gate_payload.get("extra_hint") or "")
        summary += f"\n修复方向: {hint_text[:400]}"
    if gate.failed_checks:
        summary += "\n失败项: " + "；".join(gate.failed_checks[:10])
    if gate.detail:
        summary += f"\n详情: {gate.detail[:800]}"
    return {"summary": summary, "gate": gate_payload, "raw": raw}


def tool_status(args: dict[str, Any]) -> dict[str, Any]:
    """⑤ 项目状态 / 下一步（读 .dah/status.json、state.json、guard 状态）。"""
    workspace = Path(_require(args, "workspace")).resolve()
    status = util.read_json(workspace / ".dah" / "status.json", {})
    state = util.read_json(workspace / ".dah" / "state.json", {})
    guard_state: dict[str, Any] = {}
    try:
        from .guard_bridge import GuardBridge

        guard_state = GuardBridge(workspace).state()
    except Exception as exc:  # noqa: BLE001 - guard 不可用时降级，不阻断状态查询
        guard_state = {"available": False, "error": f"{type(exc).__name__}: {exc}"}
    # guard.state() 对"没有项目的工作区"也返回 {"ok": False, "error": ...}，不算找到项目
    guard_has_project = bool(isinstance(guard_state, dict) and guard_state.get("ok"))
    found = bool(status or state or guard_has_project)
    if found:
        phase = state.get("phase") if isinstance(state, dict) else ""
        status_text = state.get("status") if isinstance(state, dict) else ""
        next_action = (state.get("next_action") if isinstance(state, dict) else "") or ""
        summary = f"工作区 {workspace}：phase={phase or '?'} status={status_text or '?'}"
        if next_action:
            summary += f"，下一步: {next_action}"
    else:
        summary = f"工作区 {workspace} 下没有找到 DAH 项目状态（先跑 run 或 init）"
    return {
        "summary": summary,
        "found": found,
        "workspace": str(workspace),
        "status": status,
        "state": state,
        "guard_state": guard_state,
    }


def tool_capability(args: dict[str, Any]) -> dict[str, Any]:
    """⑧ 能力边界目录：能交付什么 / 不能交付什么 / 生成模式目录。"""
    from .project import capability_catalog

    catalog = capability_catalog()
    can = catalog.get("can_deliver") if isinstance(catalog, dict) else None
    cannot = catalog.get("cannot_deliver") if isinstance(catalog, dict) else None
    summary = (
        f"能力边界：可交付 {len(can or [])} 类，不可交付 {len(cannot or [])} 类\n"
        + "\n".join(f"- 可: {item}" for item in (can or [])[:4])
        + "\n"
        + "\n".join(f"- 不可: {item}" for item in (cannot or [])[:4])
    )
    return {"summary": summary, "capability": catalog}


def tool_reason(args: dict[str, Any]) -> dict[str, Any]:
    """⑨ 确定性推理（真实引擎 dah.reason）：失败归因 / 规格评审 / 风险登记 / 多准则决策。

    适配层是 `dah.mcp.tools_reason.reason_bundle`：引擎可用时 `engine="dah.reason"`；
    引擎 import/调用异常时 `engine="fallback"`（保留确定性启发式并带 engine_error，
    绝不把启发式伪装成引擎结论）。决策选项支持字符串或
    `{"name": ..., "scores": {"准则": 数值}}`（数值越大越好）。

    返回 `reasoning`：{engine, mode, category, hypotheses(前 3: claim/posterior/support),
    minimal_diagnoses, evidence_chain, contradictions, pending_checks, next_probe,
    confidence, risks(关键词补充扫描), gaps, findings, decision, heuristic, text, ...}。
    """
    from .mcp.tools_reason import reason_bundle

    mode = _as_text(args.get("mode"), "auto") or "auto"
    weights = args.get("weights")
    bundle = reason_bundle(
        text=_as_text(args.get("text")),
        mode=mode,
        options=args.get("options"),
        criteria=args.get("criteria"),
        weights=weights if isinstance(weights, dict) else None,
        spec=_as_text(args.get("spec")),
        plan=args.get("plan"),
        scores=args.get("scores"),
    )
    reasoning = dict(bundle)
    reasoning["engine_available"] = bundle.get("engine") == "dah.reason"
    reasoning["findings"] = list(bundle.get("findings") or [])
    summary = str(bundle.get("text") or "").strip()
    if not summary:
        summary = (
            f"推理完成（engine={bundle.get('engine')}，mode={bundle.get('mode')}，"
            f"置信度 {float(bundle.get('confidence') or 0.0):.2f}）"
        )
    return {"summary": summary, "reasoning": reasoning}


def _context_db_path(workspace: str | Path | None) -> Path:
    """上下文库路径：给定 workspace 用隔离库；否则用全局 data/context.db。"""
    if workspace:
        return Path(workspace) / ".dah" / "context.db"
    paths.ensure_data_dirs()
    return paths.CTX_DB


def tool_context(args: dict[str, Any]) -> dict[str, Any]:
    """⑦ 上下文事实账本：add / search / pack / stats（跨会话不丢细节）。"""
    from .context import ContextStore, extract_facts, pack
    from .schemas import ContextFact

    action = _as_text(args.get("action"))
    workspace = _as_text(args.get("workspace"))
    db_path = _context_db_path(workspace)
    store = ContextStore(db_path)
    try:
        if action == "add":
            facts: list[ContextFact] = []
            raw_facts = args.get("facts")
            if raw_facts is not None:
                if not isinstance(raw_facts, list):
                    raise ValueError("facts 必须是数组")
                for index, item in enumerate(raw_facts):
                    if not isinstance(item, dict):
                        raise ValueError(f"facts[{index}] 必须是对象")
                    text = _as_text(item.get("text")) or _as_text(item.get("value"))
                    if not text:
                        raise ValueError(f"facts[{index}] 缺少 text/value")
                    facts.append(
                        ContextFact(
                            kind=_as_text(item.get("kind"), "fact") or "fact",
                            key=_as_text(item.get("key")),
                            value=_as_text(item.get("value")) or text,
                            text=text,
                            turn=_as_int(item.get("turn"), 0, minimum=0),
                            priority=_as_int(item.get("priority"), 2, minimum=0, maximum=3),
                            source=_as_text(item.get("source"), "user") or "user",
                        )
                    )
            text = _as_text(args.get("text"))
            if text:
                facts.extend(
                    extract_facts(
                        text,
                        turn=_as_int(args.get("turn"), 0, minimum=0),
                        source=_as_text(args.get("source"), "user") or "user",
                    )
                )
            if not facts:
                raise ValueError("add 需要 text 或 facts")
            added = store.add_facts(facts)
            kinds: dict[str, int] = {}
            for fact in facts:
                kinds[fact.kind] = kinds.get(fact.kind, 0) + 1
            return {
                "summary": f"写入 {added} 条事实到 {db_path}（kind: "
                + ", ".join(f"{name}={count}" for name, count in sorted(kinds.items()))
                + "）",
                "added": added,
                "db": str(db_path),
                "facts": [fact.to_dict() for fact in facts],
            }
        if action == "search":
            query = _require(args, "query")
            limit = _as_int(args.get("limit"), 8, minimum=1, maximum=50)
            hits = store.search(query, limit=limit)
            return {
                "summary": f"检索 {query!r} 命中 {len(hits)} 条事实（db={db_path}）",
                "query": query,
                "hits": [fact.to_dict() for fact in hits],
                "db": str(db_path),
            }
        if action == "pack":
            queries = _as_str_list(args.get("queries") or args.get("query"))
            budget = _as_int(args.get("budget_chars"), 4000, minimum=200, maximum=100_000)
            result = pack(store, queries, budget_chars=budget)
            return {
                "summary": f"打包 {result.chars} 字符（预算 {budget}），包含 {len(result.facts_included)} 条、"
                f"丢弃 {len(result.facts_dropped)} 条；小节: {', '.join(result.sections) or '无'}",
                "text": result.text,
                "chars": result.chars,
                "budget_chars": result.budget_chars,
                "sections": result.sections,
                "facts_included": result.facts_included,
                "facts_dropped": result.facts_dropped,
                "db": str(db_path),
            }
        if action == "stats":
            stats = store.stats()
            return {
                "summary": f"上下文库 {stats.get('facts', 0)} 条事实（active {stats.get('active', 0)}，"
                f"tokenizer={stats.get('tokenizer')}）",
                "stats": stats,
            }
        raise ValueError(f"action 非法: {action or '(空)'}（可选: add/search/pack/stats）")
    finally:
        store.close()


def tool_experience(args: dict[str, Any]) -> dict[str, Any]:
    """⑦ 经验库：list / search / stats / govern（L0/L1/L2 轨迹与经验）。"""
    from .experience import ExperienceStore

    action = _as_text(args.get("action"))
    limit = _as_int(args.get("limit"), 10, minimum=1, maximum=50)
    store = ExperienceStore(_as_text(args.get("db")) or None)
    try:
        if action == "list":
            rows = store.trajectories(limit=limit)
            return {"summary": f"最近 {len(rows)} 条轨迹", "trajectories": rows}
        if action == "search":
            query = _as_text(args.get("query"))
            entries = store.search(query, task_type=_as_text(args.get("task_type")), limit=limit)
            return {
                "summary": f"经验检索 {query!r} 命中 {len(entries)} 条",
                "entries": [entry.to_dict() for entry in entries],
            }
        if action == "stats":
            stats = store.stats()
            return {"summary": f"经验库统计: {json.dumps(stats, ensure_ascii=False)[:300]}", "stats": stats}
        if action == "govern":
            governance = store.governance()
            return {"summary": f"经验治理: {json.dumps(governance, ensure_ascii=False)[:300]}", "governance": governance}
        raise ValueError(f"action 非法: {action or '(空)'}（可选: list/search/stats/govern）")
    finally:
        store.close()


def _research_via_sidecar(
    queries: list[str], *, use_rag: bool, limit: int, timeout: float
) -> dict[str, Any]:
    """回退路径：dah.bridge 不可用时，直接调 slm sidecar 的 rag_search / web_search。"""
    results: list[dict[str, Any]] = []
    errors: list[str] = []
    sources: list[dict[str, Any]] = []
    if use_rag:
        per_query = max(1, limit // len(queries))
        for query in queries:
            try:
                normalized = call_sidecar_tool(
                    "slm", "rag_search", {"query": query, "top_k": per_query}, timeout=timeout
                )
            except ToolUnavailable as exc:
                errors.append(str(exc))
                break
            results.append({"query": query, "result": normalized})
            sources.extend(_sidecar_sources(normalized, limit=per_query))
    else:
        try:
            normalized = call_sidecar_tool(
                "slm", "web_search", {"queries": queries, "n": limit}, timeout=timeout
            )
            results.append({"queries": queries, "result": normalized})
            sources.extend(_sidecar_sources(normalized, limit=limit))
        except ToolUnavailable as exc:
            errors.append(str(exc))

    ok = bool(results) and any(bool(item.get("result", {}).get("ok")) for item in results)
    if not results:
        return {
            "summary": "研究失败：slm sidecar 不可用。" + ("；".join(errors) or "未获得结果"),
            "is_error": True,
            "errors": errors,
        }
    summary = (
        f"研究完成（{'本地 RAG' if use_rag else '本地 Web 搜索'}，sidecar 回退）："
        f"{len(queries)} 组查询，来源 {len(sources)} 条"
        + (f"，错误 {len(errors)} 个" if errors else "")
    )
    return {
        "summary": summary,
        "ok": bool(ok),
        "research": {
            "queries": queries,
            "used_rag": use_rag,
            "sources": sources,
            "results": results,
            "errors": errors,
        },
    }


def tool_research(args: dict[str, Any]) -> dict[str, Any]:
    """⑩ 确定性研究：多查询 → 去重 → 抓正文 → 跨源一致（dah.bridge.web，带来源分级）。

    优先使用 `dah.bridge.web.research`（含本地 RAG + Web 检索、来源权威度、证据缺口）；
    桥接层不可用时回退到直接调 slm sidecar 的 RAG/Web 检索。
    """
    queries = _as_str_list(args.get("queries") or args.get("query"))
    if not queries:
        raise ValueError("queries 不能为空（字符串或数组）")
    queries = queries[:4]
    use_rag = _as_bool(args.get("use_rag"), True)
    limit = _as_int(args.get("limit"), 8, minimum=1, maximum=50)
    fetch_top = _as_int(args.get("fetch_top"), 2, minimum=0, maximum=5)
    budget_chars = _as_int(args.get("budget_chars"), 4000, minimum=500, maximum=20000)
    timeout = _as_float(args.get("timeout_s"), 120.0, minimum=5.0, maximum=900.0)

    try:
        from .bridge.web import research as bridge_research

        result = bridge_research(
            queries, use_rag=use_rag, fetch_top=fetch_top, budget_chars=budget_chars
        )
        payload = result.to_dict() if hasattr(result, "to_dict") else dict(result)
        summary = str(payload.get("text") or "").strip()
        if not summary:
            summary = (
                f"研究完成：{len(payload.get('sources') or [])} 条来源，"
                f"{len(payload.get('findings') or [])} 条事实，"
                f"{len(payload.get('gaps') or [])} 个证据缺口"
            )
        return {
            "summary": summary,
            "ok": bool(payload.get("ok", True)),
            "research": payload,
            "engine": "dah.bridge.web",
        }
    except Exception as exc:  # noqa: BLE001 - 桥接层不可用 → sidecar 回退，明确标注
        fallback = _research_via_sidecar(
            queries, use_rag=use_rag, limit=limit, timeout=timeout
        )
        fallback["engine"] = "sidecar-fallback"
        fallback["fallback_reason"] = f"{type(exc).__name__}: {exc}"
        return fallback


def _cheap_bridge_entries() -> list[dict[str, Any]]:
    """不拉起进程的 sidecar 状态（文件级可用性判断）。"""
    from .schemas import BridgeStatus

    entries: list[dict[str, Any]] = []
    for name in sorted(paths.MCP_SERVERS):
        spec = paths.mcp_server_spec(name) or {}
        entries.append(
            BridgeStatus(
                server=name,
                available=paths.mcp_available(name),
                running=False,
                tools=0,
                detail=f"module={spec.get('module', '?')}",
                last_error="",
            ).to_dict()
        )
    return entries


def tool_bridge_status(args: dict[str, Any]) -> dict[str, Any]:
    """⑪ 本地 sidecar 桥接状态（slm/guard/pc）；probe=true 时真实拉起验证工具数。"""
    probe = _as_bool(args.get("probe"), False)
    timeout = _as_float(args.get("timeout_s"), 60.0, minimum=5.0, maximum=300.0)
    engine = "dah.bridge"
    statuses: list[dict[str, Any]] = []
    if not probe:
        try:
            from .bridge import bridge_status as bridge_status_fn

            loaded = bridge_status_fn()
            statuses = [dict(item) for item in loaded] if isinstance(loaded, list) else []
            if not statuses:
                raise RuntimeError("bridge_status 返回空结果")
        except Exception as exc:  # noqa: BLE001 - 桥接层不可用时用文件级状态兜底
            engine = f"fallback（{type(exc).__name__}）"
            statuses = []
    if not statuses:
        statuses = _cheap_bridge_entries()
    if probe:
        engine = "probe"
        for entry in statuses:
            if not entry.get("available"):
                continue
            try:
                tools = list_sidecar_tools(str(entry.get("server")), timeout=timeout, force=True)
                entry.update(
                    running=True,
                    tools=len(tools),
                    detail=f"{entry.get('detail', '')}; tools={len(tools)}",
                    last_error="",
                )
            except Exception as exc:  # noqa: BLE001 - 探测失败只记录
                entry.update(running=False, tools=0, last_error=f"{type(exc).__name__}: {exc}")
    lines = ["本地 sidecar 状态:"]
    for item in statuses:
        state = "可用" if item.get("available") else "缺失"
        if item.get("running"):
            state += f"，{item.get('tools', 0)} 个工具"
        elif item.get("last_error"):
            state += f"，探测失败: {str(item['last_error'])[:120]}"
        lines.append(f"- {item.get('server')}: {state}")
    return {
        "summary": "\n".join(lines),
        "probe": probe,
        "engine": engine,
        "bridge": statuses,
    }


#: 优先走 dah.bridge.computer 的动作（带审计/安全门/focus 校验）；
#: 其它 pc 动作（如 scroll）走原始 sidecar 透传。
_BRIDGE_COMPUTER_ACTIONS = frozenset(
    (
        "pc_status",
        "screen_info",
        "window_list",
        "window_focus",
        "focus_state",
        "reset_focus",
        "screenshot",
        "keyboard_type",
        "keyboard_key",
        "mouse_click",
        "mouse_move",
        "vision_inspect",
    )
)


def _computer_via_bridge(action: str, params: dict[str, Any]) -> dict[str, Any]:
    """调用 dah.bridge.computer 里的具名动作（参数按函数签名校验）。"""
    from .bridge import computer as bridge_computer

    function = getattr(bridge_computer, action, None)
    if not callable(function):
        raise ValueError(f"dah.bridge.computer 没有动作 {action}")
    signature = inspect.signature(function)
    accepted = {
        name
        for name, parameter in signature.parameters.items()
        if parameter.kind
        in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
    }
    unknown = sorted(set(params) - accepted)
    if unknown:
        raise ValueError(
            f"computer[{action}] 不支持参数: {', '.join(unknown)}（可用: {', '.join(sorted(accepted))}）"
        )
    result = function(**params)
    if not isinstance(result, dict):
        raise RuntimeError(f"dah.bridge.computer.{action} 返回了非 dict 结果")
    ok = bool(result.get("ok")) and not result.get("unavailable")
    summary = f"pc[{action}] {'成功' if ok else '失败'}"
    if result.get("hint"):
        summary += f"（{result['hint']}）"
    payload: dict[str, Any] = {
        "action": action,
        "engine": "dah.bridge.computer",
        "result": result,
    }
    if not ok:
        payload["is_error"] = True
    return {"summary": summary, **payload}


def tool_computer(args: dict[str, Any]) -> dict[str, Any]:
    """⑫ 计算机能力（本机 pc sidecar）：优先走 dah.bridge.computer（审计+安全门）。

    action 取 pc 工具名；params 为对应参数对象。未封装的 pc 动作（如 scroll）走原始
    sidecar 透传。危险动作（危险组合键等）需要 params 里显式 allow_dangerous=true，
    并且建议先 window_focus 且带 expect_hwnd —— 是否执行由客户端/用户确认策略决定。
    """
    action = _require(args, "action")
    params = args.get("params")
    if params is None:
        params = {}
    if not isinstance(params, dict):
        raise ValueError("params 必须是对象")
    timeout = _as_float(args.get("timeout_s"), 120.0, minimum=5.0, maximum=300.0)

    if action in _BRIDGE_COMPUTER_ACTIONS:
        try:
            return _computer_via_bridge(action, params)
        except ImportError:
            pass  # 桥接层不可用 → 原始 sidecar 透传
    # 原始 sidecar 透传（也覆盖 bridge 未封装的 scroll 等动作）
    pc_tools = list_sidecar_tools("pc", timeout=min(timeout, 60.0))
    available = sorted(str(tool.get("name")) for tool in pc_tools if isinstance(tool, dict))
    if action not in available:
        return {
            "summary": f"未知 pc 动作: {action}；可用动作: {', '.join(available)}",
            "is_error": True,
            "available": available,
        }
    result = call_sidecar_tool("pc", action, params, timeout=timeout)
    summary = f"pc[{action}] {'成功' if result.get('ok') else '失败'}"
    if result.get("error"):
        summary += f"：{result['error']}"
    return {"summary": summary, "action": action, "engine": "sidecar", "result": result}


# ---------------------------------------------------------------------------
# bigproject 大项目工具（5 个，懒导入 dah.bigproject；错误→isError+hint）
# ---------------------------------------------------------------------------
def tool_bigproject_state(args: dict[str, Any]) -> dict[str, Any]:
    """大项目状态快照（只读；首次调用可能初始化空 .dah/state.json）。"""
    from .mcp.tools_bigproject import bigproject_state

    return bigproject_state(_require(args, "workspace"))


def tool_bigproject_resume(args: dict[str, Any]) -> dict[str, Any]:
    """大项目断点续跑计划（只读：resume_from / 已完成 / 失败 / 下一步）。"""
    from .mcp.tools_bigproject import bigproject_resume

    return bigproject_resume(_require(args, "workspace"))


def tool_bigproject_impact(args: dict[str, Any]) -> dict[str, Any]:
    """改动影响面（只读）：受影响文件/符号/测试 + 建议验证任务。"""
    from .mcp.tools_bigproject import bigproject_impact

    return bigproject_impact(_require(args, "workspace"), args.get("changed"))


def tool_bigproject_scale(args: dict[str, Any]) -> dict[str, Any]:
    """规模规划（只读，不落盘项目文件）：SPEC 或合成项目 → 任务/分层/里程碑/估算。"""
    from .mcp.tools_bigproject import bigproject_scale

    return bigproject_scale(
        spec_path=_as_text(args.get("spec_path")),
        modules=_as_int(args.get("modules"), 8, minimum=1, maximum=50),
        kind=_as_text(args.get("kind"), "crud-cli") or "crud-cli",
    )


def tool_bigproject_rename(args: dict[str, Any]) -> dict[str, Any]:
    """确定性符号重命名：默认 dry-run 只预览，apply=true 才真正改文件。"""
    from .mcp.tools_bigproject import bigproject_rename

    return bigproject_rename(
        _require(args, "workspace"),
        _require(args, "old"),
        _require(args, "new"),
        apply=_as_bool(args.get("apply"), False),
    )


# ---------------------------------------------------------------------------
# v0.3：思考过程 / 设计系统 / 视觉 QA / 反思经验（4 个）
# ---------------------------------------------------------------------------
def tool_think(args: dict[str, Any]) -> dict[str, Any]:
    """大声思考：把确定性推理/决策步骤逐条输出（非 LLM 生发）。"""
    from . import reason

    text = _as_text(args.get("text"))
    mode = _as_text(args.get("mode"), "auto") or "auto"
    workspace = _as_text(args.get("workspace"))
    payload: dict[str, Any] | None = None
    source = "text"
    if not text and workspace:
        base = Path(workspace) / ".dah"
        candidates = sorted(base.glob("reason_L*.json"), key=lambda item: item.stat().st_mtime, reverse=True)
        if candidates:
            payload = util.read_json(candidates[0], {}) or {}
            source = str(candidates[0])
    if payload is None:
        if not text:
            return {
                "summary": "think 需要 text，或 workspace（含 .dah/reason_L*.json）",
                "ok": False,
                "engine": "dah.reason",
                "thoughts": [],
                "hint": "先用 dah reason 或 dah run 产出推理结果，再对同一 workspace 调 think",
            }
        result = reason.analyze_text(text, mode=mode)
        payload = result if isinstance(result, dict) else result.to_dict()
    thoughts: list[dict[str, Any]] = []
    try:
        decision_modes = ("decision", "spec", "risk")
        fn = getattr(reason, "decision_thoughts" if mode in decision_modes else "reasoning_thoughts", None)
        if fn is not None:
            thoughts = [dict(item) for item in (fn(payload) or [])]
    except Exception:  # noqa: BLE001 - 转写失败不阻塞结论
        thoughts = []
    return {
        "summary": f"思考过程 {len(thoughts)} 步（确定性推理，非 LLM）",
        "ok": True,
        "engine": "dah.reason",
        "mode": mode,
        "source": source,
        "thoughts": thoughts,
        "reasoning": payload,
        "rendered": str(payload.get("text") or "")[:4000],
    }


def tool_design(args: dict[str, Any]) -> dict[str, Any]:
    """设计系统建议（复用 DSH ui-ux-pro-max 离线数据；缺失时内置回退）。"""
    from .bridge.design import css_vars, recommend

    query = _as_text(args.get("query"))
    system = recommend(query, platform=_as_text(args.get("platform"), "web") or "web")
    style = system.get("style") or {}
    return {
        "summary": f"设计系统: {style.get('name', '')}（source={system.get('source', '')}）",
        "ok": bool(system.get("ok", True)),
        "design": system,
        "css_vars": css_vars(system),
        "warning": system.get("warning", ""),
    }


def tool_visual(args: dict[str, Any]) -> dict[str, Any]:
    """视觉 QA：截图 / 本地多模态评审（pc sidecar；无 VLM 时显式失败）。"""
    from .bridge import visual

    action = _as_text(args.get("action"), "status") or "status"
    timeout_s = float(args.get("timeout_s") or 120)
    if action == "screenshot":
        result = visual.capture(path=_as_text(args.get("image")))
    elif action == "review":
        result = visual.ui_review(
            image_path=_as_text(args.get("image")),
            question=_as_text(args.get("question")),
            timeout_s=timeout_s,
        )
    elif action == "page":
        url = _as_text(args.get("url"))
        if not url:
            return {"summary": "visual(page) 需要 url", "ok": False, "hint": "先启动本地服务再传页面 URL"}
        opened = visual.open_url(url)
        if not opened.get("ok"):
            result = {"ok": False, **opened}
        else:
            result = visual.capture_and_review(
                question=_as_text(args.get("question")),
                timeout_s=int(timeout_s),
                path=_as_text(args.get("out")),
            )
            result["opened"] = opened
    else:  # status
        from .bridge import bridge_status

        pc = next((item for item in bridge_status() if item.get("server") == "pc"), {})
        result = {
            "ok": bool(pc.get("available")),
            "pc": pc,
            "hint": "视觉需要 pc sidecar + 本地多模态端点（默认 http://127.0.0.1:8082）",
        }
    ok = bool(result.get("ok", False))
    # 沉默替换是同族缺陷里最阴的一种：没给 image 时视觉模块会拿**当前屏幕**去评审，
    # 结果看起来就是"你那张图的评审"，其实完全不是。所以必须点明评审对象。
    substituted = ""
    if ok and action in ("review", "page") and not _as_text(args.get("image")) and not _as_text(args.get("url")):
        substituted = "（未给 image，评审的是当前屏幕）"
    summary = (
        "视觉检查成功" + substituted if ok
        else f"视觉检查失败: {result.get('error') or result.get('hint') or ''}"
    )
    return {"summary": summary, "action": action, "engine": "dah.bridge.visual", "result": result}


def tool_lesson(args: dict[str, Any]) -> dict[str, Any]:
    """反思经验库：失败→修复→经验→自动检查项（list/search/stats/govern/probe）。"""
    from .reflection import LessonStore, run_probes

    action = _as_text(args.get("action"), "list") or "list"
    store = LessonStore(_as_text(args.get("db")) or None)
    try:
        if action == "stats":
            return {"summary": "经验统计", "ok": True, "stats": store.stats()}
        if action == "govern":
            return {"summary": "经验治理完成", "ok": True, "govern": store.govern()}
        if action == "probe":
            workspace = _as_text(args.get("workspace"))
            if not workspace:
                return {"summary": "probe 需要 workspace", "ok": False, "hint": "传项目工作区路径"}
            lessons = store.recall(
                task_type=_as_text(args.get("task_type"), "build_project") or "build_project",
                limit=_as_int(args.get("limit"), 10, minimum=1, maximum=100),
            )
            report = run_probes(workspace, lessons=lessons)
            return {"summary": f"经验检查项 {report.get('checked', 0)} 项，命中 {report.get('hits', 0)}", "ok": True, **report}
        lessons = store.recall(
            task_type=_as_text(args.get("task_type")),
            limit=_as_int(args.get("limit"), 10, minimum=1, maximum=100),
        )
        query = _as_text(args.get("query")).lower()
        rows = []
        for lesson in lessons:
            payload = lesson.to_dict() if hasattr(lesson, "to_dict") else dict(lesson)
            haystack = " ".join(
                str(payload.get(key) or "") for key in ("signature", "root_cause", "fix", "error_class")
            ).lower()
            if query and query not in haystack:
                continue
            rows.append(payload)
        return {"summary": f"经验 {len(rows)} 条", "ok": True, "action": action, "lessons": rows}
    finally:
        try:
            store.close()
        except Exception:  # noqa: BLE001
            pass


# ---------------------------------------------------------------------------
# server 组装
# ---------------------------------------------------------------------------
def build_server(*, name: str = SERVER_NAME, version: str = SERVER_VERSION) -> MCPServer:
    """创建并注册全部工具的 MCPServer（确定性注册顺序）。"""
    server = MCPServer(name=name, version=version, instructions=INSTRUCTIONS)
    register = server.register_tool

    register(
        "intent",
        "① 意图门控：判断需求文本是否足够明确，返回 clear/置信度/缺失澄清维度/建议问题。",
        {
            "text": prop("string", "用户需求原文（中文优先）"),
            "context": prop("string", "可选上下文（之前的约束/背景）", default=""),
        },
        ["text"],
        tool_intent,
    )
    register(
        "clarify",
        "② 澄清问题（按 VoI 排序）+ 规格草稿：把模糊需求变成可执行规格的提问清单。",
        {
            "text": prop("string", "用户需求原文"),
            "limit": prop("integer", "最多返回几个问题（默认 5）", default=5),
            "answers": prop("array", "已回答项，格式 [\"key=value\", ...]", items={"type": "string"}),
        },
        ["text"],
        tool_clarify,
    )
    register(
        "spec",
        "② 生成规格确认书：返回 SPEC.md 文本 + 结构化 spec + 校验问题；可传 out 落盘。",
        {
            "text": prop("string", "需求原文（会尝试解析 blueprint）"),
            "answers": prop("array", "已回答项 [\"key=value\", ...]", items={"type": "string"}),
            "out": prop("string", "可选：SPEC.md 写入路径", default=""),
        },
        ["text"],
        tool_spec,
    )
    register(
        "plan",
        "③ 从 SPEC.md 生成任务 DAG（只规划不执行）：返回计划/分层/guard 任务/校验问题。",
        {
            "spec_path": prop("string", "SPEC.md 文件路径"),
            "workspace": prop("string", "可选项目工作区（写入 .dah/plan.json）", default=""),
        },
        ["spec_path"],
        tool_plan,
    )
    register(
        "run",
        "③④⑤⑥ 真实交付项目（长任务，由客户端 toolCallTimeoutMs 控制超时）：生成→里程碑门禁→归因修复→报告。",
        {
            "spec_path": prop("string", "SPEC.md 文件路径"),
            "workspace": prop("string", "项目工作区（默认 data/projects/<key>）", default=""),
            "cleanroom": prop("boolean", "是否最后跑一次性干净环境终验（慢）", default=False),
            "max_repairs": prop("integer", "最大修复次数（默认 2）", default=2),
        },
        ["spec_path"],
        tool_run,
    )
    register(
        "gate",
        "④ 对项目工作区跑确定性门禁（milestone 或 cleanroom），返回失败项与报告路径。",
        {
            "workspace": prop("string", "项目工作区路径"),
            "milestone": prop("integer", "里程碑序号（默认 1）", default=1),
            "cleanroom": prop("boolean", "是否跑 cleanroom 终验", default=False),
            "keep_env": prop("boolean", "cleanroom 时保留临时环境（调试用）", default=False),
        },
        ["workspace"],
        tool_gate,
    )
    register(
        "status",
        "⑤ 项目状态/下一步：读 .dah/status.json、state.json 与 guard 状态（找不到项目不算错误）。",
        {"workspace": prop("string", "项目工作区路径")},
        ["workspace"],
        tool_status,
    )
    register(
        "capability",
        "⑧ 能力边界目录：能交付/不能交付什么、生成模式目录（回答“你能做什么”）。",
        {},
        [],
        tool_capability,
    )
    register(
        "reason",
        "⑨ 确定性推理（真实引擎 dah.reason，非 LLM）：mode=failure/auto 失败归因（假设后验排序、"
        "最小诊断集、下一步探针）；spec 规格评审（findings/score）；risk 计划风险登记（RPN）；"
        "decision 多准则决策（加权和+Topsis+支配+敏感度）。引擎异常时 engine=\"fallback\" 显式降级。",
        {
            "text": prop("string", "待分析文本（报错/日志/方案/规格/计划 JSON）", default=""),
            "options": prop(
                "array",
                "决策候选：字符串，或 {\"name\": ..., \"scores\": {\"准则\": 数值}} 对象（数值越大越好）",
            ),
            "criteria": prop("array", "评价准则名称（decision 用）", items={"type": "string"}),
            "weights": prop("object", "准则权重 {准则: 数值}（decision 用）", default={}),
            "mode": prop("string", "auto | failure | decision | spec | risk | impact", default="auto"),
            "question": prop("string", "显式问题（默认取 text 前 120 字）", default=""),
            "spec": prop("string", "mode=spec 的规格文本（缺省回退 text）", default=""),
            "plan": prop("object", "mode=risk 的计划对象（缺省把 text 当 JSON 解析）"),
        },
        [],
        tool_reason,
    )
    register(
        "context",
        "⑦ 上下文事实账本：add 写入/抽取事实、search 中文子串检索、pack 预算内保真打包、stats 统计。"
        "传 workspace 时用隔离库（<workspace>/.dah/context.db）。",
        {
            "action": prop("string", "add | search | pack | stats"),
            "text": prop("string", "add 时的原文（自动抽取关键事实）", default=""),
            "facts": prop("array", "add 时直接给定事实对象数组（kind/key/value/text/turn/priority）"),
            "query": prop("string", "search 查询词 / pack 的单查询", default=""),
            "queries": prop("array", "pack 的多查询关键词", items={"type": "string"}),
            "budget_chars": prop("integer", "pack 预算字符数（默认 4000）", default=4000),
            "limit": prop("integer", "search 返回条数（默认 8）", default=8),
            "workspace": prop("string", "可选项目工作区（隔离上下文库）", default=""),
        },
        ["action"],
        tool_context,
    )
    register(
        "experience",
        "⑦ 经验库：list 最近轨迹 / search 检索经验 / stats 统计 / govern 治理。",
        {
            "action": prop("string", "list | search | stats | govern"),
            "query": prop("string", "search 查询词", default=""),
            "task_type": prop("string", "按任务类型过滤", default=""),
            "limit": prop("integer", "返回条数（默认 10）", default=10),
            "db": prop("string", "可选经验库路径（默认 data/experience.db）", default=""),
        },
        ["action"],
        tool_experience,
    )
    register(
        "research",
        "⑩ 确定性研究（dah.bridge.web）：多查询 → 去重 → 抓正文 → 跨源一致；"
        "use_rag=true 时叠加本地 RAG。返回来源分级、事实、证据缺口（引用时按缺口标注未验证）。",
        {
            "queries": prop("array", "1~4 组检索关键词", items={"type": "string"}),
            "query": prop("string", "单查询（queries 的简写）", default=""),
            "use_rag": prop("boolean", "true=叠加本地 RAG（默认），false=只走 Web", default=True),
            "limit": prop("integer", "来源条数上限（回退路径用，默认 8）", default=8),
            "fetch_top": prop("integer", "抓取正文的来源数（默认 2）", default=2),
            "budget_chars": prop("integer", "研究文本预算字符数（默认 4000）", default=4000),
            "timeout_s": prop("number", "回退路径 sidecar 超时秒数（默认 120）", default=120),
        },
        [],
        tool_research,
    )
    register(
        "bridge_status",
        "⑪ 本地 sidecar（slm/guard/pc）桥接状态（dah.bridge）；probe=true 时真实拉起做 "
        "initialize+tools/list 验证工具数。",
        {
            "probe": prop("boolean", "是否真实探测（默认 false，只查可用性）", default=False),
            "timeout_s": prop("number", "探测超时秒数（默认 60）", default=60),
        },
        [],
        tool_bridge_status,
    )
    register(
        "computer",
        "⑫ 计算机能力（本机 pc）：优先走 dah.bridge.computer（带审计/安全门），"
        "action 例如 screen_info/window_list/window_focus/screenshot/mouse_click/"
        "mouse_move/keyboard_type/keyboard_key/vision_inspect/pc_status；其它 pc 动作"
        "（如 scroll）走原始 sidecar。params 为对应参数对象；危险组合键需显式 allow_dangerous。",
        {
            "action": prop("string", "pc 工具名，例如 screen_info / window_list / screenshot"),
            "params": prop("object", "pc 工具参数对象", default={}),
            "timeout_s": prop("number", "超时秒数（默认 120）", default=120),
        },
        ["action"],
        tool_computer,
    )
    register(
        "bigproject_state",
        "大项目状态快照（只读）：阶段/状态/里程碑统计/漂移与下一步。返回 {state:{project_key,phase,status,"
        "milestones{total,passed,failed,pending},resume,next_action,summary},state_existed}。"
        "首次对空项目调用会初始化 .dah/state.json（只写入空状态，不生成项目文件）。",
        {"workspace": prop("string", "项目工作区路径（含 .dah/）")},
        ["workspace"],
        tool_bigproject_state,
    )
    register(
        "bigproject_resume",
        "大项目断点续跑计划（只读）：返回 {resume:{resume_from,completed_milestones,failed_milestones,"
        "pending_milestones,next_action}}。用于中断/失败后决定从哪一层继续。",
        {"workspace": prop("string", "项目工作区路径（含 .dah/）")},
        ["workspace"],
        tool_bigproject_resume,
    )
    register(
        "bigproject_impact",
        "改动影响面（只读）：AST 级分析 changed 文件波及哪些文件/符号/测试/入口，"
        "返回 {changed, impact:{affected_files,affected_symbols,affected_tests,entry_reachable,cycles,"
        "suggested_tasks}}。changed 支持字符串（逗号分隔）或数组，路径相对 workspace。",
        {
            "workspace": prop("string", "项目工作区路径"),
            "changed": prop("array", "改动文件列表（相对 workspace），如 [\"src/store.py\"]"),
        },
        ["workspace", "changed"],
        tool_bigproject_impact,
    )
    register(
        "bigproject_scale",
        "大项目规模规划（只读，不落盘项目文件）：给 spec_path 则解析 SPEC.md 规划；否则用 "
        "synthetic_spec(modules, kind) 合成 crud-cli/data-report 项目走同一链路。"
        "返回 {tasks,layers,layer_sizes,milestones,estimate{loc,minutes},problems,module_graph}。",
        {
            "spec_path": prop("string", "可选 SPEC.md 路径（给了就按 SPEC 规划）", default=""),
            "modules": prop("integer", "合成项目模块数（默认 8，1~50）", default=8),
            "kind": prop("string", "合成项目类型 crud-cli | data-report（默认 crud-cli）", default="crud-cli"),
        },
        [],
        tool_bigproject_scale,
    )
    register(
        "bigproject_rename",
        "确定性符号重命名（会改文件！默认 dry-run 只预览）：AST 级改名并同步调用点，"
        "返回 {changed_files,total_edits,ok,compile_ok,journal}。apply=false（默认）不改文件；"
        "apply=true 才落盘（写 .dah/refactor journal 可追溯）。",
        {
            "workspace": prop("string", "项目工作区路径"),
            "old": prop("string", "旧符号名（函数/类/变量）"),
            "new": prop("string", "新符号名"),
            "apply": prop("boolean", "true 才真正改文件（默认 false=仅预览）", default=False),
        },
        ["workspace", "old", "new"],
        tool_bigproject_rename,
    )
    register(
        "think",
        "大声思考：把确定性推理/决策步骤逐条输出（非 LLM 生发）。text 为空且给 workspace 时，"
        "读取该项目 .dah/reason_L*.json 的最新归因并展开思考步骤。返回 thoughts[{kind,title,detail,"
        "evidence,decision,confidence}] + reasoning 结构化结果。",
        {
            "text": prop("string", "待分析文本（报错/日志/方案/规格），可为空", default=""),
            "mode": prop("string", "auto | failure | decision | spec | risk", default="auto"),
            "workspace": prop("string", "可选：项目工作区（text 为空时读最新 reason_L*.json）", default=""),
        },
        [],
        tool_think,
    )
    register(
        "design",
        "设计系统建议（复用 DSH ui-ux-pro-max 离线数据，纯本地、无 LLM）：query 如「SaaS 数据看板 深色」，"
        "返回 style/palette{background,surface,text,muted,primary,accent,border,on_primary,on_accent}/"
        "fonts/layout/ux_rules + css_vars。数据缺失时内置回退（source=builtin，warning 说明）。",
        {
            "query": prop("string", "产品类型/行业/气质，如 \"SaaS 数据看板 深色\""),
            "platform": prop("string", "目标平台（默认 web）", default="web"),
        },
        ["query"],
        tool_design,
    )
    register(
        "visual",
        "视觉 QA（本机 pc sidecar + 本地多模态）：status=检查可用性；screenshot=截屏；review=对截图做"
        "视觉评审（contrast/layout/color/hierarchy 等问题）；page=打开本地 URL 并截图评审。"
        "无 VLM 时 ok=false + hint，绝不伪造。",
        {
            "action": prop("string", "status | screenshot | review | page"),
            "image": prop("string", "截图路径（review 时缺省取最新截图）", default=""),
            "url": prop("string", "page 用：本地页面 URL", default=""),
            "question": prop("string", "自定义视觉问题", default=""),
            "out": prop("string", "截图保存路径", default=""),
            "timeout_s": prop("number", "超时秒数（默认 120）", default=120),
        },
        ["action"],
        tool_visual,
    )
    register(
        "lesson",
        "反思经验库（失败→修复→经验→自动检查项）：list/search/stats/govern/probe。"
        "probe 需要 workspace，会用历史经验生成确定性 pattern 检查并返回命中。",
        {
            "action": prop("string", "list | search | stats | govern | probe"),
            "query": prop("string", "search 过滤词", default=""),
            "task_type": prop("string", "任务类型（默认 build_project）", default=""),
            "workspace": prop("string", "probe 用：项目工作区", default=""),
            "limit": prop("integer", "返回条数（默认 10）", default=10),
            "db": prop("string", "可选经验库路径（默认 data/lessons.db）", default=""),
        },
        ["action"],
        tool_lesson,
    )
    return server


def _ensure_utf8_stdio() -> None:
    """把文本 stdout/stderr 切到 UTF-8（Windows 默认 cp936 会把中文日志写乱）。

    stdout 的协议帧走 `sys.stdout.buffer`（本来就是 UTF-8 字节），不受影响；
    这里只影响 text 模式（--list-tools 输出 / stderr 日志）。失败时静默跳过。
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
        except (AttributeError, ValueError, OSError):
            continue


def main(argv: list[str] | None = None) -> int:
    """入口：默认启动 stdio MCP server；--list-tools/--version 为诊断模式（不服务）。"""
    _ensure_utf8_stdio()
    parser = argparse.ArgumentParser(
        prog="python -m dah.mcp_server",
        description="DAH MCP server（stdio）：把 DAH 的确定性能力暴露给 DSH",
    )
    parser.add_argument("--list-tools", action="store_true", help="打印工具清单 JSON 后退出（诊断用）")
    parser.add_argument("--version", action="store_true", help="打印版本后退出")
    args = parser.parse_args(argv)
    if args.version:
        print(f"{SERVER_NAME} {SERVER_VERSION}")
        return 0
    server = build_server()
    if args.list_tools:
        print(json.dumps(server.tool_specs(), ensure_ascii=False, indent=2))
        return 0
    try:
        return server.run()
    except KeyboardInterrupt:  # pragma: no cover - 交互中断
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
