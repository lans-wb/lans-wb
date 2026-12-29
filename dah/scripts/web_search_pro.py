#!/usr/bin/env python
"""本地搜索 CLI（薄壳）：真正的实现在 `dah/websearch.py`。

    python scripts/web_search_pro.py "rust borrow checker lifetime error"
    python scripts/web_search_pro.py --json --limit 8 "python asyncio taskgroup exception handling"
    python scripts/web_search_pro.py --plan "怎么在 docker compose 里加 healthcheck"

设计依据与实测数字见 `dah/websearch.py` 顶部文档；基准脚本 `scripts/bench_web_search.py`。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from dah import websearch  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="本地搜索：查询分析 + 保序重排")
    parser.add_argument("question", nargs="+")
    parser.add_argument("--limit", type=int, default=8)
    parser.add_argument("--endpoint", default=websearch.DEFAULT_ENDPOINT)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--plan", action="store_true", help="只打印查询分析（不发请求）")
    args = parser.parse_args(argv)
    question = " ".join(args.question)

    if args.plan:
        print(json.dumps({
            "question": question,
            "terms": websearch.informative(question),
            "variants(实验用,不参与检索)": websearch.plan_queries(question),
        }, ensure_ascii=False, indent=2))
        return 0

    payload = websearch.search(question, limit=args.limit, endpoint=args.endpoint)
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0 if payload["results"] else 1
    print(f"问题：{payload['question']}")
    print(f"引擎：{payload['engines']} · 候选池 {payload['pool_size']} 条")
    for index, row in enumerate(payload["results"], 1):
        print(f"{index}. [{row['score']:.2f}] {row['title']}")
        print(f"   {row['url']}")
        if row["snippet"]:
            print(f"   {row['snippet'][:120]}")
    if payload["errors"]:
        print("错误：", "; ".join(payload["errors"]))
    return 0 if payload["results"] else 1


if __name__ == "__main__":
    sys.exit(main())
