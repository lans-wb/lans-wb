"""确定性基准：性能 / 意图门控准确率 / 上下文保真 / 端到端交付。

OWNED BY Lead。原则：只测真实实现的真实路径，不测 mock；每个指标有 target 与 ok 判定。
"""

from __future__ import annotations

import statistics
import time
from pathlib import Path
from typing import Any, Callable

from . import paths, util
from .schemas import BenchMetric


def _pct(values: list[float], percent: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, int(round((percent / 100.0) * (len(ordered) - 1)))))
    return ordered[index]


def _measure(fn: Callable[[], Any], *, repeat: int = 20) -> tuple[list[float], Any]:
    samples: list[float] = []
    result = None
    for _ in range(repeat):
        started = time.perf_counter()
        result = fn()
        samples.append((time.perf_counter() - started) * 1000.0)
    return samples, result


def bench_perf() -> dict[str, Any]:
    """核心阶段耗时（毫秒，P50/P95），全部本地纯程序。"""
    from . import planner
    from .intent import detect
    from .patterns import parse_blueprint
    from .schemas import Blueprint
    from .spec import from_markdown, to_markdown

    requirement = _demo_requirement("expense")
    metrics: list[BenchMetric] = []

    intent_samples, _ = _measure(lambda: detect(requirement), repeat=30)
    metrics.append(
        BenchMetric(
            name="intent.detect.p95",
            value=round(_pct(intent_samples, 95), 2),
            unit="ms",
            target=5.0,
            ok=_pct(intent_samples, 95) <= 5.0,
        )
    )
    bp_samples, blueprint = _measure(lambda: parse_blueprint(requirement), repeat=20)
    metrics.append(
        BenchMetric(
            name="patterns.parse_blueprint.p95",
            value=round(_pct(bp_samples, 95), 2),
            unit="ms",
            target=20.0,
            ok=_pct(bp_samples, 95) <= 20.0,
        )
    )
    from .clarify import build_spec

    spec_samples, spec = _measure(lambda: build_spec(requirement, {}, blueprint=blueprint.to_dict()), repeat=20)
    metrics.append(
        BenchMetric(
            name="clarify.build_spec.p95",
            value=round(_pct(spec_samples, 95), 2),
            unit="ms",
            target=10.0,
            ok=_pct(spec_samples, 95) <= 10.0,
        )
    )
    md_samples, spec_md = _measure(lambda: to_markdown(spec), repeat=20)
    metrics.append(
        BenchMetric(
            name="spec.to_markdown.p95",
            value=round(_pct(md_samples, 95), 2),
            unit="ms",
            target=10.0,
            ok=_pct(md_samples, 95) <= 10.0,
        )
    )
    parse_samples, _ = _measure(lambda: from_markdown(spec_md), repeat=20)
    metrics.append(
        BenchMetric(
            name="spec.from_markdown.p95",
            value=round(_pct(parse_samples, 95), 2),
            unit="ms",
            target=20.0,
            ok=_pct(parse_samples, 95) <= 20.0,
        )
    )
    plan_samples, plan = _measure(lambda: planner.plan_project(spec, blueprint=blueprint), repeat=20)
    metrics.append(
        BenchMetric(
            name="planner.plan_project.p95",
            value=round(_pct(plan_samples, 95), 2),
            unit="ms",
            target=30.0,
            ok=_pct(plan_samples, 95) <= 30.0,
        )
    )
    from .patterns import generate_all

    gen_samples, files = _measure(lambda: generate_all(blueprint), repeat=20)
    metrics.append(
        BenchMetric(
            name="patterns.generate_all.p95",
            value=round(_pct(gen_samples, 95), 2),
            unit="ms",
            target=100.0,
            ok=_pct(gen_samples, 95) <= 100.0,
        )
    )
    return {
        "suite": "perf",
        "metrics": [item.to_dict() for item in metrics],
        "facts": {
            "blueprint_modules": len(blueprint.modules),
            "plan_tasks": len(plan.tasks),
            "generated_files": len(files),
            "generated_chars": sum(len(text) for text in files.values()),
        },
        "ok": all(item.ok for item in metrics),
    }


