"""DAH 推理层基准：6 类失败场景 × 3 个变体，算 top-1 归因准确率与延迟。

用法：
    python bench/reason_bench.py                # 输出 JSON 到 stdout 并写 data/bench/reason.json
    python bench/reason_bench.py --compact      # 单行 JSON
    python bench/reason_bench.py --repeats 30   # 延迟采样次数（默认 20）

指标：
- top1_accuracy：18 个样例（6 场景 × 3 变体）的归因类别是否命中预期；
- latency：对所有样例重复调用 `analyze_text/analyze_gate` 的 P50/P95/最大值（毫秒）；
- 阈值：accuracy ≥ 0.9、P95 < 20ms；退出码 0 = 达标，1 = 未达标（JSON 的 ok 字段同步）。

延迟是非确定性指标，只写进 bench 结果，不参与任何单测断言。
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from dah.reason import analyze_gate, analyze_text  # noqa: E402

#: top-1 归因准确率下限。
ACCURACY_TARGET = 0.9
#: 单次分析 P95 延迟上限（毫秒）。
P95_TARGET_MS = 20.0
#: 每个样例的延迟采样次数。
DEFAULT_REPEATS = 20
#: 结果落盘位置。
OUTPUT_PATH = ROOT / "data" / "bench" / "reason.json"


def _text(text: str, expected: str, name: str) -> dict:
    return {"name": name, "expected": expected, "mode": "text", "text": text}


def _gate(payload: dict, expected: str, name: str) -> dict:
    return {"name": name, "expected": expected, "mode": "gate", "payload": payload}


def _gate_payload(
    kind: str,
    seq: int,
    attribution_category: str,
    reason: str,
    checks: list[dict],
) -> dict:
    return {
        "kind": kind,
        "milestone_seq": seq,
        "status": "failed",
        "ok": False,
        "reason": reason,
        "attribution": {
            "category": attribution_category,
            "detail": reason,
            "files": [],
            "modules": [],
        },
        "checks": checks,
    }


#: 6 类失败场景，每类 3 个变体（共 18 个样例）。
SCENARIOS: dict[str, list[dict]] = {
    "import_error": [
        _text(
            "Traceback (most recent call last):\n"
            '  File "main.py", line 3, in <module>\n'
            "    import requests\n"
            "ModuleNotFoundError: No module named 'requests'\n",
            "import_error",
            "import.module_missing",
        ),
        _text(
            "ImportError: cannot import name 'load' from 'utils' (utils.py)",
            "import_error",
            "import.symbol_missing",
        ),
        _text(
            "ImportError: attempted relative import with no known parent package",
            "import_error",
            "import.relative",
        ),
    ],
    "test_failure": [
        _text(
            "FAILED tests/test_store.py::test_add - AssertionError: assert 1 == 2\n1 failed, 3 passed in 0.12s",
            "test_failure",
            "test.assert_mismatch",
        ),
        _text(
            "FAILED tests/test_calc.py::test_sum - AssertionError: assert 5 == 6\n2 failed, 5 passed",
            "test_failure",
            "test.failed_case",
        ),
        _text(
            "FAILED tests/test_api.py::test_get - AssertionError: assert None == {'ok': True}",
            "test_failure",
            "test.api_assert",
        ),
    ],
    "timeout": [
        _text("pytest 执行超时：command timed out after 120s", "timeout", "timeout.pytest"),
        _text("TimeoutError: operation timed out after 30s", "timeout", "timeout.operation"),
        _text("门禁检查超时（超过时限 600s）：pytest", "timeout", "timeout.gate"),
    ],
    "dependency_missing": [
        _text(
            "ERROR: Could not find a version that satisfies the requirement pandas==2.0 (from versions: none)",
            "dependency_missing",
            "dependency.version",
        ),
        _text("ERROR: requests is not installed", "dependency_missing", "dependency.not_installed"),
        _text(
            "No matching distribution found for numpy==9.9.9",
            "dependency_missing",
            "dependency.no_distribution",
        ),
    ],
    "missing_file": [
        _text("门禁失败：缺文件: calc.py, main.py", "missing_file", "contract.missing_files"),
        _text("missing_file: src/store.py", "missing_file", "contract.missing_file"),
        _text("契约要求文件缺失：tests/test_calc.py", "missing_file", "contract.missing_file_cn"),
    ],
    "mixed": [
        _gate(
            _gate_payload(
                "milestone",
                2,
                "test_failure",
                "里程碑 L2 门禁失败（test_failure）：pytest 失败",
                [
                    {
                        "name": "pytest",
                        "status": "failed",
                        "detail": "FAILED tests/test_store.py::test_add - AssertionError: assert 1 == 2",
                    },
                    {"name": "entry", "status": "skipped", "detail": "前序检查失败，跳过"},
                ],
            ),
            "test_failure",
            "mixed.gate_test",
        ),
        _gate(
            _gate_payload(
                "milestone",
                1,
                "import_error",
                "里程碑 L1 门禁失败（import_error）：集成 import 失败",
                [
                    {
                        "name": "integration",
                        "status": "failed",
                        "detail": "No module named 'calc' 导入失败",
                    },
                    {"name": "pytest", "status": "skipped", "detail": "前序检查失败，跳过"},
                ],
            ),
            "import_error",
            "mixed.gate_import",
        ),
        _text(
            "FAILED tests/test_calc.py::test_add - AssertionError: assert 1 == 2\n\n"
            "Traceback (most recent call last):\n"
            '  File "calc.py", line 1\n'
            "ModuleNotFoundError: No module named 'numpy'\n",
            "import_error",
            "mixed.text_import_blocks_tests",
        ),
    ],
}


def _analyze(case: dict):
    if case["mode"] == "gate":
        return analyze_gate(case["payload"])
    return analyze_text(case["text"], kind="failure")


def _sample_cases() -> list[dict]:
    cases: list[dict] = []
    for scenario, items in SCENARIOS.items():
        for item in items:
            case = dict(item)
            case["scenario"] = scenario
            cases.append(case)
    return cases


def _percentile(values: list[float], ratio: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = max(0, min(len(ordered) - 1, int(round(ratio * (len(ordered) - 1)))))
    return ordered[index]


def run(repeats: int = DEFAULT_REPEATS) -> dict:
    cases = _sample_cases()
    samples: list[dict] = []
    per_scenario: dict[str, dict[str, int]] = {
        scenario: {"correct": 0, "total": 0} for scenario in SCENARIOS
    }
    for case in cases:
        result = _analyze(case)
        actual = str(result.category or "unknown")
        correct = actual == case["expected"]
        per_scenario[case["scenario"]]["total"] += 1
        per_scenario[case["scenario"]]["correct"] += 1 if correct else 0
        samples.append(
            {
                "name": case["name"],
                "scenario": case["scenario"],
                "expected": case["expected"],
                "actual": actual,
                "correct": correct,
                "confidence": round(float(result.confidence or 0.0), 6),
                "hypotheses": len(result.hypotheses),
                "rules_fired": len(result.rules_fired),
            }
        )

    sample_count = len(cases)
    correct_count = sum(1 for sample in samples if sample["correct"])
    accuracy = correct_count / sample_count if sample_count else 0.0

    timings: list[float] = []
    for _ in range(max(1, int(repeats))):
        for case in cases:
            started = time.perf_counter()
            _analyze(case)
            timings.append((time.perf_counter() - started) * 1000.0)
    p50 = statistics.median(timings) if timings else 0.0
    p95 = _percentile(timings, 0.95)
    max_ms = max(timings) if timings else 0.0

    accuracy_ok = accuracy >= ACCURACY_TARGET
    latency_ok = p95 < P95_TARGET_MS
    scenario_accuracy = {
        scenario: round(stats["correct"] / stats["total"], 4) if stats["total"] else 0.0
        for scenario, stats in per_scenario.items()
    }
    return {
        "ok": bool(accuracy_ok and latency_ok),
        "checks": {
            "accuracy": bool(accuracy_ok),
            "latency_p95": bool(latency_ok),
        },
        "targets": {"top1_accuracy": ACCURACY_TARGET, "p95_ms": P95_TARGET_MS},
        "params": {"samples": sample_count, "scenarios": len(SCENARIOS), "repeats": int(repeats)},
        "accuracy": {
            "top1": round(accuracy, 4),
            "correct": correct_count,
            "total": sample_count,
            "by_scenario": scenario_accuracy,
        },
        "latency": {
            "unit": "ms",
            "samples": len(timings),
            "p50_ms": round(p50, 3),
            "p95_ms": round(p95, 3),
            "max_ms": round(max_ms, 3),
        },
        "samples": samples,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime()),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="DAH 推理层基准（输出 JSON 指标）")
    parser.add_argument("--repeats", type=int, default=DEFAULT_REPEATS, help="每个样例的延迟采样次数")
    parser.add_argument("--compact", action="store_true", help="输出单行 JSON")
    parser.add_argument("--out", default=str(OUTPUT_PATH), help="结果落盘路径")
    args = parser.parse_args(argv)

    result = run(args.repeats)
    payload = json.dumps(result, ensure_ascii=False, indent=None if args.compact else 2)
    output_path = Path(args.out)
    try:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    except OSError as exc:  # pragma: no cover - 磁盘异常不应让基准崩溃
        print(f"警告：bench 结果写入失败：{exc}", file=sys.stderr)
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass
    print(payload)
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
