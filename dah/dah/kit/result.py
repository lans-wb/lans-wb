"""DAH Kit 结果助手：payload 构造 + 紧凑文本格式化。

所有家族模块都用这里的构造函数返回结果，保证：

- 形状统一（`ok/conclusion/key/evidence/next/data`），toolgroup 的预算裁剪直接吃；
- 风格统一（一眼能看出结论、关键信息、下一步，不靠形容词）；
- token 友好（表格按显示宽度对齐、行数/列宽有上限、长文本先压缩再进 key）。
"""

from __future__ import annotations

import math
import os
from pathlib import Path
from typing import Any, Iterable, Sequence

# ---------------------------------------------------------------------------
# payload 构造
# ---------------------------------------------------------------------------
def ok(
    conclusion: str,
    *,
    key: Iterable[str] | None = None,
    evidence: Iterable[str] | None = None,
    next_: str = "",
    data: Any = None,
) -> dict[str, Any]:
    """成功结果。"""
    return {
        "ok": True,
        "conclusion": str(conclusion or ""),
        "key": [str(item) for item in (key or []) if str(item).strip()],
        "evidence": [str(item) for item in (evidence or []) if str(item).strip()],
        "next": str(next_ or ""),
        "data": data if data is not None else {},
    }


def fail(
    conclusion: str,
    *,
    next_: str = "",
    key: Iterable[str] | None = None,
    evidence: Iterable[str] | None = None,
    data: Any = None,
) -> dict[str, Any]:
    """诚实失败：说清为什么失败 + 下一步怎么补（绝不假装成功）。"""
    return {
        "ok": False,
        "conclusion": str(conclusion or ""),
        "key": [str(item) for item in (key or []) if str(item).strip()],
        "evidence": [str(item) for item in (evidence or []) if str(item).strip()],
        "next": str(next_ or ""),
        "data": data if data is not None else {},
    }


# ---------------------------------------------------------------------------
# 文本裁剪与转义
# ---------------------------------------------------------------------------
def clip(text: Any, limit: int = 160) -> str:
    """折叠空白并截断（附「…」），用于进 key 的单行摘要。"""
    raw = " ".join(str(text or "").split())
    if len(raw) <= limit:
        return raw
    return raw[: max(1, limit - 1)] + "…"


def one_line(text: Any, limit: int = 120) -> str:
    """把多行文本压成一行（换行变 ⏎），便于塞进 key。"""
    raw = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
    joined = " ⏎ ".join(part for part in raw.split("\n") if part.strip())
    return clip(joined, limit)


def preview(text: Any, limit: int = 200) -> str:
    """可读预览：保留换行轮廓，过长的中间用「…」省略（前后各留一部分）。"""
    raw = str(text or "")
    if len(raw) <= limit:
        return raw
    head = max(1, int(limit * 0.65))
    tail = max(1, limit - head - 3)
    return raw[:head] + " … " + raw[-tail:]


def block(text: Any, limit: int = 12, width: int = 100, *, mark: bool = True) -> list[str]:
    """把多行文本转成若干行 key（限行数、限宽）。

    `mark=True`（默认）时，被行数上限切掉的行会补一行 `…（另有 N 行已省略）`。
    为什么必须补：这一层有 27 个调用点（file 读、网页正文、docx/pdf 提取、报告渲染…），
    早先直接 `lines[:limit]` **静默丢行**，模型会以为"看到的就是全部"——
    2026-11-23 实测 `file sub=read` 一个 200 行文件只显示十几行、零提示。集中在这里修，
    比逐个改 27 个调用点可靠；已经自己报告省略的调用方传 `mark=False` 避免重复。

    负数 `limit` 按 0 处理：早先 `lines[:负数]` 是**从尾部切**（丢掉最后几行却保留前面），
    比"什么都不显示"更误导。
    """
    lines = [line.rstrip() for line in str(text or "").splitlines()]
    lines = [line for line in lines if line.strip()]
    limit = max(0, int(limit))
    dropped = max(0, len(lines) - limit)
    out = [clip(line, width) for line in lines[:limit]]
    if mark and dropped:
        out.append(f"…（另有 {dropped} 行已省略，完整内容见 log 或加大 budget_tokens）")
    return out


# ---------------------------------------------------------------------------
# 数值/尺寸格式化
# ---------------------------------------------------------------------------
def size(num: Any) -> str:
    """字节数 → 人类可读（1.5 MB）。"""
    try:
        value = float(num)
    except (TypeError, ValueError):
        return str(num)
    if value < 0:
        return "-" + size(-value)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} TB"


