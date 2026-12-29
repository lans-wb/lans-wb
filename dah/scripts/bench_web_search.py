#!/usr/bin/env python
"""bench_web_search —— 本地搜索质量基准（基线 vs pro）。

为什么要有这个：搜索「感觉不好」不是可修的问题描述。这里把两套链路放在同一批锚定语料上比：

- **baseline**：现状 —— 把整句自然语言丢给 SearXNG 的默认分类，按引擎返回顺序取前 N 条；
- **pro**：`scripts/web_search_pro.py` —— 查询规划（去停用词/引号短语/中英互补）+ 多分类召回 + 相关性重排。

指标：`hit@3` / `hit@5`（期望域名出现在前 3/5 条）、`MRR`（首个命中的倒数排名）、耗时。
锚点只用「域名包含」判定，避免主观打分。

用法：
    python scripts/bench_web_search.py                 # 全部用例
    python scripts/bench_web_search.py --json          # 机器可读
    python scripts/bench_web_search.py --only rust     # 子串过滤
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from dah import websearch as pro  # noqa: E402  （测的就是发布代码，不是副本）

SEARXNG = "http://127.0.0.1:8888/search"

#: (问题, 可接受的期望域名片段) —— 只要有一条命中就算命中
CASES: list[tuple[str, list[str]]] = [
    ("rust borrow checker lifetime error",
     ["doc.rust-lang.org", "rust-lang.github.io", "stackoverflow.com"]),
    ("python asyncio taskgroup exception handling",
     ["docs.python.org", "stackoverflow.com", "peps.python.org"]),
    ("sqlite wal mode concurrency readers",
     ["sqlite.org", "stackoverflow.com"]),
    ("searxng json api format search.formats",
     ["docs.searxng.org", "github.com/searxng"]),
    ("powershell test-path wildcard recursive",
     ["learn.microsoft.com", "stackoverflow.com"]),
    ("react useEffect cleanup function",
     ["react.dev", "legacy.reactjs.org", "stackoverflow.com"]),
    ("docker compose healthcheck depends_on",
     ["docs.docker.com", "stackoverflow.com"]),
    ("fastapi dependency injection yield",
     ["fastapi.tiangolo.com", "stackoverflow.com"]),
    ("git rebase interactive squash commits",
     ["git-scm.com", "stackoverflow.com"]),
    ("nginx proxy websocket upgrade header",
     ["nginx.org", "stackoverflow.com"]),
    ("mysql composite index leftmost prefix rule",
     ["dev.mysql.com", "stackoverflow.com"]),
    ("zstd python compress stream_reader example",
     ["docs.python.org", "github.com/indygreg", "pypi.org"]),
    # ---- 留出集（held-out）：上面 12 条是调参时看过的，单看它们会自欺 ----
    # 这 12 条**没有参与任何调参**，用来检查前面的改动是真的普遍有效，
    # 还是只把这 12 条记住。锚点同样是「官方文档 or 一手仓库 or 高质量问答」。
    ("typescript generic constraint extends keyof",
     ["typescriptlang.org", "stackoverflow.com"]),
    ("go context cancellation timeout pattern",
     ["go.dev", "pkg.go.dev", "stackoverflow.com"]),
    ("java stream collect groupingby example",
     ["docs.oracle.com", "baeldung.com", "stackoverflow.com"]),
    ("kubernetes readiness probe vs liveness probe",
     ["kubernetes.io", "stackoverflow.com"]),
    ("redis persistence rdb aof difference",
     ["redis.io", "stackoverflow.com"]),
    ("mongodb aggregation unwind array elements",
     ["mongodb.com", "stackoverflow.com"]),
    ("cpp std vector reserve vs resize",
     ["cppreference.com", "stackoverflow.com"]),
    ("webpack code splitting dynamic import",
     ["webpack.js.org", "stackoverflow.com"]),
    ("swift async await task group concurrency",
     ["swift.org", "developer.apple.com", "stackoverflow.com"]),
    ("kotlin coroutines flow collect latest",
     ["kotlinlang.org", "developer.android.com", "stackoverflow.com"]),
    ("grpc deadline propagation timeout context",
     ["grpc.io", "stackoverflow.com"]),
    ("postgresql jsonb index gin operator",
     ["postgresql.org", "stackoverflow.com"]),
]

#: 一手规范/官方参考用例 —— 锚点**只给规范站或官方参考站**，不给 StackOverflow 兜底。
#: 上面那组回答的是「查问题能不能解决」，这组回答的是「查规范能不能查到规范本身」。
#: 少了 StackOverflow 当缓冲，排序里「一手官方文档优先」这条规则才真的被考到；
#: 实测动机：查 ARM ELF 重定位编号时，通用搜索返回的全是无关页面，只有拿得到规范才算过。
SPEC_CASES: list[tuple[str, list[str]]] = [
    ("HTTP/2 RFC 9113 SETTINGS_MAX_CONCURRENT_STREAMS", ["rfc-editor.org"]),
    ("WHATWG URL standard query percent-encode set", ["url.spec.whatwg.org"]),
    ("ECMAScript specification await expression evaluation semantics",
     ["tc39.es", "262.ecma-international.org"]),
    ("Python language reference data model special method lookup", ["docs.python.org"]),
    ("PEP 604 union types X | Y syntax", ["peps.python.org"]),
    ("MDN AbortController signal abort event reference", ["developer.mozilla.org"]),
    ("SQLite file format b-tree page header cell content area", ["sqlite.org"]),
    ("PostgreSQL jsonb containment operator documentation", ["postgresql.org"]),
    ("Android APK Signature Scheme v2 signature block format", ["source.android.com"]),
    ("GNU binutils ld --as-needed command line option", ["sourceware.org"]),
    ("ELF gABI relocation entry r_offset r_info layout",
     ["refspecs.linuxfoundation.org", "sourceware.org"]),
    ("Kubernetes API reference Pod livenessProbe fields", ["kubernetes.io"]),
    ("Zstandard compression format specification frame header",
     ["datatracker.ietf.org", "github.com/facebook/zstd"]),
    ("Java Language Specification sealed classes", ["docs.oracle.com"]),
]


def _host(url: str) -> str:
    try:
        return urllib.parse.urlparse(url).netloc.lower().removeprefix("www.")
    except ValueError:
        return ""


def baseline(question: str, *, limit: int = 10) -> tuple[list[str], float]:
    """现状链路：整句 + 默认分类（不带 categories），按返回顺序。返回完整 URL 列表。"""
    params = urllib.parse.urlencode({"q": question, "format": "json", "limit": limit})
    req = urllib.request.Request(f"{SEARXNG}?{params}",
                                 headers={"User-Agent": "dah-websearch-bench/1.0"})
    started = time.perf_counter()
    with urllib.request.urlopen(req, timeout=25) as resp:  # noqa: S310 - 本机固定地址
        payload = json.loads(resp.read().decode("utf-8", "replace"))
    elapsed = (time.perf_counter() - started) * 1000
    return [str(row.get("url") or "") for row in payload.get("results") or []], elapsed


def score(urls: list[str], anchors: list[str], k: int) -> bool:
    """锚点匹配必须看**完整 URL**，不能只看 host。

    反例（真踩过）：某用例的锚点是 `github.com/indygreg`（域名+路径），
    而旧实现拿 host（`github.com`）去比，`"github.com/indygreg" in "github.com"` 恒为 False，
    于是无论搜得多准这条都判不过 —— 基准偏低不是搜索的问题，是尺子的问题。
    """
    return any(any(anchor in url for anchor in anchors) for url in urls[:k])


def mrr(urls: list[str], anchors: list[str]) -> float:
    for index, url in enumerate(urls, 1):
        if any(anchor in url for anchor in anchors):
            return 1.0 / index
    return 0.0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="本地搜索质量基准")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--only", default="", help="按用例子串过滤")
    parser.add_argument("--spec", action="store_true", help="只跑一手规范用例（严格锚点）")
    parser.add_argument("--verbose", action="store_true", help="逐条打印 top3 域名，便于看输给谁")
    parser.add_argument("--limit", type=int, default=8)
    args = parser.parse_args(argv)

    pool = SPEC_CASES if args.spec else (CASES + SPEC_CASES)
    cases = [c for c in pool if args.only.lower() in c[0].lower()] if args.only else pool
    rows: list[dict[str, object]] = []
    for question, anchors in cases:
        try:
            base_urls, base_ms = baseline(question)
        except Exception as exc:  # noqa: BLE001
            base_urls, base_ms = [], 0.0
            print(f"[warn] baseline 失败：{question}: {exc}", file=sys.stderr)
        started = time.perf_counter()
        try:
            # 必须测「发布路径」：模型真正调到的是 net sub=search → kit/netops.py → search_all
            # （SearXNG + 官方 API 三路融合）。以前这里测的是 search()（只走 SearXNG），
            # 于是 API 侧修好的东西在基准里看不出来，基准也一直在优化错的对象。
            payload = pro.search_all(question, limit=args.limit)
            pro_urls = [str(row["url"]) for row in payload["results"]]
            pro_hosts = [_host(url) for url in pro_urls]
            pro_engines = payload.get("pool_size") or len(payload.get("results") or [])
            api_engines = list(payload.get("api_engines") or [])
        except Exception as exc:  # noqa: BLE001
            pro_urls, pro_hosts, pro_engines, api_engines = [], [], 0, []
            payload = {"variants": [], "errors": [str(exc)]}
        pro_ms = (time.perf_counter() - started) * 1000

        row = {
            "question": question,
            "variants": payload.get("variants"),
            "baseline": {
                "hit@3": score(base_urls, anchors, 3), "hit@5": score(base_urls, anchors, 5),
                "mrr": round(mrr(base_urls, anchors), 3), "ms": round(base_ms),
                "top3": [_host(url) for url in base_urls[:3]], "n": len(base_urls),
            },
            "pro": {
                "hit@3": score(pro_urls, anchors, 3), "hit@5": score(pro_urls, anchors, 5),
                "mrr": round(mrr(pro_urls, anchors), 3), "ms": round(pro_ms),
                "top3": pro_hosts[:3], "pool": pro_engines, "api_engines": api_engines,
            },
        }
        rows.append(row)

    total = len(rows) or 1
    summary = {
        "cases": total,
        "baseline_hit@3": round(100 * sum(r["baseline"]["hit@3"] for r in rows) / total, 1),
        "pro_hit@3": round(100 * sum(r["pro"]["hit@3"] for r in rows) / total, 1),
        "baseline_hit@5": round(100 * sum(r["baseline"]["hit@5"] for r in rows) / total, 1),
        "pro_hit@5": round(100 * sum(r["pro"]["hit@5"] for r in rows) / total, 1),
        "baseline_mrr": round(sum(r["baseline"]["mrr"] for r in rows) / total, 3),
        "pro_mrr": round(sum(r["pro"]["mrr"] for r in rows) / total, 3),
        "baseline_ms_median": round(sorted(r["baseline"]["ms"] for r in rows)[total // 2]),
        "pro_ms_median": round(sorted(r["pro"]["ms"] for r in rows)[total // 2]),
    }

    if args.json:
        print(json.dumps({"summary": summary, "rows": rows}, ensure_ascii=False, indent=2))
        return 0

    print(f"{'问题':44s} {'base@3':>7s} {'pro@3':>6s} {'base@5':>7s} {'pro@5':>6s}")
    for row in rows:
        q = row["question"][:42]
        print(f"{q:44s} {str(row['baseline']['hit@3']):>7s} {str(row['pro']['hit@3']):>6s} "
              f"{str(row['baseline']['hit@5']):>7s} {str(row['pro']['hit@5']):>6s}")
    if args.verbose:
        print()
        print(f"{'':4s} {'问题':38s} {'baseline top3':46s} pro top3")
        for row in rows:
            flag = "OK  " if row["pro"]["hit@3"] else "MISS"
            print(f"{flag} {row['question'][:36]:38s} "
                  f"{','.join(row['baseline']['top3'])[:44]:46s} "
                  f"{','.join(row['pro']['top3'])}")
    print()
    print(f"用例 {summary['cases']} 条")
    print(f"hit@3：baseline {summary['baseline_hit@3']}% → pro {summary['pro_hit@3']}%")
    print(f"hit@5：baseline {summary['baseline_hit@5']}% → pro {summary['pro_hit@5']}%")
    print(f"MRR ：baseline {summary['baseline_mrr']} → pro {summary['pro_mrr']}")
    print(f"耗时中位：baseline {summary['baseline_ms_median']}ms → pro {summary['pro_ms_median']}ms")
    return 0


if __name__ == "__main__":
    sys.exit(main())
