"""搜索结果的磁盘缓存（TTL + 空结果短 TTL）。

为什么必须有：Bing 会限流——密集探测后同一查询第 3 次直接返回 0 结果
（2026-11-21 实测，`unresponsive_engines` 里出现 bing）。缓存把重复查询的
延迟从秒级压到毫秒级，同时显著降低被上游限流的概率。

环境变量：
- `DAH_SEARCH_TTL`      正常结果 TTL（秒，默认 3600）
- `DAH_SEARCH_EMPTY_TTL` 空结果 TTL（秒，默认 60；要短，否则上游恢复后还在吃空缓存）
- `DAH_SEARCH_CACHE=0`  彻底关闭缓存（基准测量用）
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path
from typing import Any

CACHE_TTL_S = float(os.getenv("DAH_SEARCH_TTL", "3600"))
EMPTY_TTL_S = float(os.getenv("DAH_SEARCH_EMPTY_TTL", "60"))
DISABLED = os.getenv("DAH_SEARCH_CACHE", "1") == "0"

_DIR: Path | None = None


def cache_dir() -> Path:
    """缓存目录（默认 `DATA_DIR/websearch_cache`，取不到 DATA_DIR 时退化到系统临时目录）。"""
    global _DIR
    if _DIR is not None:
        return _DIR
    try:
        from .. import paths

        base = Path(paths.DATA_DIR)
    except Exception:  # noqa: BLE001 - 独立脚本运行时没有包上下文
        import tempfile

        base = Path(tempfile.gettempdir()) / "dah"
    target = base / "websearch_cache"
    target.mkdir(parents=True, exist_ok=True)
    _DIR = target
    return target


def key_of(*parts: str) -> str:
    raw = "\x00".join(str(p) for p in parts)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def read(key: str) -> list[dict[str, Any]] | None:
    """命中且未过期返回行列表（可能是空列表），否则 None。"""
    if DISABLED:
        return None
    path = cache_dir() / f"{key}.json"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if time.time() > float(payload.get("expire", 0)):
        return None
    rows = payload.get("rows")
    return rows if isinstance(rows, list) else None


def write(key: str, rows: list[dict[str, Any]]) -> None:
    if DISABLED:
        return
    ttl = CACHE_TTL_S if rows else EMPTY_TTL_S
    payload = {"expire": time.time() + ttl, "rows": rows}
    try:
        (cache_dir() / f"{key}.json").write_text(
            json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass


def stats() -> dict[str, Any]:
    """缓存体检：条目数 / 总量 / 未过期数。"""
    target = cache_dir()
    total = 0
    alive = 0
    size = 0
    now = time.time()
    for path in target.glob("*.json"):
        total += 1
        try:
            size += path.stat().st_size
            payload = json.loads(path.read_text(encoding="utf-8"))
            if now <= float(payload.get("expire", 0)):
                alive += 1
        except (OSError, ValueError):
            continue
    return {"dir": str(target), "entries": total, "alive": alive, "bytes": size,
            "ttl_s": CACHE_TTL_S, "empty_ttl_s": EMPTY_TTL_S, "disabled": DISABLED}
