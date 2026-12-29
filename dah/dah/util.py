"""通用工具：时间/ID/JSON/原子写入/计时/token 估算/文本规范化。

本模块 OWNED BY Lead：其它模块只能调用，不要改签名。
所有函数要求确定性（除 now_iso / short_id 的随机后缀外）。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import time
import unicodedata
from pathlib import Path
from typing import Any, Iterable

_ISO_FMT = "%Y-%m-%dT%H:%M:%S"


def now_iso() -> str:
    return time.strftime(_ISO_FMT, time.localtime())


_COUNTER = 0


def short_id(prefix: str = "id", length: int = 10) -> str:
    """短 ID：prefix_<hex>；进程内单调计数 + 时间 + pid，避免同纳秒碰撞。"""
    global _COUNTER
    _COUNTER += 1
    raw = f"{prefix}:{time.time_ns()}:{os.getpid()}:{_COUNTER}".encode()
    return f"{prefix}_{hashlib.sha256(raw).hexdigest()[:length]}"


def stable_hash(*parts: Any, length: int = 16) -> str:
    payload = "\x1f".join(str(part) for part in parts)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:length]


def json_dumps(obj: Any, *, indent: int | None = None, ensure_ascii: bool = False) -> str:
    return json.dumps(obj, indent=indent, ensure_ascii=ensure_ascii, default=_json_default)


def _json_default(value: Any) -> Any:
    if hasattr(value, "to_dict"):
        return value.to_dict()
    if hasattr(value, "__dataclass_fields__"):
        from dataclasses import asdict

        return asdict(value)
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, set):
        return sorted(value)
    raise TypeError(f"无法 JSON 序列化: {type(value)!r}")


def write_json(path: str | Path, obj: Any, *, indent: int = 2) -> Path:
    target = Path(path)
    write_text(target, json_dumps(obj, indent=indent) + "\n")
    return target


def read_json(path: str | Path, default: Any = None) -> Any:
    target = Path(path)
    if not target.exists():
        return default
    try:
        return json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def write_text(path: str | Path, text: str) -> Path:
    """原子写入：临时文件 + os.replace（Windows 覆盖原子）。"""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    handle = tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", dir=str(target.parent), delete=False, suffix=".tmp"
    )
    try:
        handle.write(text)
        handle.close()
        os.replace(handle.name, target)
    finally:
        if os.path.exists(handle.name):
            try:
                os.unlink(handle.name)
            except OSError:
                pass
    return target


def read_text(path: str | Path, default: str = "") -> str:
    target = Path(path)
    if not target.exists():
        return default
    try:
        return target.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return default


def ensure_dir(path: str | Path) -> Path:
    target = Path(path)
    target.mkdir(parents=True, exist_ok=True)
    return target


class Timer:
    """毫秒计时上下文：`with Timer() as t: ...; t.ms`。"""

    def __init__(self) -> None:
        self.start = time.perf_counter()
        self.ms = 0

    def __enter__(self) -> "Timer":
        self.start = time.perf_counter()
        return self

    def __exit__(self, *exc: Any) -> None:
        self.ms = int((time.perf_counter() - self.start) * 1000)


def token_estimate(text: str) -> int:
    """粗估 token：CJK 1 字≈1 token，ASCII 4 字符≈1 token。用于预算，不追求精确。"""
    if not text:
        return 0
    cjk = 0
    other = 0
    for char in text:
        if "\u3400" <= char <= "\u9fff" or "\uf900" <= char <= "\ufaff":
            cjk += 1
        else:
            other += 1
    return cjk + max(1, other // 4) if other else cjk


_WS_RE = re.compile(r"[ \t\u3000]+")
_BLANK_RE = re.compile(r"\n{3,}")


def normalize_space(text: str) -> str:
    """规范化空白（保留换行结构）。"""
    text = unicodedata.normalize("NFKC", text or "")
    text = _WS_RE.sub(" ", text)
    text = _BLANK_RE.sub("\n\n", text)
    return text.strip()


def key_value_pairs(text: str) -> list[tuple[str, str]]:
    """抽取 `key=value` / `key: value` 形式的参数（确定性）。"""
    pattern = re.compile(
        r"(?P<key>[A-Za-z_][A-Za-z0-9_ .\-]{0,30}?)\s*(?:=|:)\s*(?P<value>[^\n;；,，]{1,80})"
    )
    pairs: list[tuple[str, str]] = []
    for match in pattern.finditer(text or ""):
        key = normalize_space(match.group("key"))
        value = normalize_space(match.group("value"))
        if key and value and len(key) <= 32:
            pairs.append((key, value))
    return pairs


def unique(items: Iterable[str]) -> list[str]:
    return list(dict.fromkeys(items))


def pretty_path(path: str | Path, root: str | Path | None = None) -> str:
    target = Path(path)
    if root is not None:
        try:
            return str(target.resolve().relative_to(Path(root).resolve())).replace("\\", "/")
        except (ValueError, OSError):
            pass
    return str(target).replace("\\", "/")


def clip(text: str, limit: int = 600, *, marker: str = "…") -> str:
    text = text or ""
    if len(text) <= limit:
        return text
    return text[: max(0, limit - len(marker))] + marker