def bench_intent() -> dict[str, Any]:
    """意图门控：用 bench/intent_cases.json 用例测准确率与延迟。"""
    from .intent import detect

    case_file = paths.REPO_ROOT / "bench" / "intent_cases.json"
    cases = util.read_json(case_file, []) or []
    if not cases:
        return {"suite": "intent", "ok": False, "error": f"没有用例文件: {case_file}"}
    correct = 0
    clear_correct = 0
    latencies: list[float] = []
    failures: list[dict[str, Any]] = []
    for case in cases:
        started = time.perf_counter()
        result = detect(str(case.get("text", "")))
        latencies.append((time.perf_counter() - started) * 1000.0)
        expected_intent = case.get("expected_intent")
        expected_clear = case.get("expect_clear")
        intent_ok = expected_intent is None or result.intent_type == expected_intent
        clear_ok = expected_clear is None or bool(result.clear) == bool(expected_clear)
        correct += 1 if intent_ok else 0
        clear_correct += 1 if clear_ok else 0
        if not (intent_ok and clear_ok):
            failures.append(
                {
                    "text": util.clip(case.get("text", ""), 120),
                    "expected": {"intent": expected_intent, "clear": expected_clear},
                    "actual": {"intent": result.intent_type, "clear": result.clear, "signals": result.signals[:5]},
                }
            )
    total = len(cases)
    accuracy = correct / total if total else 0.0
    clear_accuracy = clear_correct / total if total else 0.0
    metrics = [
        BenchMetric(name="intent.accuracy", value=round(accuracy, 4), unit="ratio", target=0.90, ok=accuracy >= 0.90).to_dict(),
        BenchMetric(
            name="intent.clear_accuracy",
            value=round(clear_accuracy, 4),
            unit="ratio",
            target=0.85,
            ok=clear_accuracy >= 0.85,
        ).to_dict(),
        BenchMetric(
            name="intent.p95",
            value=round(_pct(latencies, 95), 2),
            unit="ms",
            target=5.0,
            ok=_pct(latencies, 95) <= 5.0,
        ).to_dict(),
    ]
    return {
        "suite": "intent",
        "cases": total,
        "metrics": metrics,
        "failures": failures[:12],
        "ok": all(item["ok"] for item in metrics),
    }


def bench_context() -> dict[str, Any]:
    """上下文保真：dah_pack 对比 naive 截断的关键事实召回（60 轮 / 12k 字符 / 6x 压缩）。"""
    from .context import fidelity_bench

    report = fidelity_bench()
    pack = report.get("dah_pack", {})
    naive = report.get("naive_tail", {})
    metrics = [
        BenchMetric(
            name="context.key_fact_recall",
            value=round(float(pack.get("key_fact_recall", 0.0)), 4),
            unit="ratio",
            target=0.95,
            ok=float(pack.get("key_fact_recall", 0.0)) >= 0.95,
        ).to_dict(),
        BenchMetric(
            name="context.delta_vs_naive_tail",
            value=round(float(report.get("delta_key_fact_recall_vs_naive_tail", 0.0)), 4),
            unit="ratio",
            target=0.40,
            ok=float(report.get("delta_key_fact_recall_vs_naive_tail", 0.0)) >= 0.40,
        ).to_dict(),
        BenchMetric(
            name="context.naive_tail_recall",
            value=round(float(naive.get("key_fact_recall", 0.0)), 4),
            unit="ratio",
        ).to_dict(),
    ]
    return {"suite": "context", **report, "metrics": metrics, "ok": bool(report.get("ok", True))}


#: 推理基准场景：输入 → top-1 假设必须命中的关键词（不绑定具体分类名，跨实现稳健）。
REASON_BENCH_CASES: tuple[dict[str, Any], ...] = (
    {
        "text": "Traceback (most recent call last):\nModuleNotFoundError: No module named 'pandas'",
        "keywords": ["pandas", "依赖", "module"],
    },
    {
        "text": "ImportError: attempted relative import with no known parent package",
        "keywords": ["相对导入", "relative", "包"],
    },
    {
        "text": "AssertionError: assert 41 == 42\nFAILED tests/test_total.py::test_sum",
        "keywords": ["assert", "断言", "测试"],
    },
    {
        "text": "TimeoutError: pytest timed out after 120s while running tests/test_api.py",
        "keywords": ["timeout", "超时"],
    },
    {
        "text": "FAILED tests/test_cli.py::test_help - SystemExit: 2\nentry smoke failed: python main.py --help exited 2",
        "keywords": ["cli", "入口", "exit", "测试"],
    },
    {
        "text": "contract check failed: missing symbol `main` in `main.py`; expected entry point not found",
        "keywords": ["符号", "symbol", "main", "契约"],
    },
    {
        "text": "SyntaxError: invalid syntax (sales_report/models.py, line 12)",
        "keywords": ["语法", "syntax", "12"],
    },
)


def bench_reason() -> dict[str, Any]:
    """推理引擎基准：7 类失败文本的 top-1 命中率 + 延迟。"""
    from .reason import analyze_text

    hits = 0
    latencies: list[float] = []
    failures: list[dict[str, Any]] = []
    for case in REASON_BENCH_CASES:
        started = time.perf_counter()
        result = analyze_text(str(case["text"]))
        latencies.append((time.perf_counter() - started) * 1000.0)
        hypotheses = result.get("hypotheses") or []
        top = hypotheses[0] if hypotheses else {}
        claim = str(top.get("claim", "")) + " " + str(top.get("explanation", ""))
        matched = any(keyword.lower() in claim.lower() for keyword in case["keywords"])
        hits += 1 if matched else 0
        if not matched:
            failures.append({"text": util.clip(str(case["text"]), 120), "top": util.clip(claim, 200)})
    total = len(REASON_BENCH_CASES)
    accuracy = hits / total if total else 0.0
    metrics = [
        BenchMetric(name="reason.top1_accuracy", value=round(accuracy, 4), unit="ratio", target=0.90, ok=accuracy >= 0.90).to_dict(),
        BenchMetric(
            name="reason.analyze.p95",
            value=round(_pct(latencies, 95), 2),
            unit="ms",
            target=20.0,
            ok=_pct(latencies, 95) <= 20.0,
        ).to_dict(),
    ]
    return {"suite": "reason", "cases": total, "metrics": metrics, "failures": failures[:8], "ok": all(item["ok"] for item in metrics)}


