"""大项目能力压测：3 个规模（4/8/12 模块）的 plan+validate+generate 耗时与规模指标。

用法：
    python bench/bigproject_bench.py                     # 4/8/12 三档，写 data/bench/bigproject.json
    python bench/bigproject_bench.py --sizes 4,8 --json  # 自选规模
    python bench/bigproject_bench.py --compile           # 额外跑 compileall（更慢）

输出（JSON）：
    {generated_at, python, version, sizes: [{module_count, tasks, layers, files, parallel_width,
     critical_path_length, phases_ms: {parse, plan, validate, generate, total}, ok}], summary}
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:  # 允许 `python bench/bigproject_bench.py` 直接运行
    sys.path.insert(0, str(REPO_ROOT))

from dah import paths, planner, util  # noqa: E402
from dah.bigproject import stress  # noqa: E402
from dah.bigproject.scale import validate_scale  # noqa: E402
from dah.patterns import generate_all, parse_blueprint  # noqa: E402

#: 默认压测规模（业务模块数）。
DEFAULT_SIZES: tuple[int, ...] = (4, 8, 12)
#: 输出路径（data/bench/bigproject.json，可用 --out 覆盖）。
DEFAULT_OUT = paths.DATA_DIR / "bench" / "bigproject.json"


def _ms(started: float) -> float:
    """毫秒耗时（保留 2 位小数，便于观察小规模项目的真实速度）。"""

    return round((time.perf_counter() - started) * 1000, 2)


def run_size(module_count: int, *, run_compile: bool = False) -> dict[str, Any]:
    """单规模压测：parse → plan → validate → generate → 落盘（可选 compileall）。"""

    started = time.perf_counter()
    bundle = stress.synthetic_spec(module_count, "crud-cli")
    phases: dict[str, float] = {}

    mark = time.perf_counter()
    parsed = parse_blueprint(bundle["spec_markdown"])
    parse_ms = _ms(mark)

    mark = time.perf_counter()
    plan = planner.plan_project(bundle["spec"], blueprint=parsed if parsed.modules else bundle["blueprint"])
    plan_ms = _ms(mark)

    mark = time.perf_counter()
    plan_problems = planner.validate_plan(plan)
    scale_problems = validate_scale(plan)
    validate_ms = _ms(mark)

    mark = time.perf_counter()
    generated = generate_all(parsed if parsed.modules else bundle["blueprint"])
    generate_ms = _ms(mark)

    mark = time.perf_counter()
    temp = Path(tempfile.mkdtemp(prefix="dah-bench-"))
    try:
        for relative, content in generated.items():
            target = temp / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        write_ms = _ms(mark)
    finally:
        shutil.rmtree(temp, ignore_errors=True)

    phases.update(
        {
            "parse_ms": parse_ms,
            "plan_ms": plan_ms,
            "validate_ms": validate_ms,
            "generate_ms": generate_ms,
            "write_ms": write_ms,
        }
    )
    compile_ok: bool | None = None
    if run_compile:
        report = stress.stress_plan(module_count, "crud-cli", compile_generated=True)
        compile_ok = bool(report["compile_ok"])
        phases["compile_ms"] = float(report["phases_ms"].get("compile_ms", 0))
    total_ms = _ms(started)
    phases["total_ms"] = total_ms
    return {
        "module_count": module_count,
        "project_key": bundle["project_key"],
        "files": len(generated),
        "tasks": len(plan.tasks),
        "layers": len(plan.layers),
        "layer_sizes": [len(layer) for layer in plan.layers],
        "parallel_width": max((len(layer) for layer in plan.layers), default=0),
        "critical_path_length": stress.module_graph(parsed)["critical_path_length"],
        "plan_problems": len(plan_problems),
        "scale_problems": len(scale_problems),
        "compile_ok": compile_ok,
        "phases_ms": phases,
        "ok": bool(generated and not plan_problems and not scale_problems),
    }


def run_bench(sizes: tuple[int, ...] = DEFAULT_SIZES, *, run_compile: bool = False) -> dict[str, Any]:
    """跑多规模压测并返回汇总（不落盘）。"""

    results = [run_size(int(size), run_compile=run_compile) for size in sizes]
    large = next((item for item in results if item["module_count"] >= 12), results[-1] if results else None)
    return {
        "generated_at": util.now_iso(),
        "python": sys.version.split()[0],
        "version": stress.SYNTH_VERSION,
        "run_compile": bool(run_compile),
        "sizes": results,
        "summary": {
            "sizes": [item["module_count"] for item in results],
            "max_tasks": large["tasks"] if large else 0,
            "max_layers": large["layers"] if large else 0,
            "max_files": large["files"] if large else 0,
            "max_parallel_width": large["parallel_width"] if large else 0,
            "tasks_ge_40": bool(large and large["tasks"] >= 40),
            "layers_ge_4": bool(large and large["layers"] >= 4),
            "all_ok": all(item["ok"] for item in results),
        },
    }


def main(argv: list[str] | None = None) -> int:
    """CLI 入口：生成压测 JSON（默认 data/bench/bigproject.json）。"""

    parser = argparse.ArgumentParser(prog="bigproject-bench", description="DAH 大项目能力压测")
    parser.add_argument("--sizes", default="4,8,12", help="模块数列表（默认 4,8,12）")
    parser.add_argument("--out", default=str(DEFAULT_OUT), help="输出 JSON 路径")
    parser.add_argument("--compile", action="store_true", help="额外跑 compileall（慢）")
    parser.add_argument("--json", action="store_true", help="打印 JSON 到 stdout")
    args = parser.parse_args(list(argv) if argv is not None else None)
    try:
        sizes = tuple(int(item.strip()) for item in str(args.sizes).split(",") if item.strip())
    except ValueError:
        print(f"非法 --sizes: {args.sizes}", file=sys.stderr)
        return 2
    payload = run_bench(sizes, run_compile=args.compile)
    out_path = Path(args.out)
    util.write_json(out_path, payload)
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(f"压测完成 -> {out_path}")
        print(f"{'模块':>4} {'任务':>5} {'层数':>4} {'文件':>5} {'宽度':>4} {'plan+validate+generate(ms)':>26}")
        for item in payload["sizes"]:
            phases = item["phases_ms"]
            cost = phases["parse_ms"] + phases["plan_ms"] + phases["validate_ms"] + phases["generate_ms"]
            print(
                f"{item['module_count']:>4} {item['tasks']:>5} {item['layers']:>4} {item['files']:>5} "
                f"{item['parallel_width']:>4} {cost:>26.2f}"
            )
        summary = payload["summary"]
        print(
            f"最大规模: {summary['max_tasks']} 任务 / {summary['max_layers']} 层 / {summary['max_files']} 文件；"
            f"tasks>=40={summary['tasks_ge_40']} layers>=4={summary['layers_ge_4']} all_ok={summary['all_ok']}"
        )
    return 0 if payload["summary"]["all_ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