def num(value: Any, digits: int = 2) -> str:
    """数字格式化：去掉无意义的尾零（3.0 → 3，3.14159 → 3.14）。"""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return str(value)
    if math.isnan(number) or math.isinf(number):
        return str(number)
    text = f"{number:,.{digits}f}"
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text


def pct(part: float, total: float, digits: int = 1) -> str:
    """百分比（total=0 时返回 n/a，不抛 ZeroDivision）。"""
    try:
        if not total:
            return "n/a"
        return f"{part / total * 100:.{digits}f}%"
    except (TypeError, ValueError, ZeroDivisionError):
        return "n/a"


def duration(ms: float) -> str:
    """毫秒 → 紧凑时长（0.3ms / 12ms / 1.2s / 2m3s）。"""
    try:
        value = float(ms)
    except (TypeError, ValueError):
        return str(ms)
    if value < 1:
        return f"{value:.1f}ms"
    if value < 1000:
        return f"{value:.0f}ms"
    seconds = value / 1000
    if seconds < 60:
        return f"{seconds:.1f}s"
    minutes, rest = divmod(int(seconds), 60)
    return f"{minutes}m{rest}s"


def rel(path: Any) -> str:
    """路径显示：能相对当前目录就相对，否则绝对（避免长前缀吃 token）。"""
    try:
        target = Path(str(path))
        try:
            return str(target.resolve().relative_to(Path.cwd().resolve()))
        except (ValueError, OSError):
            return str(target)
    except (TypeError, ValueError):
        return str(path)


def _width(text: str) -> int:
    """显示宽度：CJK/全角算 2 列，其余算 1 列。"""
    width = 0
    for char in text:
        code = ord(char)
        wide = (
            0x1100 <= code <= 0x115F
            or 0x2E80 <= code <= 0xA4CF
            or 0xAC00 <= code <= 0xD7A3
            or 0xF900 <= code <= 0xFAFF
            or 0xFE30 <= code <= 0xFE6F
            or 0xFF00 <= code <= 0xFF60
            or 0xFFE0 <= code <= 0xFFE6
            or 0x1F300 <= code <= 0x1FAFF
        )
        width += 2 if wide else 1
    return width


def _pad(text: str, width: int) -> str:
    """按显示宽度右侧补空格（表格对齐用）。"""
    return text + " " * max(0, width - _width(text))


def _ellipsize(text: str, width: int) -> str:
    """按显示宽度截断，超宽加「…」。"""
    if _width(text) <= width:
        return text
    out: list[str] = []
    used = 0
    for char in text:
        step = 2 if _width(char) == 2 else 1
        if used + step > max(1, width - 1):
            break
        out.append(char)
        used += step
    return "".join(out) + "…"


def table(
    headers: Sequence[str],
    rows: Sequence[Sequence[Any]],
    *,
    max_rows: int = 12,
    max_col: int = 26,
    prefix: str = "",
) -> list[str]:
    """紧凑对齐表格（每行一条 key）。超行截断并注明「还有 N 行」。

    prefix 默认空串：toolgroup 的 `_compose` 会给每条 key 行加「· 」，这里再加一层会出现
    「· · 」双项目符号（v1.0 集成时踩过）。
    """
    if not headers:
        return []
    cols = list(headers)
    body = [[("" if cell is None else str(cell)) for cell in row] for row in rows]
    width = len(cols)
    for row in body:
        if len(row) > width:
            del row[width:]
        elif len(row) < width:
            row.extend([""] * (width - len(row)))
    trimmed = [[_ellipsize(cell, max_col) for cell in row] for row in body[:max_rows]]
    widths = []
    for index, head in enumerate(cols):
        widest = max([_width(_ellipsize(str(head), max_col))] + [_width(row[index]) for row in trimmed])
        widths.append(min(max_col, max(3, widest)))
    lines = [prefix + " | ".join(_pad(_ellipsize(str(head), max_col), widths[i]) for i, head in enumerate(cols))]
    lines.append(prefix + "-+-".join("-" * width_ for width_ in widths))
    for row in trimmed:
        lines.append(prefix + " | ".join(_pad(cell, widths[i]) for i, cell in enumerate(row)))
    if len(body) > max_rows:
        lines.append(prefix + f"…另有 {len(body) - max_rows} 行（加大 limit 或看 log）")
    return lines


