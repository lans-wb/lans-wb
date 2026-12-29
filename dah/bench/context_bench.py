"""DAH 上下文层基准（命令行输出 JSON 指标）。

用法：
    python bench/context_bench.py                     # 默认参数，stdout 输出 JSON
    python bench/context_bench.py --compact           # 单行 JSON
    python bench/context_bench.py --turns 30 --budget-chars 2000 --seed 7 --facts 10000

指标内容：
- extract:  7 类事实抽取数量与耗时；
- ledger:  JSONL 追加写吞吐 + 重载一致性；
- store:   1 万条事实写入耗时 + 中文查询延迟（中位数 / p90），检查 < 5ms；
- packer:  fidelity_bench（naive_head / naive_tail / dah_pack 的召回率与字符数）。

退出码：0 = 全部阈值达标；1 = 有指标未达标。JSON 里 ok 字段同步反映。
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from dah.context.extract import extract_facts  # noqa: E402
from dah.context.ledger import Ledger  # noqa: E402
from dah.context.packer import (  # noqa: E402
    _bench_corpus,
    fidelity_bench,
    pack_facts,
)
from dah.context.store import ContextStore  # noqa: E402
from dah.schemas import ContextFact  # noqa: E402

#: store 延迟阈值（毫秒）：1 万条事实内单查询 < 5ms
_STORE_LATENCY_MS = 5.0
#: 打包延迟阈值（毫秒）：长对话抽取出的 300 条事实内单次打包 < 20ms
_PACK_LATENCY_MS = 20.0
#: 每类查询的采样次数
_QUERY_SAMPLES = 30

_EXTRACT_SAMPLE = (
    "决定采用 SQLite FTS5 做检索，写入 data/context.db:42；"
    "硬约束：必须只用标准库，禁止调用任何 LLM；"
    "参数 budget_chars=4000，至少 30 轮，单查询不超过 5ms；"
    "待定：缓存策略与并发模型，下轮再确认。"
)


def _timings_ms(callable_once, samples: int = _QUERY_SAMPLES) -> list[float]:
    values: list[float] = []
    for _ in range(max(1, samples)):
        started = time.perf_counter()
        callable_once()
        values.append((time.perf_counter() - started) * 1000.0)
    return values


def _median_ms(callable_once, samples: int = _QUERY_SAMPLES) -> float:
    return round(statistics.median(_timings_ms(callable_once, samples)), 3)


def bench_extract() -> dict:
    """抽取基准：7 类事实的数量分布 + 单次抽取耗时。"""
    facts = extract_facts(_EXTRACT_SAMPLE, turn=3)
    kinds: dict[str, int] = {}
    for fact in facts:
        kinds[fact.kind] = kinds.get(fact.kind, 0) + 1
    return {
        "facts": len(facts),
        "kinds": {name: kinds[name] for name in sorted(kinds)},
        "median_ms": _median_ms(lambda: extract_facts(_EXTRACT_SAMPLE, turn=3), samples=20),
        "sample": [{"kind": fact.kind, "text": fact.text} for fact in facts[:6]],
    }


def bench_ledger() -> dict:
    """账本基准：JSONL 追加写吞吐 + 关闭重开后的加载一致性。"""
    with tempfile.TemporaryDirectory() as tmpdir:
        path = Path(tmpdir) / "ledger.jsonl"
        ledger = Ledger(path)
        count = 500
        started = time.perf_counter()
        for index in range(count):
            ledger.add(
                "number",
                f"项目预算 {index} 万",
                key="项目预算",
                value=f"{index}万",
                turn=index,
                priority=2,
            )
        add_ms = (time.perf_counter() - started) * 1000.0
        reloaded = Ledger(path)
        search_started = time.perf_counter()
        hits = reloaded.search("预算", limit=8)
        search_ms = (time.perf_counter() - search_started) * 1000.0
        result = {
            "facts": count,
            "add_ms_total": round(add_ms, 3),
            "add_us_per_fact": round(add_ms * 1000.0 / count, 3),
            "file_bytes": path.stat().st_size,
            "reload_count": len(reloaded),
            "reload_consistent": len(reloaded) == count,
            "search_hits": len(hits),
            "search_ms": round(search_ms, 3),
        }
        result["ok"] = bool(
            result["reload_consistent"] and result["search_hits"] > 0
        )
        return result


def _bench_facts(count: int) -> list[ContextFact]:
    kinds = ("constraint", "decision", "param", "path", "number", "open", "fact")
    facts: list[ContextFact] = []
    for index in range(count):
        pieces = [f"第{index}条事实"]
        if index % 3 == 0:
            pieces.append("项目预算 12 万")
        if index % 50 == 0:
            pieces.append("稀有词 缓存策略")
        pieces.append("讨论进展说明")
        facts.append(
            ContextFact(
                fact_id=f"bench-{index}",
                kind=kinds[index % len(kinds)],
                key=f"k{index}",
                value=f"v{index}",
                text=" ".join(pieces),
                turn=index,
                priority=index % 4,
            )
        )
    return facts


def bench_store(facts_count: int) -> dict:
    """检索基准：1 万条事实写入耗时 + 多组中文查询延迟。"""
    store = ContextStore(":memory:")
    try:
        facts = _bench_facts(max(1, int(facts_count)))
        started = time.perf_counter()
        store.add_facts(facts)
        insert_ms = (time.perf_counter() - started) * 1000.0

        queries = ["项目预算", "预算", "讨论进展", "稀有词 缓存", "缓存", "不存在zz"]
        latency: dict[str, dict] = {}
        all_fast = True
        for query in queries:
            values = _timings_ms(lambda query=query: store.search(query, limit=8))
            median = statistics.median(values)
            p90 = sorted(values)[max(0, int(len(values) * 0.9) - 1)]
            latency[query] = {
                "hits": len(store.search(query, limit=8)),
                "median_ms": round(median, 3),
                "p90_ms": round(p90, 3),
            }
            if median >= _STORE_LATENCY_MS:
                all_fast = False
        stats = store.stats()
        return {
            "facts": stats["facts"],
            "insert_10k_ms": round(insert_ms, 3),
            "tokenizer": stats["tokenizer"],
            "fts": stats["fts"],
            "latency": latency,
            "latency_threshold_ms": _STORE_LATENCY_MS,
            "ok": bool(all_fast and stats["facts"] == len(facts)),
        }
    finally:
        store.close()


def bench_packer(turns: int, budget_chars: int, seed: int) -> dict:
    """打包基准：fidelity_bench 三策略对比（固定 seed 完全可复现）+ 打包耗时。

    耗时是非确定性指标，只放在 bench 里，不进 fidelity_bench 的返回（保证基准可复现）。
    """
    result = fidelity_bench(turns=turns, budget_chars=budget_chars, seed=seed)
    _transcript, turn_texts, _key_facts = _bench_corpus(turns, seed)
    facts: list[ContextFact] = []
    for index, text in enumerate(turn_texts):
        facts.extend(extract_facts(text, turn=index))
    timings = _timings_ms(
        lambda: pack_facts(facts, budget_chars=budget_chars), samples=15
    )
    median_ms = statistics.median(timings)
    p90_ms = sorted(timings)[max(0, int(len(timings) * 0.9) - 1)]
    latency_ok = median_ms < _PACK_LATENCY_MS
    result["pack_latency"] = {
        "facts": len(facts),
        "median_ms": round(median_ms, 3),
        "p90_ms": round(p90_ms, 3),
        "threshold_ms": _PACK_LATENCY_MS,
        "ok": bool(latency_ok),
    }
    result["ok"] = bool(result["target_met"] and latency_ok)
    return result


def run(turns: int, budget_chars: int, seed: int, facts_count: int) -> dict:
    extract_metrics = bench_extract()
    ledger_metrics = bench_ledger()
    store_metrics = bench_store(facts_count)
    packer_metrics = bench_packer(turns, budget_chars, seed)
    checks = {
        "extract_has_kinds": len(extract_metrics["kinds"]) >= 4,
        "ledger_ok": bool(ledger_metrics["ok"]),
        "store_ok": bool(store_metrics["ok"]),
        "packer_target_met": bool(packer_metrics["ok"]),
    }
    return {
        "ok": all(checks.values()),
        "checks": checks,
        "params": {
            "turns": turns,
            "budget_chars": budget_chars,
            "seed": seed,
            "facts": facts_count,
        },
        "extract": extract_metrics,
        "ledger": ledger_metrics,
        "store": store_metrics,
        "packer": packer_metrics,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="DAH 上下文层基准（输出 JSON 指标）")
    parser.add_argument("--turns", type=int, default=60, help="合成对话轮数（默认 60，约 1.2 万字符）")
    parser.add_argument("--budget-chars", type=int, default=2000, help="打包预算字符数（默认 2000）")
    parser.add_argument("--seed", type=int, default=7, help="随机种子（默认 7，固定即可复现）")
    parser.add_argument("--facts", type=int, default=10000, help="store 基准事实数量（默认 10000）")
    parser.add_argument("--compact", action="store_true", help="输出单行 JSON")
    args = parser.parse_args(argv)

    result = run(args.turns, args.budget_chars, args.seed, args.facts)
    payload = json.dumps(result, ensure_ascii=False, indent=None if args.compact else 2)
    try:
        sys.stdout.reconfigure(encoding="utf-8")  # Windows 控制台默认 GBK，强制 UTF-8
    except (AttributeError, ValueError):
        pass
    print(payload)
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
