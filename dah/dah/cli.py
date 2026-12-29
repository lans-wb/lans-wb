"""DAH 命令行入口。

OWNED BY Lead。命令（全部本地、无 LLM、无外部 API）：

    dah intent "需求文本"                 # ① 意图门控（是否够明确 + 缺什么）
    dah clarify --text "需求"             # ② 澄清问题（含 VoI 排序）
    dah spec --text "需求" --out SPEC.md  # ② 生成规格确认书
    dah plan --workspace W --spec SPEC.md # ③ 契约→任务 DAG（不执行）
    dah run --workspace W --spec SPEC.md  # ③④⑤⑥ 交付项目（execute+gate+repair+report）
    dah status --workspace W              # 项目状态 / 下一步
    dah context add|search|pack|stats     # ⑦ 上下文账本（跨会话不丢细节）
    dah exp list|search|stats|govern      # ⑦ 经验复用与治理
    dah bench [--suite perf|context|intent|all]
    dah demo [--cleanroom]                # 用内置 SPEC 真实交付两个项目
    dah capability                        # 能力边界（能/不能交付什么）
    dah think "问题/报错"                  # 大声思考：确定性推理/决策步骤逐条输出
    dah trace --workspace W               # 回放项目已记录的思考流（.dah/thoughts.jsonl）
    dah design "SaaS 数据看板 深色"        # 设计系统（复用 DSH ui-ux-pro-max 离线数据）
    dah visual review --image shot.png    # 视觉 QA（本机 pc + 本地多模态）
    dah lesson list|search|stats|probe    # 反思经验库（失败→修复→检查项）
    dah gateway --port 8092 [--probe]     # OpenAI 兼容本地服务（DSH 可把 DAH 当模型选中）
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any

from . import paths, util


def _print_json(payload: Any) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))


def _cmd_intent(args) -> int:
    from .intent import detect, explain

    started = time.perf_counter()
    result = detect(args.text, context=args.context or "")
    result.elapsed_ms = int((time.perf_counter() - started) * 1000)
    if args.json:
        _print_json(result.to_dict())
    else:
        print(explain(result))
    return 0 if result.clear else 3


def _cmd_clarify(args) -> int:
    from .clarify import build_spec, questions_for, render_questions
    from .intent import detect
    from .spec import to_markdown

    intent = detect(args.text)
    questions = questions_for(intent, limit=args.limit)
    answers = {}
    for item in args.answer or []:
        if "=" in item:
            key, value = item.split("=", 1)
            answers[key.strip()] = value.strip()
    spec = build_spec(args.text, answers, intent=intent)
    if args.markdown:
        print(to_markdown(spec))
        return 0
    print(render_questions(questions))
    _print_json({"intent": intent.to_dict(), "spec": spec.to_dict()})
    return 0


def _cmd_spec(args) -> int:
    from .clarify import build_spec
    from .intent import detect
    from .spec import freeze, to_markdown, validate

    text = args.text
    if args.from_file:
        text = util.read_text(args.from_file)
    intent = detect(text)
    blueprint = None
    if args.blueprint:
        from .patterns import parse_blueprint

        blueprint = parse_blueprint(util.read_text(args.blueprint)).to_dict()
    else:
        try:
            from .patterns import parse_blueprint

            parsed = parse_blueprint(text)
            if parsed.modules:
                blueprint = parsed.to_dict()
        except Exception:  # noqa: BLE001
            blueprint = None
    spec = build_spec(text, {}, intent=intent, blueprint=blueprint)
    problems = validate(spec)
    if problems:
        spec.status = "draft"
        print("规格校验问题：", file=sys.stderr)
        for item in problems:
            print(f"- {item}", file=sys.stderr)
    else:
        spec = freeze(spec)
    markdown = to_markdown(spec)
    if args.out:
        util.write_text(args.out, markdown)
        print(f"SPEC 已写入 {args.out}（status={spec.status}）")
    else:
        print(markdown)
    return 0 if not problems else 2


def _load_spec(path: str | Path):
    from .spec import from_markdown

    return from_markdown(util.read_text(path))


def _cmd_plan(args) -> int:
    from .planner import plan_project, plan_to_guard_tasks, validate_plan
    from .patterns import parse_blueprint

    spec = _load_spec(args.spec)
    spec_text = util.read_text(args.spec)
    blueprint = None
    try:
        parsed = parse_blueprint(spec_text)
        if parsed.modules:
            blueprint = parsed
    except Exception:  # noqa: BLE001
        blueprint = None
    plan = plan_project(spec, blueprint=blueprint)
    problems = validate_plan(plan)
    if args.json:
        _print_json({"plan": plan.to_dict(), "guard_tasks": plan_to_guard_tasks(plan), "problems": problems})
    else:
        print(f"计划 {plan.plan_id}：{len(plan.tasks)} 任务 / {len(plan.layers)} 层（mode={plan.mode}）")
        for index, layer in enumerate(plan.layers, start=1):
            print(f"  L{index}: {', '.join(layer)}")
        if problems:
            print("问题：")
            for item in problems:
                print(f"  - {item}")
    return 0 if not problems else 2


def _cmd_run(args) -> int:
    from .patterns import parse_blueprint
    from .project import ProjectDriver

    spec = _load_spec(args.spec)
    spec_text = util.read_text(args.spec)
    blueprint = None
    if args.blueprint:
        blueprint = parse_blueprint(util.read_text(args.blueprint))
    else:
        try:
            parsed = parse_blueprint(spec_text)
            if parsed.modules:
                blueprint = parsed
        except Exception:  # noqa: BLE001
            blueprint = None
    workspace = args.workspace or str(paths.workspace_for(spec.project_key or Path(args.spec).stem))
    reporter = (lambda message: print(message, file=sys.stderr)) if args.verbose else None
    driver = ProjectDriver(
        workspace,
        spec,
        blueprint=blueprint,
        cleanroom=args.cleanroom,
        max_repairs=args.max_repairs,
        spec_text=spec_text,
        reporter=reporter,
        resume=getattr(args, "resume", False),
    )
    result = driver.run()
    payload = result.to_dict()
    if args.json:
        _print_json(payload)
    else:
        print(f"状态: {result.status}  阶段: {result.phase}  用时: {result.duration_ms}ms")
        print(f"工作区: {result.workspace}")
        print(f"门禁: {[(gate.kind, gate.status) for gate in result.gates]}")
        if driver.resume_info:
            print(f"续传: 从 L{driver.resume_info.get('resume_from')} 继续（已完成 {driver.resume_info.get('completed_milestones')}）")
        if driver.critique and driver.critique.get("findings"):
            print(f"规格评审: {len(driver.critique['findings'])} 条发现（.dah/spec_critique.json）")
        if result.phase != "done" and (workspace and Path(workspace).is_dir()):
            report = Path(result.workspace) / ".dah" / "REPORT.md"
            if report.is_file():
                print(f"报告: {report}")
        for action in result.next_actions[:3]:
            print(f"下一步: {action}")
    return 0 if result.status == "success" else 1


def _cmd_gate(args) -> int:
    from .guard_bridge import GuardBridge, summarize_gate

    workspace = Path(args.workspace).resolve()
    bridge = GuardBridge(workspace)
    if args.cleanroom:
        raw = bridge.gate("cleanroom", keep_env=args.keep_env)
        gate = summarize_gate(raw, kind="cleanroom")
    else:
        raw = bridge.gate("milestone", args.milestone)
        gate = summarize_gate(raw, kind="milestone")
    util.write_json(workspace / ".dah" / f"gate_manual_{'cleanroom' if args.cleanroom else args.milestone}.json", raw)
    if args.json:
        _print_json({"gate": gate.to_dict(), "raw": raw})
    else:
        print(f"门禁({gate.kind}{'' if args.cleanroom else ' L' + str(args.milestone)})：{gate.status}")
        for name in gate.failed_checks:
            print(f"  失败项: {name}")
        if gate.detail:
            print(f"  详情: {gate.detail}")
        print(f"  报告: {gate.report_path or '(见 .dah/)'}")
    return 0 if gate.status == "passed" else 1


def _cmd_status(args) -> int:
    workspace = Path(args.workspace)
    status = util.read_json(workspace / ".dah" / "status.json", {})
    if not status:
        print(f"没有找到项目状态：{workspace / '.dah' / 'status.json'}")
        return 2
    _print_json(status)
    return 0


def _cmd_context(args) -> int:
    from .context import ContextStore, Ledger, extract_facts, pack

    db = args.db or str(paths.CTX_DB)
    store = ContextStore(db)
    try:
        if args.action == "add":
            text = args.text or util.read_text(args.file)
            facts = extract_facts(text, turn=args.turn, source=args.source)
            count = store.add_facts(facts)
            _print_json({"added": count, "facts": [item.to_dict() for item in facts]})
        elif args.action == "search":
            hits = store.search(args.query, limit=args.limit)
            _print_json({"query": args.query, "hits": [item.to_dict() for item in hits]})
        elif args.action == "pack":
            query_list = args.query or []
            result = pack(store, query_list, budget_chars=args.budget)
            if args.out:
                util.write_text(args.out, result.text)
                print(f"打包结果已写入 {args.out}（{result.chars} chars / 丢弃 {len(result.facts_dropped)} 条）")
            else:
                print(result.text)
        elif args.action == "stats":
            _print_json(store.stats())
        else:
            print("用法: dah context add|search|pack|stats", file=sys.stderr)
            return 2
    finally:
        store.close()
    return 0


def _cmd_exp(args) -> int:
    from .experience import ExperienceStore

    store = ExperienceStore(args.db or paths.EXP_DB)
    try:
        if args.action == "list":
            _print_json({"trajectories": store.trajectories(limit=args.limit)})
        elif args.action == "search":
            entries = store.search(args.query or "", task_type=args.task_type or "", limit=args.limit)
            _print_json({"query": args.query, "entries": [item.to_dict() for item in entries]})
        elif args.action == "govern":
            _print_json(store.governance())
        else:
            _print_json(store.stats())
    finally:
        store.close()
    return 0


def _cmd_bench(args) -> int:
    from .evaluate import run_bench

    report = run_bench(suite=args.suite)
    if args.json:
        util.write_json(args.json, report)
    print(json.dumps(report, ensure_ascii=False, indent=2, default=str))
    return 0 if report.get("ok", True) else 1


def _cmd_capability(args) -> int:
    from .project import capability_catalog

    _print_json(capability_catalog())
    return 0


def _cmd_demo(args) -> int:
    from .demo import run_demo

    return run_demo(cleanroom=args.cleanroom, keep=args.keep)


# ---------------------------------------------------------------------------
# v0.2：推理 / 大项目 / 桥接 / MCP server
# ---------------------------------------------------------------------------
def _cmd_reason(args) -> int:
    from . import reason

    if args.gate_json:
        payload = util.read_json(args.gate_json, {}) or {}
        result = reason.analyze_gate(payload)
    elif args.spec:
        result = reason.critique_spec(util.read_text(args.spec))
    elif args.plan:
        payload = util.read_json(args.plan, {}) or {}
        result = reason.risk_register(payload.get("plan", payload))
    else:
        text = args.text or (util.read_text(args.file) if args.file else "")
        if not text:
            print("用法: dah reason \"<失败文本>\" | --file F | --gate-json F | --spec SPEC.md | --plan PLAN.json", file=sys.stderr)
            return 2
        try:
            result = reason.analyze_text(text, mode=args.mode)
        except TypeError:  # 兼容 kind= 关键字
            result = reason.analyze_text(text, kind=args.mode)
    payload = result if isinstance(result, dict) else result.to_dict()
    if args.json:
        _print_json(payload)
    else:
        text = str(payload.get("text", ""))
        print(text if text else json.dumps(payload, ensure_ascii=False, indent=2, default=str))
    return 0


def _cmd_big(args) -> int:
    from . import bigproject

    payload: Any
    if args.action == "plan":
        from .patterns import parse_blueprint
        from .planner import plan_project
        from .bigproject.scale import estimate_project, module_graph, plan_milestones, validate_scale
        from .spec import from_markdown

        markdown = util.read_text(args.spec)
        spec = from_markdown(markdown)
        blueprint = parse_blueprint(markdown)
        plan = plan_project(spec, blueprint=blueprint)
        payload = {
            "module_graph": module_graph(blueprint),
            "milestones": plan_milestones(plan),
            "estimate": estimate_project(plan),
            "problems": validate_scale(plan),
            "tasks": len(plan.tasks),
            "layers": len(plan.layers),
        }
    elif args.action == "stress":
        from .bigproject.stress import stress_plan

        payload = stress_plan(args.modules, kind=args.kind)
    elif args.action == "impact":
        from .bigproject.impact import impact

        changed = [item.strip() for item in (args.changed or "").split(",") if item.strip()]
        payload = impact(args.workspace, changed)
    elif args.action == "state":
        from .bigproject.state import ProjectStateStore

        payload = ProjectStateStore(args.workspace).describe()
    elif args.action == "rename":
        from .bigproject.refactor import rename_symbol

        if not (args.old and args.new and args.workspace):
            print("用法: dah big rename --workspace W --old OLD --new NEW [--apply]", file=sys.stderr)
            return 2
        payload = rename_symbol(args.workspace, args.old, args.new, dry_run=not args.apply)
    else:  # pragma: no cover - argparse 已限制
        print(f"未知 big action: {args.action}", file=sys.stderr)
        return 2
    payload = payload if isinstance(payload, dict) else getattr(payload, "to_dict", lambda: payload)()
    if args.json:
        _print_json(payload)
    else:
        print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))
    return 0


def _cmd_research(args) -> int:
    from .bridge.web import research

    queries = args.query if isinstance(args.query, list) else [args.query]
    result = research(queries, use_rag=args.rag, fetch_top=args.fetch_top, budget_chars=args.budget)
    payload = result if isinstance(result, dict) else result.to_dict()
    if args.json:
        _print_json(payload)
    else:
        text = str(payload.get("text", "")).strip()
        if text:
            print(text)
        else:
            print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))
    return 0 if payload.get("ok", True) else 1


def _cmd_bridge(args) -> int:
    from .bridge import bridge_status, bridge_summary, close_all
    from .bridge.client import get_pool, mcp_call

    if args.action == "status":
        payload = {"servers": bridge_status(), "summary": bridge_summary()}
    elif args.action == "tools":
        client = get_pool().client(args.server)
        if client is None:
            print(f"server 不可用: {args.server}", file=sys.stderr)
            return 2
        payload = {"server": args.server, "tools": client.list_tools()}
    elif args.action == "call":
        if not args.tool:
            print("用法: dah bridge call --tool NAME [--server slm] [--args JSON]", file=sys.stderr)
            return 2
        arguments = json.loads(args.args or "{}")
        payload = {"server": args.server, "tool": args.tool, "result": mcp_call(args.server, args.tool, **arguments)}
    elif args.action == "close":
        close_all()
        payload = {"closed": True}
    else:  # pragma: no cover
        return 2
    _print_json(payload)
    return 0


# ---------------------------------------------------------------------------
# v0.3：思考过程 / 设计系统 / 视觉 QA / 反思经验
# ---------------------------------------------------------------------------
def _as_payload(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if hasattr(value, "to_dict"):
        return dict(value.to_dict())
    return {"result": value}


def _reason_payload_from_args(args) -> dict[str, Any]:
    from . import reason

    if getattr(args, "gate_json", ""):
        return _as_payload(reason.analyze_gate(util.read_json(args.gate_json, {}) or {}))
    if getattr(args, "spec", ""):
        return _as_payload(reason.critique_spec(util.read_text(args.spec)))
    if getattr(args, "plan", ""):
        payload = util.read_json(args.plan, {}) or {}
        return _as_payload(reason.risk_register(payload.get("plan", payload)))
    text = getattr(args, "text", "") or (util.read_text(args.file) if getattr(args, "file", "") else "")
    if not text:
        return {}
    try:
        return _as_payload(reason.analyze_text(text, mode=getattr(args, "mode", "auto")))
    except TypeError:  # 兼容旧 kind= 关键字
        return _as_payload(reason.analyze_text(text, kind=getattr(args, "mode", "auto")))


def _thoughts_from_payload(payload: dict[str, Any], mode: str = "") -> list[dict[str, Any]]:
    try:
        from . import reason

        decision_modes = ("decision", "spec", "risk")
        chosen_mode = str(payload.get("mode") or mode or "auto")
        if chosen_mode in decision_modes or "criteria" in payload or "scores" in payload:
            fn = getattr(reason, "decision_thoughts", None)
        else:
            fn = getattr(reason, "reasoning_thoughts", None)
        if fn is None:
            return []
        return [dict(item) for item in (fn(payload) or [])]
    except Exception:  # noqa: BLE001 - 思考转写不可用不阻塞结论
        return []


def _cmd_think(args) -> int:
    payload = _reason_payload_from_args(args)
    if not payload:
        print(
            "用法: dah think \"<问题/报错>\" | --file F | --gate-json F | --spec SPEC.md | --plan PLAN.json",
            file=sys.stderr,
        )
        return 2
    thoughts = _thoughts_from_payload(payload, args.mode)
    if args.json:
        out = dict(payload)
        out["thoughts"] = thoughts
        _print_json(out)
        return 0
    print("=== 思考过程（确定性步骤，来自真实计算，不是 LLM 生发）===")
    for index, thought in enumerate(thoughts, 1):
        title = str(thought.get("title") or thought.get("kind") or "")
        detail = str(thought.get("detail") or "").strip()
        decision = str(thought.get("decision") or "").strip()
        evidence = thought.get("evidence") or []
        print(f"[{index:02d}] {title}")
        if detail:
            print(f"     细节: {util.clip(detail, 500)}")
        if evidence:
            print(f"     依据: {', '.join(str(item) for item in evidence)[:400]}")
        if decision:
            print(f"     结论: {util.clip(decision, 300)}")
    if not thoughts:
        print("（本模式没有可展开的步骤；直接输出结论）")
    print()
    print("=== 推理结论 ===")
    print(str(payload.get("text") or json.dumps(payload, ensure_ascii=False, indent=2, default=str)))
    return 0


def _cmd_trace(args) -> int:
    path = Path(args.workspace) / ".dah" / "thoughts.jsonl"
    if not path.exists():
        print(f"没有思考流记录: {path}（项目 run 时会自动写入）", file=sys.stderr)
        return 2
    thoughts: list[dict[str, Any]] = []
    try:
        from .think import ThoughtTrace

        thoughts = ThoughtTrace.from_file(path).to_list()
    except Exception:  # noqa: BLE001 - 退回原始 JSONL 解析
        for line in util.read_text(path).splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                item = json.loads(line)
            except ValueError:
                continue
            if isinstance(item, dict):
                thoughts.append(item)
    if args.limit > 0:
        thoughts = thoughts[: args.limit]
    if args.json:
        _print_json({"workspace": args.workspace, "count": len(thoughts), "thoughts": thoughts})
        return 0
    for item in thoughts:
        seq = item.get("seq", len(thoughts))
        print(f"[{int(seq):02d}] {item.get('title', '')}")
        detail = str(item.get("detail") or "").strip()
        if detail:
            print(f"     细节: {util.clip(detail, 600)}")
        if args.verbose:
            if item.get("evidence"):
                print(f"     依据: {item.get('evidence')}")
            if item.get("decision"):
                print(f"     结论: {item.get('decision')}")
            if item.get("data"):
                print(f"     数据: {util.clip(json.dumps(item.get('data'), ensure_ascii=False, default=str), 600)}")
    return 0


def _cmd_design(args) -> int:
    from .bridge.design import css_vars, recommend

    system = recommend(args.query, platform=args.platform)
    if args.css:
        print(css_vars(system))
        return 0
    if args.json:
        _print_json(system)
        return 0
    palette = system.get("palette") or {}
    fonts = system.get("fonts") or {}
    style = system.get("style") or {}
    layout = system.get("layout") or {}
    print(f"设计系统: {style.get('name', '')}  (source={system.get('source', 'unknown')})")
    print(f"  关键词: {style.get('keywords', '')}")
    print("  调色板: " + ", ".join(f"{key}={value}" for key, value in palette.items()))
    print(f"  字体: 标题 {fonts.get('heading', '')} / 正文 {fonts.get('body', '')}")
    print(f"  版式: {layout.get('landing_pattern', '')}（{layout.get('section_order', '')}）")
    for rule in system.get("ux_rules") or []:
        print(f"  UX: [{rule.get('severity', '')}] {rule.get('issue', '')} -> {rule.get('do', '')}")
    if system.get("warning"):
        print(f"  注意: {system['warning']}")
    return 0


def _cmd_visual(args) -> int:
    from .bridge import visual

    if args.action == "status":
        from .bridge import bridge_status

        statuses = {item.get("server"): item for item in bridge_status()}
        payload = {
            "pc": statuses.get("pc", {}),
            "screenshot_dir": str(getattr(visual, "screenshot_dir", lambda: "")() or ""),
            "hint": "本机视觉需要 pc sidecar + 本地多模态端点（默认 http://127.0.0.1:8082）；不可用时如实报错。",
        }
        _print_json(payload) if args.json else print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))
        return 0
    if args.action == "screenshot":
        payload = visual.capture(path=args.out or "")
        return _visual_output(payload, args.json)
    if args.action == "review":
        payload = visual.ui_review(image_path=args.image, question=args.question, timeout_s=args.timeout)
        return _visual_output(payload, args.json)
    if args.action == "page":
        if not args.url:
            print("用法: dah visual page --url http://127.0.0.1:8000/ [--question ...]", file=sys.stderr)
            return 2
        opened = visual.open_url(args.url)
        if not opened.get("ok"):
            return _visual_output(opened, args.json)
        payload = visual.capture_and_review(
            question=args.question or "", timeout_s=int(args.timeout), path=args.out or ""
        )
        payload["opened"] = opened
        return _visual_output(payload, args.json)
    return 2


def _visual_output(payload: dict[str, Any], as_json: bool) -> int:
    payload = payload if isinstance(payload, dict) else {"result": payload}
    if as_json:
        _print_json(payload)
    else:
        answer = str(payload.get("answer") or payload.get("text") or "").strip()
        if answer:
            print(answer)
        if payload.get("findings"):
            print("\n发现:")
            for item in payload.get("findings") or []:
                print(f"- {item}")
        if payload.get("path"):
            print(f"\n截图: {payload['path']}")
        if payload.get("ok") is False:
            print(f"失败: {payload.get('error') or payload.get('hint') or '未知错误'}", file=sys.stderr)
    return 0 if payload.get("ok", True) else 1


def _cmd_lesson(args) -> int:
    from .reflection import LessonStore, probes_from_lessons, run_probes

    store = LessonStore(args.db or None)
    try:
        if args.action == "stats":
            payload = store.stats()
        elif args.action == "govern":
            payload = store.govern()
        elif args.action == "probe":
            if not args.workspace:
                print("用法: dah lesson probe --workspace W", file=sys.stderr)
                return 2
            lessons = store.recall(task_type=args.task_type or "build_project", limit=max(1, args.limit))
            payload = run_probes(args.workspace, lessons=lessons)
            payload["lessons_considered"] = [str(getattr(item, "lesson_id", "")) for item in lessons]
        elif args.action == "search":
            rows = store.recall(task_type=args.task_type, limit=max(1, args.limit))
            query = (args.query or "").strip().lower()
            payload = {
                "query": args.query,
                "lessons": [
                    item.to_dict() if hasattr(item, "to_dict") else dict(item)
                    for item in rows
                    if query
                    in " ".join(
                        [
                            str(getattr(item, "signature", "")),
                            str(getattr(item, "root_cause", "")),
                            str(getattr(item, "fix", "")),
                        ]
                    ).lower()
                ],
            }
        else:  # list
            rows = store.recall(task_type=args.task_type, limit=max(1, args.limit))
            payload = {"lessons": [item.to_dict() if hasattr(item, "to_dict") else dict(item) for item in rows]}
    finally:
        try:
            store.close()
        except Exception:  # noqa: BLE001
            pass
    if args.json:
        _print_json(payload)
        return 0
    if args.action == "stats":
        print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))
        return 0
    if args.action == "probe":
        print(f"检查项: {payload.get('checked', 0)}  命中: {payload.get('hits', 0)}")
        for finding in payload.get("findings") or []:
            print(f"- {finding.get('file')}:{finding.get('line')} {finding.get('message')}")
        if not payload.get("findings"):
            print("没有命中历史经验里的风险模式（预防有效）")
        return 0
    lessons = payload.get("lessons") or []
    if not lessons:
        print("暂无经验（项目门禁失败→修复成功会自动沉淀）")
        return 0
    for item in lessons:
        print(f"[{str(item.get('id') or '')[:12]}] {item.get('error_class') or ''} :: {item.get('signature') or ''}")
        print(f"     根因: {util.clip(str(item.get('root_cause') or ''), 300)}")
        print(f"     修复: {util.clip(str(item.get('fix') or ''), 300)}")
        print(f"     命中次数: {item.get('hits', 0)}   Applicability: {item.get('applicability')}")
    return 0


def _cmd_serve(args) -> int:
    """以 MCP stdio server 身份运行（由 DSH / MCP 客户端拉起）。"""
    import sys as _sys

    from .mcp_server import build_server

    server = build_server()
    server.run(_sys.stdin.buffer, _sys.stdout.buffer)
    return 0


def _cmd_gateway(args) -> int:
    """OpenAI 兼容本地服务：让 DSH 把 DAH 当模型选中（SSE 流式思考+答案）。"""
    if args.probe:
        from .gateway.__main__ import run_probe

        report = run_probe()
        if getattr(args, "json", False):
            _print_json(report)
        else:
            print(json.dumps(report, ensure_ascii=False, indent=2, default=str))
        return 0 if report.get("ok") else 1
    from .gateway import GatewayConfig, serve

    serve(
        GatewayConfig(
            host=args.host,
            port=args.port,
            log_path=args.log,
            enable_log=not args.no_log,
            knowledge_web=not getattr(args, "no_web", False),
        )
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="dah", description="DAH：非 LLM 确定性 Agent 内核（大项目交付 + 上下文保真）")
    sub = parser.add_subparsers(dest="command", required=True)

    intent = sub.add_parser("intent", help="意图门控：判断需求是否明确")
    intent.add_argument("text")
    intent.add_argument("--context", default="")
    intent.add_argument("--json", action="store_true")
    intent.set_defaults(func=_cmd_intent)

    clarify = sub.add_parser("clarify", help="澄清问题 + 规格确认书草稿")
    clarify.add_argument("--text", required=True)
    clarify.add_argument("--answer", action="append", default=[], help="key=value，可多次")
    clarify.add_argument("--limit", type=int, default=5)
    clarify.add_argument("--markdown", action="store_true")
    clarify.set_defaults(func=_cmd_clarify)

    spec = sub.add_parser("spec", help="生成规格确认书 SPEC.md")
    spec.add_argument("--text", default="")
    spec.add_argument("--from-file", default="")
    spec.add_argument("--blueprint", default="")
    spec.add_argument("--out", default="")
    spec.set_defaults(func=_cmd_spec)

    plan = sub.add_parser("plan", help="契约→任务 DAG（只规划不执行）")
    plan.add_argument("--spec", required=True)
    plan.add_argument("--json", action="store_true")
    plan.set_defaults(func=_cmd_plan)

    run = sub.add_parser("run", help="完整交付：生成→里程碑门禁→归因修复→报告")
    run.add_argument("--spec", required=True)
    run.add_argument("--workspace", default="")
    run.add_argument("--blueprint", default="")
    run.add_argument("--cleanroom", action="store_true", help="最后跑一次性干净环境终验（慢）")
    run.add_argument("--max-repairs", type=int, default=2)
    run.add_argument("--resume", action="store_true", help="从 .dah/state.json 断点续传（跳过已通过里程碑）")
    run.add_argument("--json", action="store_true")
    run.add_argument("--verbose", action="store_true")
    run.set_defaults(func=_cmd_run)

    gate = sub.add_parser("gate", help="对已完成层重跑门禁（修复后验证用）")
    gate.add_argument("--workspace", required=True)
    gate.add_argument("--milestone", type=int, default=1)
    gate.add_argument("--cleanroom", action="store_true")
    gate.add_argument("--keep-env", action="store_true")
    gate.add_argument("--json", action="store_true")
    gate.set_defaults(func=_cmd_gate)

    status = sub.add_parser("status", help="查看项目状态")
    status.add_argument("--workspace", required=True)
    status.set_defaults(func=_cmd_status)

    context = sub.add_parser("context", help="上下文账本（抽取/检索/打包）")
    context.add_argument("action", choices=["add", "search", "pack", "stats"])
    context.add_argument("--db", default="")
    context.add_argument("--text", default="")
    context.add_argument("--file", default="")
    context.add_argument("--query", action="append", default=[])
    context.add_argument("--turn", type=int, default=0)
    context.add_argument("--source", default="user")
    context.add_argument("--limit", type=int, default=8)
    context.add_argument("--budget", type=int, default=3000)
    context.add_argument("--out", default="")
    context.set_defaults(func=_cmd_context)

    exp = sub.add_parser("exp", help="经验库（L0/L1/L2 + 治理）")
    exp.add_argument("action", choices=["list", "search", "stats", "govern"])
    exp.add_argument("--db", default="")
    exp.add_argument("--query", default="")
    exp.add_argument("--task-type", default="")
    exp.add_argument("--limit", type=int, default=10)
    exp.set_defaults(func=_cmd_exp)

    bench = sub.add_parser("bench", help="确定性基准（性能/意图/上下文/推理/大项目/桥接）")
    bench.add_argument(
        "--suite",
        default="all",
        choices=["all", "perf", "context", "intent", "reason", "bigproject", "big", "bridge"],
    )
    bench.add_argument("--json", default="")
    bench.set_defaults(func=_cmd_bench)

    capability = sub.add_parser("capability", help="能力边界与模式目录")
    capability.set_defaults(func=_cmd_capability)

    demo = sub.add_parser("demo", help="内置演示：真实交付两个结构化项目")
    demo.add_argument("--cleanroom", action="store_true")
    demo.add_argument("--keep", action="store_true")
    demo.set_defaults(func=_cmd_demo)

    reason = sub.add_parser("reason", help="确定性推理：失败归因 / 规格评审 / 风险登记 / 决策分析")
    reason.add_argument("text", nargs="?", default="", help="失败文本或问题描述")
    reason.add_argument("--file", default="")
    reason.add_argument("--gate-json", default="", help="门禁 JSON（.dah/gate_*.json）")
    reason.add_argument("--spec", default="", help="评审 SPEC.md（缺目标/验收/约束冲突）")
    reason.add_argument("--plan", default="", help="对计划 JSON 做风险登记（FMEA）")
    reason.add_argument("--mode", default="auto", choices=["auto", "failure", "decision", "spec", "risk", "impact"])
    reason.add_argument("--json", action="store_true")
    reason.set_defaults(func=_cmd_reason)

    big = sub.add_parser("big", help="大项目：规模规划 / 影响面 / 断点状态 / 压测 / 确定性重构")
    big.add_argument("action", choices=["plan", "stress", "impact", "state", "rename"])
    big.add_argument("--spec", default="")
    big.add_argument("--workspace", default="")
    big.add_argument("--changed", default="", help="逗号分隔的改动文件")
    big.add_argument("--modules", type=int, default=8)
    big.add_argument("--kind", default="crud-cli", choices=["crud-cli", "data-report"])
    big.add_argument("--old", default="")
    big.add_argument("--new", default="")
    big.add_argument("--apply", action="store_true", help="rename 真实落盘（默认 dry-run）")
    big.add_argument("--json", action="store_true")
    big.set_defaults(func=_cmd_big)

    research = sub.add_parser("research", help="联网 + 本地 RAG 的确定性研究（多查询→去重→抓正文→跨源一致）")
    research.add_argument("query", nargs="+", help="一个或多个检索问题/关键词组")
    research.add_argument("--rag", action="store_true", help="先查本地 RAG")
    research.add_argument("--fetch-top", type=int, default=2)
    research.add_argument("--budget", type=int, default=6000)
    research.add_argument("--json", action="store_true")
    research.set_defaults(func=_cmd_research)

    bridge = sub.add_parser("bridge", help="本地 sidecar 桥接（RAG / 联网 / 计算机能力）")
    bridge.add_argument("action", choices=["status", "tools", "call", "close"])
    bridge.add_argument("--server", default="slm", choices=["slm", "guard", "pc"])
    bridge.add_argument("--tool", default="")
    bridge.add_argument("--args", default="{}")
    bridge.set_defaults(func=_cmd_bridge)

    think = sub.add_parser("think", help="大声思考：把确定性推理/决策步骤逐条输出（非 LLM 生发）")
    think.add_argument("text", nargs="?", default="", help="失败文本 / 问题 / 方案描述")
    think.add_argument("--file", default="")
    think.add_argument("--gate-json", default="", help="门禁 JSON（.dah/gate_*.json）")
    think.add_argument("--spec", default="", help="评审 SPEC.md")
    think.add_argument("--plan", default="", help="对计划 JSON 做风险登记")
    think.add_argument(
        "--mode", default="auto", choices=["auto", "failure", "decision", "spec", "risk", "impact"]
    )
    think.add_argument("--json", action="store_true")
    think.set_defaults(func=_cmd_think)

    trace = sub.add_parser("trace", help="回放项目思考流（.dah/thoughts.jsonl）")
    trace.add_argument("--workspace", required=True)
    trace.add_argument("--limit", type=int, default=0, help="最多显示多少条（0=全部）")
    trace.add_argument("--verbose", action="store_true", help="显示依据/结论/数据")
    trace.add_argument("--json", action="store_true")
    trace.set_defaults(func=_cmd_trace)

    design = sub.add_parser("design", help="设计系统建议（复用 DSH ui-ux-pro-max 离线数据，不调 LLM）")
    design.add_argument("query", help="产品类型/行业/气质，如 \"SaaS 数据看板 深色\"")
    design.add_argument("--platform", default="web")
    design.add_argument("--css", action="store_true", help="只输出 CSS 变量")
    design.add_argument("--json", action="store_true")
    design.set_defaults(func=_cmd_design)

    visual = sub.add_parser("visual", help="视觉 QA：截图 + 本地多模态理解（pc sidecar）")
    visual.add_argument("action", choices=["status", "screenshot", "review", "page"])
    visual.add_argument("--image", default="", help="review 用：截图路径（缺省取最新截图）")
    visual.add_argument("--url", default="", help="page 用：要打开的本地页面 URL")
    visual.add_argument("--question", default="", help="自定义视觉问题")
    visual.add_argument("--out", default="", help="截图保存路径")
    visual.add_argument("--timeout", type=float, default=120.0)
    visual.add_argument("--json", action="store_true")
    visual.set_defaults(func=_cmd_visual)

    lesson = sub.add_parser("lesson", help="反思经验库：失败→修复→经验→自动检查项")
    lesson.add_argument("action", choices=["list", "search", "stats", "govern", "probe"])
    lesson.add_argument("--db", default="")
    lesson.add_argument("--workspace", default="", help="probe 用：项目工作区")
    lesson.add_argument("--query", default="")
    lesson.add_argument("--task-type", default="")
    lesson.add_argument("--limit", type=int, default=10)
    lesson.add_argument("--json", action="store_true")
    lesson.set_defaults(func=_cmd_lesson)

    serve = sub.add_parser("serve", help="作为 MCP stdio server 运行（供 DSH 等 MCP 客户端拉起）")
    serve.set_defaults(func=_cmd_serve)

    gateway = sub.add_parser(
        "gateway",
        help="OpenAI 兼容本地服务：让 DSH 把 DAH 当模型选中（SSE 流式思考+答案）",
    )
    gateway.add_argument("--host", default="127.0.0.1", help="监听地址（默认 127.0.0.1）")
    gateway.add_argument("--port", type=int, default=8092, help="监听端口（默认 8092）")
    gateway.add_argument("--log", default="", help="请求日志路径（默认 data/gateway_requests.jsonl）")
    gateway.add_argument("--no-log", action="store_true", help="关闭请求日志")
    gateway.add_argument("--no-web", action="store_true", help="知识路由不联网（只用本地 RAG）")
    gateway.add_argument("--probe", action="store_true", help="起临时服务自测后退出（0=通过）")
    gateway.add_argument("--json", action="store_true")
    gateway.set_defaults(func=_cmd_gateway)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args) or 0)
    except KeyboardInterrupt:
        print("已中断", file=sys.stderr)
        return 130
    except Exception as exc:  # noqa: BLE001 - CLI 统一错误出口
        print(f"错误: {type(exc).__name__}: {exc}", file=sys.stderr)
        if "--traceback" in (argv or sys.argv):
            raise
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