def bench_bigproject() -> dict[str, Any]:
    """大项目基准：8 模块合成 SPEC 的 parse→plan→validate 全链耗时与规模。"""
    from .bigproject.scale import module_graph, validate_scale
    from .bigproject.stress import synthetic_spec
    from .patterns import parse_blueprint
    from .planner import plan_project
    from .spec import from_markdown

    def _pipeline() -> dict[str, Any]:
        markdown = synthetic_spec(8)
        spec = from_markdown(markdown)
        blueprint = parse_blueprint(markdown)
        plan = plan_project(spec, blueprint=blueprint)
        problems = validate_scale(plan)
        graph = module_graph(blueprint)
        return {
            "modules": len(blueprint.modules),
            "tasks": len(plan.tasks),
            "layers": len(plan.layers),
            "files": len({path for task in plan.tasks for path in task.files}),
            "problems": problems,
            "critical_path": graph.get("critical_path", []) if isinstance(graph, dict) else [],
        }

    samples, facts = _measure(_pipeline, repeat=5)
    ok = bool(facts.get("tasks", 0) >= 20 and facts.get("layers", 0) >= 3 and not facts.get("problems"))
    metrics = [
        BenchMetric(
            name="bigproject.pipeline.p95",
            value=round(_pct(samples, 95), 2),
            unit="ms",
            target=3000.0,
            ok=_pct(samples, 95) <= 3000.0,
        ).to_dict(),
        BenchMetric(name="bigproject.tasks", value=float(facts.get("tasks", 0)), unit="count", target=20.0, ok=ok).to_dict(),
        BenchMetric(name="bigproject.layers", value=float(facts.get("layers", 0)), unit="count", target=3.0, ok=ok).to_dict(),
    ]
    return {"suite": "bigproject", "facts": {k: v for k, v in facts.items() if k != "problems"}, "problems": facts.get("problems", []), "metrics": metrics, "ok": all(item["ok"] for item in metrics)}


def bench_bridge() -> dict[str, Any]:
    """桥接基准：三个本地 sidecar 可用性 + 冷/热探测耗时（不发起真实检索）。"""
    from .bridge import server_status
    from .bridge.servers import server_specs

    statuses = server_status()
    available = sum(1 for item in statuses if item.get("available"))
    samples: list[float] = []
    for _ in range(5):
        started = time.perf_counter()
        server_status()
        samples.append((time.perf_counter() - started) * 1000.0)
    metrics = [
        BenchMetric(name="bridge.servers_available", value=float(available), unit="count", target=1.0, ok=available >= 1).to_dict(),
        BenchMetric(
            name="bridge.status_probe.p95",
            value=round(_pct(samples, 95), 2),
            unit="ms",
            target=100.0,
            ok=_pct(samples, 95) <= 100.0,
        ).to_dict(),
    ]
    return {
        "suite": "bridge",
        "servers": [dict(item) for item in statuses],
        "specs": sorted(server_specs().keys()),
        "metrics": metrics,
        "ok": all(item["ok"] for item in metrics),
    }


def run_bench(*, suite: str = "all") -> dict[str, Any]:
    paths.ensure_data_dirs()
    results: dict[str, Any] = {"suite": suite, "started_at": util.now_iso(), "parts": {}}
    if suite in ("all", "perf"):
        results["parts"]["perf"] = bench_perf()
    if suite in ("all", "intent"):
        results["parts"]["intent"] = bench_intent()
    if suite in ("all", "context"):
        results["parts"]["context"] = bench_context()
    if suite in ("all", "reason"):
        results["parts"]["reason"] = bench_reason()
    if suite in ("all", "bigproject", "big"):
        results["parts"]["bigproject"] = bench_bigproject()
    if suite in ("all", "bridge"):
        results["parts"]["bridge"] = bench_bridge()
    results["ok"] = all(part.get("ok", False) for part in results["parts"].values())
    results["finished_at"] = util.now_iso()
    report_path = paths.DATA_DIR / "bench" / "latest.json"
    util.write_json(report_path, results)
    results["report_path"] = str(report_path)
    return results


def _demo_requirement(name: str) -> str:
    """基准用的需求文本：直接复用 demo 里冻结的完整 SPEC（含蓝图块）。"""
    from .demo import EXPENSE_SPEC

    if name == "expense":
        return EXPENSE_SPEC
    return ""
