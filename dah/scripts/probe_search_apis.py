"""探测本机哪些搜索 API 可用（并发、单源超时、打印状态与耗时）。

用途：决定 `dah/search/apis.py` 里哪些引擎值得实装。不是测试，是环境体检。
用法：python scripts/probe_search_apis.py [--timeout 8]
"""

from __future__ import annotations

import argparse
import gzip
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

UA = "DAH/1.0 (local deterministic agent kernel)"

PROBES: dict[str, str] = {
    "stackexchange": "https://api.stackexchange.com/2.3/search/advanced?order=desc&sort=relevance&q=sqlite%20wal&site=stackoverflow&pagesize=3",
    "github_issues": "https://api.github.com/search/issues?q=repo%3Aencode%2Fzstandard+stream_reader&per_page=3",
    "github_repos": "https://api.github.com/search/repositories?q=zstandard&per_page=3",
    "mdn": "https://developer.mozilla.org/api/v1/search?q=fetch%20abort&locale=en-US",
    "npm": "https://registry.npmjs.org/-/v1/search?text=zstd&size=3",
    "crates": "https://crates.io/api/v1/crates?q=zstd&per_page=3",
    "arxiv": "http://export.arxiv.org/api/query?search_query=all:zstd&max_results=3",
    "mslearn": "https://learn.microsoft.com/api/search?search=hyperv&locale=en-us&$top=3",
    "pypi_json": "https://pypi.org/pypi/zstandard/json",
    "dockerhub": "https://hub.docker.com/v2/search/repositories/?query=zstd&page_size=3",
    "wikipedia_api": "https://zh.wikipedia.org/w/api.php?action=query&list=search&srsearch=zstd&format=json",
    "so_direct": "https://stackoverflow.com/search?q=zstd",
}


def _fetch(url: str, timeout: float) -> tuple[int, int, str]:
    req = urllib.request.Request(url, headers={
        "User-Agent": UA,
        "Accept": "application/json, text/xml, */*",
        "Accept-Encoding": "gzip",
    })
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - 探测脚本
            raw = resp.read(400_000)
            if resp.headers.get("Content-Encoding", "").lower() == "gzip":
                raw = gzip.decompress(raw)
            return resp.status, int((time.time() - t0) * 1000), raw[:160].decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, int((time.time() - t0) * 1000), f"HTTPError {exc.reason}"
    except Exception as exc:  # noqa: BLE001
        return 0, int((time.time() - t0) * 1000), f"{type(exc).__name__}: {exc}"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--timeout", type=float, default=8.0)
    args = ap.parse_args()
    ok = 0
    with ThreadPoolExecutor(max_workers=len(PROBES)) as pool:
        futures = {name: pool.submit(_fetch, url, args.timeout) for name, url in PROBES.items()}
        for name, fut in futures.items():
            status, ms, head = fut.result()
            flag = "OK " if status == 200 else "FAIL"
            if status == 200:
                ok += 1
            print(f"{flag} {name:16} {status:>4} {ms:>6}ms  {head[:120]!r}")
    print(f"\nreachable: {ok}/{len(PROBES)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