def bullets(items: Iterable[Any], *, limit: int = 10, prefix: str = "· ", width: int = 100) -> list[str]:
    """一组短句 → key 行（限条数、限宽）。"""
    out: list[str] = []
    for item in list(items)[:limit]:
        text = clip(item, width)
        if text:
            out.append(prefix + text)
    return out


def counter(items: Iterable[Any], *, limit: int = 6) -> str:
    """计数摘要：「a×3, b×2」。"""
    counts: dict[str, int] = {}
    for item in items:
        key = str(item)
        counts[key] = counts.get(key, 0) + 1
    ordered = sorted(counts.items(), key=lambda pair: (-pair[1], pair[0]))[:limit]
    return ", ".join(f"{key}×{value}" for key, value in ordered)


def tree(paths: Sequence[str], *, limit: int = 20) -> list[str]:
    """路径列表 → 树状缩进行（只做视觉折叠，不做真实递归）。"""
    lines: list[str] = []
    for raw in list(paths)[:limit]:
        text = str(raw).replace("\\", "/")
        depth = text.count("/")
        lines.append("  " * depth + "· " + text.rsplit("/", 1)[-1] if depth else "· " + text)
    if len(paths) > limit:
        lines.append(f"…另有 {len(paths) - limit} 项")
    return lines


def now_stamp() -> str:
    """本地时间戳（供报告/store 使用，统一格式）。"""
    import datetime as _dt

    return _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def env_flag(params: dict[str, Any], name: str, default: bool = False) -> bool:
    """宽松布尔参数解析（true/1/yes/on/是）。"""
    value = (params or {}).get(name, default)
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    return str(value).strip().lower() in {"1", "true", "yes", "on", "y", "是", "开"}


def env_int(params: dict[str, Any], name: str, default: int, *, minimum: int = 0, maximum: int = 10**9) -> int:
    """宽松整数参数解析 + 夹取（模型常传字符串/浮点）。"""
    raw = (params or {}).get(name, default)
    try:
        value = int(float(str(raw).strip()))
    except (TypeError, ValueError):
        value = default
    return max(minimum, min(maximum, value))


def env_text(params: dict[str, Any], *names: str, default: str = "") -> str:
    """按顺序取第一个非空文本参数（兼容 sub/text/path 多种叫法）。"""
    for name in names:
        raw = (params or {}).get(name)
        if raw is None:
            continue
        text = str(raw)
        if text.strip():
            return text
    return default


def truncate_list(items: Sequence[Any], limit: int) -> tuple[list[Any], int]:
    """返回 (前 limit 项, 被省略的数量)。"""
    limit = max(0, int(limit))
    if len(items) <= limit:
        return list(items), 0
    return list(items[:limit]), len(items) - limit


def path_hint(path: Path | str) -> str:
    """路径的展示串（相对化 + 大小写友好）。"""
    return rel(path)


def is_binary(data: bytes, sample: int = 4096) -> bool:
    """粗略判断二进制：NUL 字节或不可打印比例过高。"""
    if not data:
        return False
    chunk = data[:sample]
    if b"\x00" in chunk:
        return True
    printable = sum(1 for byte in chunk if byte in (9, 10, 13) or 32 <= byte < 127 or byte >= 128)
    return printable / len(chunk) < 0.75


def sniff_encoding(data: bytes) -> str:
    """猜文本编码（BOM 优先，其次 UTF-8 严格校验，最后 GBK）。"""
    if data.startswith(b"\xef\xbb\xbf"):
        return "utf-8-sig"
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return "utf-16"
    try:
        data.decode("utf-8")
        return "utf-8"
    except UnicodeDecodeError:
        pass
    try:
        data.decode("gbk")
        return "gbk"
    except UnicodeDecodeError:
        return "latin-1"


def read_text(path: Path, *, limit_bytes: int = 8 << 20) -> tuple[str, str, bool]:
    """读文本文件：自动编码 + 截断保护。返回 (文本, 编码, 是否截断)。"""
    raw = Path(path).read_bytes()
    truncated = len(raw) > limit_bytes
    if truncated:
        raw = raw[:limit_bytes]
    encoding = sniff_encoding(raw)
    try:
        text = raw.decode(encoding, errors="replace")
    except (LookupError, UnicodeDecodeError):
        text = raw.decode("utf-8", errors="replace")
        encoding = "utf-8(replace)"
    if text.startswith("\ufeff"):
        text = text[1:]
    return text, encoding, truncated


def display_path(path: Any) -> str:
    """文件路径展示（兼容 os.sep 差异）。"""
    try:
        return os.fspath(path)
    except TypeError:
        return str(path)
