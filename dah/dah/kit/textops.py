"""dah/kit/textops.py — text 家族：文本统计/差异/正则/替换/抽取/行处理/排版/编码/模板/表格。

设计约束（契约 §5.2）：

- **纯内存**：绝不落盘，也不执行任何命令；`replace` 只回结果（落盘归 `file.replace`）；
- 单次输入 ≤ ``safety.MAX_TEXT_CHARS``（400k 字符），超了诚实报错并给分段建议；
- 输入来源统一：``params.text`` / ``params.file`` / ``params.path`` / ``task``；
- 缺参、非法正则、非法编码一律 ``R.fail`` 并给 ``next``，不抛异常、不 print；
- import 期零 I/O（只编译模块级正则与建 SPEC）。
"""

from __future__ import annotations

import base64
import binascii
import codecs
import csv
import html
import io
import json
import re
import textwrap
import unicodedata
import urllib.parse
from collections import Counter
from typing import Any, Callable, Mapping, Sequence

from . import result as R
from . import safety
from .spec import Spec, Sub

__all__ = ["SPEC", "run"]

#: 单次处理字符上限（与 safety 统一口径）
MAX_CHARS = safety.MAX_TEXT_CHARS

#: key 行上限（契约：≤12）
MAX_KEY_LINES = 12

SPEC = Spec(
    name="text",
    subs=(
        Sub("stats", "统计字数/行数/词频/最长行", "text?, file?"),
        Sub("diff", "两份文本的逐行 unified 差异", "text, text2?"),
        Sub("regex", "正则匹配并抽取分组", "text, pattern, flags?"),
        Sub("replace", "正则替换（只回结果不落盘）", "text, pattern, replacement?, count?"),
        Sub("extract", "抽取 URL/邮箱/IP/日期/数字/路径/代码块", "text, kinds?"),
        Sub("lines", "去重/排序/筛选/截取/合并行", "text, op?, pattern?"),
        Sub("wrap", "换行/缩进/去空行/大小写/全半角", "text, op?, width?"),
        Sub("encode", "url/base64/hex/unicode/html/csv 双向转换", "text, format?, direction?"),
        Sub("template", "用 {var}/$var/{{var}} 填充模板", "text, vars?"),
        Sub("table", "CSV/TSV/Markdown 表格互转", "text, to?"),
    ),
    when="文本统计/差异/正则/替换/抽取/行处理/排版/编码/模板/表格转换",
    args="text?, file?, text2?, pattern?, replacement?, op?, format?, vars?, to?",
    example='{"action":"text","params":{"sub":"stats","text":"hello world"}}',
    keywords={
        "正则": 3, "正则表达式": 3, "文本处理": 3, "统计字数": 3, "字数": 3, "行数": 3,
        "去重": 3, "大小写": 3, "文本替换": 3, "替换文本": 3, "抽取": 3, "提取url": 3,
        "提取邮箱": 3, "转义": 3, "编码转换": 3, "unicode转义": 3, "文本差异": 3,
        "diff": 3, "两个文件差异": 3, "模板": 2, "占位符": 2, "排版": 3, "缩进": 3,
        "分列": 3, "对齐": 2, "排序": 2,
    },
    module=__name__,
    cost="fast",
    safety=(),
)


# ---------------------------------------------------------------------------
# 输入解析
# ---------------------------------------------------------------------------
def _text_in(
    task: str,
    params: Mapping[str, Any],
    *,
    key: str = "text",
    path_key: str = "path",
    task_fallback: bool = True,
    label: str = "文本",
) -> tuple[str, str, dict[str, Any]]:
    """按 ``params.text`` → ``params.file``/``path`` → ``task`` 取输入。

    返回 ``(文本, 错误原因, 元信息)``；错误原因非空表示失败。
    """
    value = params.get(key)
    if value is None and key == "text":
        value = params.get("content")
    if isinstance(value, str) and value != "":
        return value, "", {"source": key, "chars": len(value)}
    if value is not None and not isinstance(value, str):
        return "", f"参数 {key} 必须是字符串（收到 {type(value).__name__}）", {}

    raw_path = params.get(path_key) or (params.get("file") if path_key == "path" else "")
    if raw_path:
        path, why = safety.resolve_read(raw_path, params)
        if path is None:
            return "", why, {}
        try:
            text, encoding, truncated = R.read_text(path)
        except OSError as exc:
            return "", f"读文件失败：{exc}", {}
        meta = {
            "source": str(path),
            "chars": len(text),
            "encoding": encoding,
            "truncated": truncated,
        }
        return text, "", meta

    if task_fallback and isinstance(task, str) and task.strip():
        return task, "", {"source": "task", "chars": len(task)}
    return "", f"缺少{label}：params.text / params.file / params.path / task 都没给内容", {}


def _check_size(text: str) -> str:
    """超上限时返回错误原因（空串=通过）。"""
    if len(text) <= MAX_CHARS:
        return ""
    return (
        f"输入 {len(text):,} 字符超过单次上限 {MAX_CHARS:,}；"
        f"请分段处理（如先 sub=lines op=slice:0:{MAX_CHARS // 2}）"
    )


def _load(
    task: str,
    params: Mapping[str, Any],
    *,
    key: str = "text",
    path_key: str = "path",
    label: str = "文本",
) -> tuple[str, dict[str, Any] | None]:
    """取输入 + 校验大小；失败直接返回 (空串, 失败 payload)。"""
    text, why, meta = _text_in(task, params, key=key, path_key=path_key, label=label)
    if why:
        return "", R.fail(why, next_='如 {"sub":"stats","text":"hello world"} 或 {"file":"README.md"}')
    oversize = _check_size(text)
    if oversize:
        return "", R.fail(oversize, next_="用 params.limit 分批处理，或先用 sub=lines op=slice 截取")
    return text, None


def _op_list(params: Mapping[str, Any], default: str) -> list[tuple[str, str]]:
    """解析 ``op``：逗号分隔的流水线，每项可带 ``:参数``。"""
    raw = str(params.get("op") or default or "").strip()
    steps: list[tuple[str, str]] = []
    for chunk in raw.split(","):
        token = chunk.strip()
        if not token:
            continue
        name, _, argument = token.partition(":")
        steps.append((name.strip().lower(), argument.strip()))
    return steps


def _flag_text(params: Mapping[str, Any]) -> str:
    raw = params.get("flags") or params.get("flag") or ""
    if isinstance(raw, (list, tuple)):
        return "".join(str(item) for item in raw)
    return str(raw)


_FLAG_MAP = {
    "i": re.IGNORECASE,
    "m": re.MULTILINE,
    "s": re.DOTALL,
    "x": re.VERBOSE,
    "a": re.ASCII,
    "u": re.UNICODE,
}


def _compile(pattern: str, flags_text: str) -> tuple[re.Pattern[str] | None, str]:
    """编译正则；返回 (pattern, 错误原因)。"""
    if not pattern:
        return None, "缺少 pattern（要匹配的正则）"
    flags = 0
    for char in flags_text:
        if char in _FLAG_MAP:
            flags |= _FLAG_MAP[char]
        elif not char.isspace():
            return None, f"不认识的 flags 字符 {char!r}（可用 i/m/s/x/a/u）"
    try:
        return re.compile(pattern, flags), ""
    except re.error as exc:
        return None, f"正则语法错误：{exc}"


# ---------------------------------------------------------------------------
# stats
# ---------------------------------------------------------------------------
_WORD_RE = re.compile(r"[A-Za-z][A-Za-z'’\-]*")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_SENTENCE_SPLIT = re.compile(r"(?<=[.!?。！？；;])\s*")


def _stats(task: str, params: Mapping[str, Any], budget: int) -> dict[str, Any]:
    text, bad = _load(task, params)
    if bad is not None:
        return bad
    lines = text.splitlines()
    non_blank = [line for line in lines if line.strip()]
    chars = len(text)
    chars_nospace = len(re.sub(r"\s", "", text))
    words = _WORD_RE.findall(text)
    cjk_chars = _CJK_RE.findall(text)
    paragraphs = [part for part in re.split(r"\n\s*\n", text) if part.strip()] if text.strip() else []
    sentences = [part for part in _SENTENCE_SPLIT.split(text) if part.strip()] if text.strip() else []

    counter = Counter(word.lower() for word in words)
    top_words = counter.most_common(8)
    top_cjk = Counter(cjk_chars).most_common(8)

    longest = max(lines, key=len) if lines else ""
    unique_lines = len(set(lines))

    key = [
        f"字符 {R.num(chars, 0)}（非空白 {R.num(chars_nospace, 0)}），行 {R.num(len(lines), 0)}"
        f"（非空 {R.num(len(non_blank), 0)}），段落 {R.num(len(paragraphs), 0)}",
        f"词 {R.num(len(words) + len(cjk_chars), 0)}"
        f"（英文 {R.num(len(words), 0)} + 中文字 {R.num(len(cjk_chars), 0)}，句 {R.num(len(sentences), 0)}）",
        f"唯一行 {R.num(unique_lines, 0)} / 总行 {R.num(len(lines), 0)}",
    ]
    if longest:
        key.append(f"最长行 {R.num(len(longest), 0)} 字符：{R.clip(longest, 80)}")
    if top_words:
        key.append("高频英文词：" + "、".join(f"{word}({count})" for word, count in top_words[:6]))
    if top_cjk:
        key.append("高频汉字（按字统计，无分词器）：" + "、".join(f"{char}({count})" for char, count in top_cjk[:6]))

    # 结论**不做单位混合**：英文词与中文字是两个量纲，加起来的"8 个词"会让混合文本虚高
    # （第 43 轮实测：'hello world / second line here / 第三行' 被报成 8 个词，其实是 5 词 + 3 字）。
    if words and cjk_chars:
        word_text = f"{R.num(len(words), 0)} 英文词 + {R.num(len(cjk_chars), 0)} 中文字"
    elif words:
        word_text = f"{R.num(len(words), 0)} 个词"
    elif cjk_chars:
        word_text = f"{R.num(len(cjk_chars), 0)} 个中文字（无分词器，按字计）"
    else:
        word_text = "无词"
    return R.ok(
        f"文本 {R.num(chars, 0)} 字符 / {R.num(len(lines), 0)} 行 / {word_text}",
        key=key[:MAX_KEY_LINES],
        next_="要看差异用 sub=diff，要抽 URL/邮箱用 sub=extract",
        data={
            "chars": chars,
            "chars_no_space": chars_nospace,
            "lines": len(lines),
            "non_blank_lines": len(non_blank),
            "paragraphs": len(paragraphs),
            "sentences": len(sentences),
            "english_words": len(words),
            "cjk_chars": len(cjk_chars),
            "unique_lines": unique_lines,
            "longest_line": {"chars": len(longest), "preview": R.clip(longest, 200)},
            "top_words": [{"word": word, "count": count} for word, count in top_words],
            "top_cjk": [{"char": char, "count": count} for char, count in top_cjk],
        },
    )


# ---------------------------------------------------------------------------
# diff
# ---------------------------------------------------------------------------
def _diff(task: str, params: Mapping[str, Any], budget: int) -> dict[str, Any]:
    left, why_left, meta_left = _text_in(task, params, key="text", path_key="path", label="左侧文本")
    if why_left:
        return R.fail(why_left, next_='如 {"sub":"diff","text":"a","text2":"b"}')
    right, why_right, meta_right = _text_in(
        task, params, key="text2", path_key="path2", task_fallback=False, label="右侧文本",
    )
    if why_right:
        return R.fail(
            f"缺少右侧文本：{why_right}",
            next_='补 params.text2（或 params.path2 指向另一个文件），如 {"text":"a","text2":"b"}',
        )
    oversize = _check_size(left) or _check_size(right)
    if oversize:
        return R.fail(oversize, next_="先截取到 ≤400k 字符再比较")

    context = max(0, min(20, R.env_int(params, "context", 3, maximum=20)))
    limit = R.env_int(params, "limit", 60, minimum=1, maximum=400)
    import difflib

    left_lines = left.splitlines()
    right_lines = right.splitlines()
    diff_lines = list(
        difflib.unified_diff(left_lines, right_lines, fromfile="left", tofile="right", lineterm="", n=context)
    )
    added = sum(1 for line in diff_lines if line.startswith("+") and not line.startswith("+++"))
    removed = sum(1 for line in diff_lines if line.startswith("-") and not line.startswith("---"))

    if not diff_lines:
        return R.ok(
            f"两份文本一致（都是 {R.num(len(left_lines), 0)} 行）",
            key=[f"左侧来源：{meta_left.get('source', '?')}", f"右侧来源：{meta_right.get('source', '?')}"],
            next_="如只想比对片段，可先 sub=lines 截取",
            data={"same": True, "lines": len(left_lines)},
        )

    shown, omitted = R.truncate_list(diff_lines, limit)
    key = R.block("\n".join(shown), limit=MAX_KEY_LINES, width=110)
    if omitted:
        key.append(f"…另有 {omitted} 行差异未显示（params.limit 调大或看 data.unified）")
    preview = "\n".join(shown)
    return R.ok(
        f"差异：+{R.num(added, 0)} 行 / -{R.num(removed, 0)} 行（共 {R.num(len(diff_lines), 0)} 行 diff）",
        key=key[:MAX_KEY_LINES],
        next_="要只看变化行可用 params.context=0",
        data={
            "same": False,
            "added": added,
            "removed": removed,
            "unified": preview,
            "total_diff_lines": len(diff_lines),
            "truncated": bool(omitted),
        },
    )


# ---------------------------------------------------------------------------
# regex / replace
# ---------------------------------------------------------------------------
def _regex(task: str, params: Mapping[str, Any], budget: int) -> dict[str, Any]:
    text, bad = _load(task, params)
    if bad is not None:
        return bad
    pattern, why = _compile(str(params.get("pattern") or params.get("regex") or ""), _flag_text(params))
    if pattern is None:
        return R.fail(why, next_='如 {"sub":"regex","text":"a1b2","pattern":"\\\\d+"}')
    limit = R.env_int(params, "limit", 50, minimum=1, maximum=500)

    matches: list[dict[str, Any]] = []
    group_names = list(pattern.groupindex) or []
    for match in pattern.finditer(text):
        groups = list(match.groups())
        matches.append({
            "span": [match.start(), match.end()],
            "text": match.group(0),
            "groups": groups,
            "named": {name: match.group(name) for name in group_names if name},
        })
        if len(matches) >= limit:
            break

    shown = matches[:5]
    key = [f"命中 {R.num(len(matches), 0)} 处" + (f"（已截断在 {limit}）" if len(matches) >= limit else "")]
    if group_names:
        key.append("命名分组：" + "、".join(group_names))
    for item in shown:
        line = f"[{item['span'][0]}:{item['span'][1]}] {R.clip(item['text'], 60)}"
        if any(group is not None for group in item["groups"]):
            line += "  → " + " | ".join("" if group is None else str(group) for group in item["groups"])[:80]
        key.append(line)
    if len(matches) > len(shown):
        key.append(f"…另有 {len(matches) - len(shown)} 处（看 data.matches）")
    return R.ok(
        f"正则命中 {R.num(len(matches), 0)} 处" if matches else "正则没有命中",
        key=key[:MAX_KEY_LINES],
        next_="要替换用 sub=replace；要抽取结构化结果用 sub=extract",
        data={
            "count": len(matches),
            "pattern": pattern.pattern,
            "matches": matches,
            "truncated": len(matches) >= limit,
        },
    )


def _replace(task: str, params: Mapping[str, Any], budget: int) -> dict[str, Any]:
    text, bad = _load(task, params)
    if bad is not None:
        return bad
    pattern, why = _compile(str(params.get("pattern") or params.get("regex") or ""), _flag_text(params))
    if pattern is None:
        return R.fail(why, next_='如 {"sub":"replace","text":"a1","pattern":"\\\\d","replacement":"#"}')
    replacement = params.get("replacement")
    replacement = "" if replacement is None else str(replacement)
    count = R.env_int(params, "count", 0, maximum=100_000)
    try:
        if count > 0:
            result, replaced = pattern.subn(replacement, text, count=count)
        else:
            result, replaced = pattern.subn(replacement, text)
    except (re.error, IndexError) as exc:
        return R.fail(f"替换失败：{exc}", next_="检查 replacement 里的分组引用（\\\\1 / \\\\g<name>）")

    shown = R.block(result, limit=MAX_KEY_LINES, width=110)
    return R.ok(
        f"已替换 {R.num(replaced, 0)} 处（只回结果，未写盘）",
        key=shown[:MAX_KEY_LINES],
        next_="需要落盘请用 file.replace（会先备份）；这里不动任何文件",
        data={
            "replaced": replaced,
            "pattern": pattern.pattern,
            "replacement": replacement,
            "result": result,
            "chars": len(result),
            "truncated": len(result.splitlines()) > MAX_KEY_LINES,
        },
    )


# ---------------------------------------------------------------------------
# extract
# ---------------------------------------------------------------------------
_EXTRA_PATTERNS: dict[str, re.Pattern[str]] = {
    "url": re.compile(r"https?://[^\s<>\"'）】\]，。；]+", re.IGNORECASE),
    "email": re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}"),
    "ipv4": re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])"),
    "date": re.compile(r"\b(?:\d{4}[-/]\d{1,2}[-/]\d{1,2}|\d{1,2}[-/]\d{1,2}[-/]\d{4})\b"),
    "number": re.compile(r"(?<![\w.])-?\d+(?:\.\d+)?(?![\w.])"),
    "winpath": re.compile(r"[A-Za-z]:\\(?:[^\\\s\"'<>|*?]+\\)*[^\\\s\"'<>|*?]*"),
    "unixpath": re.compile(r"(?<![\w])/(?:[\w.\-]+/)*[\w.\-]+"),
    "codeblock": re.compile(r"```[^\n]*\n([\s\S]*?)```"),
    "url_path": re.compile(r"(?<![\w:/])/(?:[\w.\-]+/)+[\w.\-]*"),
}
_EXTRACT_DEFAULT = ("url", "email", "ipv4", "date", "number", "codeblock")


def _valid_ipv4(value: str) -> bool:
    parts = value.split(".")
    return len(parts) == 4 and all(part.isdigit() and 0 <= int(part) <= 255 for part in parts)


def _extract(task: str, params: Mapping[str, Any], budget: int) -> dict[str, Any]:
    text, bad = _load(task, params)
    if bad is not None:
        return bad
    raw_kinds = params.get("kinds") or params.get("kind") or ""
    if isinstance(raw_kinds, (list, tuple)):
        kinds = [str(item).strip().lower() for item in raw_kinds if str(item).strip()]
    else:
        kinds = [part.strip().lower() for part in str(raw_kinds).replace(";", ",").split(",") if part.strip()]
    if not kinds:
        kinds = list(_EXTRACT_DEFAULT)
    unknown = [kind for kind in kinds if kind not in _EXTRA_PATTERNS]
    if unknown:
        return R.fail(
            f"不认识的抽取类型：{'、'.join(unknown)}",
            key=[f"可用：{'、'.join(sorted(_EXTRA_PATTERNS))}"],
            next_='如 {"sub":"extract","text":"...","kinds":"url,email"}',
        )

    per_kind = R.env_int(params, "limit", 20, minimum=1, maximum=200)
    found: dict[str, list[str]] = {}
    key: list[str] = []
    # 数字噪声：`2026-11-24` 会被拆出 2026/11/24，URL 里的 `?b=1` 也会被当数字。
    # 做法：先算出 url/date 的字符区间，number 落在这些区间里就跳过（第 43 轮实测的噪声来源）。
    exclusion_spans: list[tuple[int, int]] = []
    if "number" in kinds:
        for kind in ("url", "date"):
            if kind in kinds:
                pattern = _EXTRA_PATTERNS[kind]
                exclusion_spans.extend((match.start(), match.end()) for match in pattern.finditer(text))

    def _in_excluded_span(start: int, end: int) -> bool:
        return any(start >= low and end <= high for low, high in exclusion_spans)

    for kind in kinds:
        pattern = _EXTRA_PATTERNS[kind]
        values: list[str] = []
        seen: set[str] = set()
        for match in pattern.finditer(text):
            value = match.group(1) if kind == "codeblock" and match.groups() else match.group(0)
            value = value.strip()
            if kind == "ipv4" and not _valid_ipv4(value):
                continue
            if kind == "number" and _in_excluded_span(match.start(), match.end()):
                continue  # 属于 URL/日期 的片段，不当独立数字
            if not value or value in seen:
                continue
            seen.add(value)
            values.append(value)
            if len(values) >= per_kind:
                break
        found[kind] = values
        label = f"{kind}×{len(values)}"
        if values:
            label += "：" + "、".join(value if kind == "codeblock" else R.clip(value, 44) for value in values[:3])
        key.append(label)

    total = sum(len(items) for items in found.values())
    # 「N 类」只数**真抽到内容**的类：否则 codeblock×0 也算一类，让人以为抽到了 6 类东西。
    hit_kinds = [kind for kind in kinds if found.get(kind)]
    if total:
        conclusion = f"抽取到 {R.num(total, 0)} 项（{len(hit_kinds)} 类有结果 / 共查 {len(kinds)} 类）"
        if len(hit_kinds) < len(kinds):
            empty = [kind for kind in kinds if not found.get(kind)]
            conclusion += f"；{len(empty)} 类没命中：{'、'.join(empty)}"
    else:
        conclusion = "没有抽取到匹配内容"
    return R.ok(
        conclusion,
        key=key[:MAX_KEY_LINES],
        next_="要自定义规则用 sub=regex；要提取表格数据用 data 家族",
        data={"kinds": kinds, "hit_kinds": hit_kinds, "found": found, "total": total},
    )


# ---------------------------------------------------------------------------
# lines
# ---------------------------------------------------------------------------
def _apply_line_op(
    lines: list[str],
    op: str,
    argument: str,
    params: Mapping[str, Any],
) -> tuple[list[str], str]:
    """执行一个行处理算子；返回 (新行列表, 错误原因)。"""
    if op in {"dedupe", "uniq"}:
        seen: set[str] = set()
        out: list[str] = []
        for line in lines:
            if line in seen:
                continue
            seen.add(line)
            out.append(line)
        return out, ""
    if op in {"dedupe-ci", "uniq-ci"}:
        seen_lower: set[str] = set()
        out = []
        for line in lines:
            folded = line.strip().lower()
            if folded in seen_lower:
                continue
            seen_lower.add(folded)
            out.append(line)
        return out, ""
    if op == "sort":
        return sorted(lines), ""
    if op == "sortr":
        return sorted(lines, reverse=True), ""
    if op == "sortnum":
        def number(line: str) -> float:
            match = re.search(r"-?\d+(?:\.\d+)?", line)
            return float(match.group(0)) if match else float("inf")
        return sorted(lines, key=number), ""
    if op == "sortlen":
        return sorted(lines, key=len), ""
    if op == "reverse":
        return list(reversed(lines)), ""
    if op == "nonblank":
        return [line for line in lines if line.strip()], ""
    if op == "trim":
        return [line.strip() for line in lines], ""
    if op == "count":
        counter = Counter(lines)
        return [f"{count}× {line}" for line, count in counter.most_common()], ""
    if op in {"filter", "grep"}:
        raw = params.get("pattern") or argument
        pattern, why = _compile(str(raw), _flag_text(params))
        if pattern is None:
            return lines, why
        invert = R.env_flag(params, "invert", False)
        return [line for line in lines if bool(pattern.search(line)) != invert], ""
    if op in {"head", "tail", "limit"}:
        default_size = R.env_int(params, "limit", 10, minimum=1, maximum=10**6)
        size = int(argument) if argument.lstrip("-").isdigit() else default_size
        if op == "head":
            return lines[:size], ""
        if op == "tail":
            return lines[-size:], ""
        return lines[:size], ""
    if op in {"slice", "range"}:
        start = R.env_int(params, "start", 0, maximum=10**9)
        size = R.env_int(params, "limit", 20, minimum=1, maximum=10**6)
        if argument:
            bits = argument.split(",")
            if bits[0].strip().lstrip("-").isdigit():
                start = int(bits[0])
            if len(bits) > 1 and bits[1].strip().isdigit():
                size = int(bits[1])
        return lines[max(0, start):max(0, start) + size], ""
    if op in {"join", "merge"}:
        separator = argument if argument else str(params.get("sep") or " ")
        separator = separator.replace("\\n", "\n").replace("\\t", "\t")
        return [separator.join(lines)], ""
    if op in {"number", "index"}:
        start = int(argument) if argument.lstrip("-").isdigit() else 1
        width = len(str(start + len(lines)))
        return [f"{index:>{width}}. {line}" for index, line in enumerate(lines, start=start)], ""
    return lines, f"不认识的行处理算子 {op!r}"


def _lines(task: str, params: Mapping[str, Any], budget: int) -> dict[str, Any]:
    text, bad = _load(task, params)
    if bad is not None:
        return bad
    steps = _op_list(params, "nonblank")
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    applied: list[str] = []
    for op, argument in steps:
        lines, why = _apply_line_op(lines, op, argument, params)
        if why:
            return R.fail(
                why,
                key=["可用算子：dedupe dedupe-ci sort sortr sortnum sortlen reverse nonblank trim "
                     "count filter head tail slice join number"],
                next_='如 {"sub":"lines","op":"dedupe,sort"}',
            )
        applied.append(op)

    total_chars = sum(len(line) for line in lines)
    shown = lines[:MAX_KEY_LINES]
    key = [f"{R.num(index, 0)}. {R.clip(line, 100)}" for index, line in enumerate(shown, start=1)]
    if len(lines) > len(shown):
        key.append(f"…另有 {len(lines) - len(shown)} 行（data.lines 有全部）")
    return R.ok(
        f"处理后 {R.num(len(lines), 0)} 行（算子：{' → '.join(applied)}）",
        key=key[:MAX_KEY_LINES + 1],
        next_="需要写回文件用 file.replace/write（本家族不落盘）",
        data={"ops": applied, "lines": lines, "count": len(lines), "chars": total_chars},
    )


# ---------------------------------------------------------------------------
# wrap
# ---------------------------------------------------------------------------
def _to_fullwidth(text: str) -> str:
    out: list[str] = []
    for char in text:
        code = ord(char)
        if 0x21 <= code <= 0x7E:
            out.append(chr(code + 0xFEE0))
        elif char == " ":
            out.append("\u3000")
        else:
            out.append(char)
    return "".join(out)


def _to_halfwidth(text: str) -> str:
    out: list[str] = []
    for char in text:
        code = ord(char)
        if 0xFF01 <= code <= 0xFF5E:
            out.append(chr(code - 0xFEE0))
        elif code == 0x3000:
            out.append(" ")
        else:
            out.append(char)
    return unicodedata.normalize("NFKC", "".join(out))


def _apply_wrap_op(text: str, op: str, argument: str, params: Mapping[str, Any]) -> tuple[str, str]:
    width = R.env_int(params, "width", 80, minimum=8, maximum=400)
    if argument.isdigit():
        width = int(argument)
    if op in {"width", "fill", "wrap"}:
        if text.strip():
            return textwrap.fill(text, width=width, replace_whitespace=False), ""
        return text, ""
    if op in {"indent"}:
        size = int(argument) if argument.lstrip("-").isdigit() else R.env_int(params, "indent", 4, maximum=20)
        pad = " " * size
        return "\n".join(pad + line if line.strip() else line for line in text.split("\n")), ""
    if op == "dedent":
        return textwrap.dedent(text), ""
    if op == "strip":
        return "\n".join(line.strip() for line in text.split("\n")), ""
    if op in {"noblank", "squeeze"}:
        lines = text.split("\n")
        if op == "noblank":
            return "\n".join(line for line in lines if line.strip()), ""
        out: list[str] = []
        for line in lines:
            if not line.strip() and out and not out[-1].strip():
                continue
            out.append(line)
        return "\n".join(out).strip("\n"), ""
    if op == "upper":
        return text.upper(), ""
    if op == "lower":
        return text.lower(), ""
    if op == "title":
        return text.title(), ""
    if op == "capitalize":
        return text.capitalize(), ""
    if op == "swapcase":
        return text.swapcase(), ""
    if op in {"full", "fullwidth"}:
        return _to_fullwidth(text), ""
    if op in {"half", "halfwidth"}:
        return _to_halfwidth(text), ""
    if op in {"tabs", "tabs2spaces"}:
        size = int(argument) if argument.isdigit() else R.env_int(params, "tab", 4, maximum=16)
        return text.expandtabs(size), ""
    if op in {"trim", "clean"}:
        return text.strip(), ""
    return text, f"不认识的排版算子 {op!r}"


def _wrap(task: str, params: Mapping[str, Any], budget: int) -> dict[str, Any]:
    text, bad = _load(task, params)
    if bad is not None:
        return bad
    steps = _op_list(params, "strip")
    applied: list[str] = []
    for op, argument in steps:
        text, why = _apply_wrap_op(text, op, argument, params)
        if why:
            return R.fail(
                why,
                key=["可用算子：width indent dedent strip noblank squeeze upper lower title capitalize "
                     "swapcase full half tabs trim"],
                next_='如 {"sub":"wrap","op":"upper"} 或 {"op":"width:60"}',
            )
        applied.append(op)
    shown = R.block(text, limit=MAX_KEY_LINES, width=110)
    return R.ok(
        f"排版完成（算子：{' → '.join(applied)}），{R.num(len(text), 0)} 字符 / {R.num(len(text.splitlines()), 0)} 行",
        key=shown[:MAX_KEY_LINES],
        next_="需要落盘用 file.write；本家族只回文本",
        data={"ops": applied, "text": text, "chars": len(text), "truncated": len(text.splitlines()) > MAX_KEY_LINES},
    )


# ---------------------------------------------------------------------------
# encode
# ---------------------------------------------------------------------------
_ENCODE_FORMATS = ("url", "base64", "base64url", "hex", "unicode", "html", "csv", "json")


def _csv_escape(value: str) -> str:
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="")
    writer.writerow([value])
    return buffer.getvalue()


def _csv_unescape(value: str) -> str:
    reader = csv.reader(io.StringIO(value))
    for row in reader:
        if row:
            return row[0]
    return ""


def _encode_one(text: str, fmt: str, direction: str, params: Mapping[str, Any]) -> tuple[str, str]:
    """执行一次编码/解码；返回 (结果, 错误原因)。"""
    if fmt == "url":
        if direction == "decode":
            return urllib.parse.unquote(text), ""
        return urllib.parse.quote(text, safe=str(params.get("safe") or "")), ""
    if fmt in {"base64", "base64url"}:
        if direction == "decode":
            data = text.strip()
            if fmt == "base64url":
                data = data.replace("-", "+").replace("_", "/")
            data += "=" * (-len(data) % 4)
            try:
                raw = base64.b64decode(data, validate=True)
            except (binascii.Error, ValueError) as exc:
                return "", f"不是合法 {'base64url' if fmt == 'base64url' else 'base64'}：{exc}"
            try:
                return raw.decode("utf-8"), ""
            except UnicodeDecodeError:
                return "", "解码结果是二进制（不是 UTF-8 文本），请用 action=decode 的 hex/strings"
        raw = text.encode("utf-8")
        encoded = base64.urlsafe_b64encode(raw) if fmt == "base64url" else base64.b64encode(raw)
        return encoded.decode("ascii"), ""
    if fmt == "hex":
        if direction == "decode":
            cleaned = re.sub(r"[\s:]", "", text)
            try:
                return bytes.fromhex(cleaned).decode("utf-8"), ""
            except (ValueError, UnicodeDecodeError) as exc:
                return "", f"不是合法 hex（或不是 UTF-8 文本）：{exc}"
        return text.encode("utf-8").hex(), ""
    if fmt in {"unicode", "unicode-escape"}:
        if direction == "decode":
            try:
                return codecs.decode(text, "unicode_escape"), ""
            except (UnicodeDecodeError, ValueError) as exc:
                return "", f"不是合法 unicode 转义：{exc}"
        return text.encode("unicode_escape").decode("ascii"), ""
    if fmt in {"html", "html-entity"}:
        if direction == "decode":
            return html.unescape(text), ""
        return html.escape(text, quote=True), ""
    if fmt == "csv":
        if direction == "decode":
            return _csv_unescape(text), ""
        return _csv_escape(text), ""
    if fmt == "json":
        if direction == "decode":
            try:
                return str(json.loads(text)), ""
            except ValueError as exc:
                return "", f"不是合法 JSON 字符串字面量：{exc}"
        return json.dumps(text, ensure_ascii=False), ""
    return "", f"不认识的格式 {fmt!r}"


def _encode(task: str, params: Mapping[str, Any], budget: int) -> dict[str, Any]:
    text, bad = _load(task, params)
    if bad is not None:
        return bad
    fmt = str(params.get("format") or params.get("encoding") or "base64").strip().lower()
    fmt = {"b64": "base64", "urlencode": "url", "urlencode-component": "url", "entities": "html"}.get(fmt, fmt)
    if fmt not in _ENCODE_FORMATS:
        return R.fail(
            f"不认识的格式 {fmt!r}",
            key=[f"可用格式：{'、'.join(_ENCODE_FORMATS)}"],
            next_='如 {"sub":"encode","text":"hi","format":"base64"}',
        )
    direction = str(params.get("direction") or params.get("mode") or "encode").strip().lower()
    if direction not in {"encode", "decode"}:
        return R.fail(f"direction 只能是 encode/decode（收到 {direction!r}）", next_="补 direction=encode 或 decode")
    result, why = _encode_one(text, fmt, direction, params)
    if why:
        return R.fail(why, next_="确认输入确实是该格式；不确定先 action=decode sub=auto 探测")
    shown = R.block(result, limit=MAX_KEY_LINES, width=110)
    return R.ok(
        f"{fmt} {direction} 完成：{R.num(len(result), 0)} 字符",
        key=shown[:MAX_KEY_LINES],
        next_="反向操作用 direction=decode；要把结果写文件用 file.write",
        data={"format": fmt, "direction": direction, "result": result, "chars": len(result)},
    )


# ---------------------------------------------------------------------------
# template
# ---------------------------------------------------------------------------
_TEMPLATE_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}"), "dollar-brace"),
    (re.compile(r"\$([A-Za-z_][A-Za-z0-9_]*)"), "dollar"),
    (re.compile(r"\{\{([A-Za-z_][A-Za-z0-9_]*)\}\}"), "double-brace"),
    (re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}"), "brace"),
)


def _template(task: str, params: Mapping[str, Any], budget: int) -> dict[str, Any]:
    text, why, _meta = _text_in(task, params, key="template", path_key="path", label="模板文本")
    if why:
        text, why, _meta = _text_in(task, params, key="text", path_key="path", label="模板文本")
    if why:
        return R.fail(why, next_='如 {"sub":"template","text":"你好 {name}","vars":{"name":"世界"}}')
    oversize = _check_size(text)
    if oversize:
        return R.fail(oversize, next_="模板过长，先精简或分段渲染")

    raw_vars = params.get("vars") or params.get("values") or params.get("data") or {}
    if not isinstance(raw_vars, Mapping):
        return R.fail(
            f"vars 必须是对象（收到 {type(raw_vars).__name__}）",
            next_='如 "vars":{"name":"世界","n":3}',
        )
    variables = {str(name): ("" if value is None else str(value)) for name, value in raw_vars.items()}

    missing: list[str] = []
    used: list[str] = []
    filled = text
    for pattern, _label in _TEMPLATE_PATTERNS:
        def substitute(match: re.Match[str]) -> str:
            name = match.group(1)
            if name in variables:
                if name not in used:
                    used.append(name)
                return variables[name]
            if name not in missing:
                missing.append(name)
            return match.group(0)

        filled = pattern.sub(substitute, filled)

    key = [f"渲染 {R.num(len(filled), 0)} 字符，用了 {R.num(len(used), 0)} 个变量"]
    if used:
        key.append("已填：" + "、".join(used[:8]))
    if missing:
        key.append("缺变量：" + "、".join(missing[:8]))
    key.extend(R.block(filled, limit=MAX_KEY_LINES - len(key) - 1, width=110))
    if missing:
        return R.fail(
            f"模板缺 {len(missing)} 个变量：{'、'.join(missing[:6])}（占位符已原样保留）",
            key=key[:MAX_KEY_LINES],
            next_=f'把缺的变量补进 params.vars，如 {{"vars":{{"{missing[0]}":"值"}}}}',
            data={"missing": missing, "used": used, "result": filled},
        )
    return R.ok(
        f"模板渲染完成：{R.num(len(used), 0)} 个变量全部填充",
        key=key[:MAX_KEY_LINES],
        next_="要生成报告骨架用 report 家族；要把结果写文件用 file.write",
        data={"used": used, "missing": [], "result": filled},
    )


# ---------------------------------------------------------------------------
# table
# ---------------------------------------------------------------------------
_MD_SEPARATOR = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$")


def _parse_table(text: str, fmt: str) -> tuple[list[str], list[list[str]], str]:
    """解析成 (表头, 行, 错误原因)。"""
    lines = [line for line in text.splitlines() if line.strip()]
    if not lines:
        return [], [], "表格内容为空"
    if fmt == "markdown":
        def cells(line: str) -> list[str]:
            stripped = line.strip()
            if stripped.startswith("|"):
                stripped = stripped[1:]
            if stripped.endswith("|"):
                stripped = stripped[:-1]
            return [cell.strip() for cell in stripped.split("|")]

        header = cells(lines[0])
        body: list[list[str]] = []
        for line in lines[1:]:
            if _MD_SEPARATOR.match(line):
                continue
            row = cells(line)
            if len(row) < len(header):
                row.extend([""] * (len(header) - len(row)))
            body.append(row[:len(header)])
        return header, body, ""
    if fmt == "tsv":
        header = [cell.strip() for cell in lines[0].split("\t")]
        body = [[cell.strip() for cell in line.split("\t")] for line in lines[1:]]
        return header, body, ""
    try:
        reader = csv.reader(io.StringIO(text))
        rows = [row for row in reader if any(cell.strip() for cell in row)]
    except csv.Error as exc:
        return [], [], f"CSV 解析失败：{exc}"
    if not rows:
        return [], [], "表格内容为空"
    return [cell.strip() for cell in rows[0]], [[cell.strip() for cell in row] for row in rows[1:]], ""


def _detect_table_format(text: str) -> str:
    lines = [line for line in text.splitlines() if line.strip()]
    if len(lines) >= 2 and "|" in lines[0] and _MD_SEPARATOR.match(lines[1]):
        return "markdown"
    if lines and "\t" in lines[0]:
        return "tsv"
    return "csv"


def _dump_table(header: Sequence[str], rows: Sequence[Sequence[str]], fmt: str) -> str:
    columns = list(header)
    padded = [list(row) + [""] * (len(columns) - len(row)) for row in rows]
    if fmt == "markdown":
        def safe(cell: str) -> str:
            return str(cell).replace("|", "\\|").replace("\n", "<br>")

        raw_width = [max([len(columns[index])] + [len(str(row[index])) for row in padded]) if padded
                     else len(columns[index]) for index in range(len(columns))]
        lines = ["| " + " | ".join(safe(cell) for cell in columns) + " |"]
        lines.append("| " + " | ".join("-" * max(3, width) for width in raw_width) + " |")
        for row in padded:
            lines.append("| " + " | ".join(safe(cell) for cell in row) + " |")
        return "\n".join(lines)
    if fmt == "tsv":
        return "\n".join(["\t".join(columns)] + ["\t".join(row) for row in padded])
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(columns)
    writer.writerows(padded)
    return buffer.getvalue().rstrip("\n")


def _table(task: str, params: Mapping[str, Any], budget: int) -> dict[str, Any]:
    text, bad = _load(task, params)
    if bad is not None:
        return bad
    from_fmt = str(params.get("from") or "").strip().lower() or _detect_table_format(text)
    to_fmt = str(params.get("to") or "markdown").strip().lower()
    aliases = {"md": "markdown", "csv": "csv", "tsv": "tsv", "tab": "tsv"}
    from_fmt = aliases.get(from_fmt, from_fmt)
    to_fmt = aliases.get(to_fmt, to_fmt)
    if from_fmt not in {"csv", "tsv", "markdown"}:
        return R.fail(f"不认识的源格式 {from_fmt!r}", key=["可用：csv、tsv、markdown"],
                      next_='如 {"sub":"table","text":"a,b\\n1,2","to":"markdown"}')
    if to_fmt not in {"csv", "tsv", "markdown"}:
        return R.fail(f"不认识的目标格式 {to_fmt!r}", key=["可用：csv、tsv、markdown"],
                      next_='如 {"to":"csv"} 或 {"to":"markdown"}')

    header, rows, why = _parse_table(text, from_fmt)
    if why:
        return R.fail(why, next_='确认分隔符：CSV 用逗号、TSV 用制表符、Markdown 用 | ；也可显式传 from')
    if not header:
        return R.fail("表格没有表头", next_="第一行必须是表头")
    if to_fmt == from_fmt:
        return R.ok(
            f"无需转换：本来就是 {from_fmt}（{len(header)} 列 × {len(rows)} 行）",
            key=R.table(header, rows[:6], max_rows=6),
            data={"format": from_fmt, "header": header, "rows": rows},
        )
    converted = _dump_table(header, rows, to_fmt)
    # 正文必须给**转换后的文本正文**，不能只给固定宽度预览：
    # 预览会把 csv / tsv 渲染成一模一样的对齐网格（分隔符看不见），
    # 于是模型拿到「结论说转成 csv 了」却没法复制出真正的 CSV —— 实测踩过。
    sep = {"csv": "逗号", "tsv": "制表符 \\t", "markdown": "竖线 |"}.get(to_fmt, to_fmt)
    preview = R.block(converted, limit=max(3, MAX_KEY_LINES - 2), width=120)
    return R.ok(
        f"{from_fmt} → {to_fmt}：{R.num(len(header), 0)} 列 × {R.num(len(rows), 0)} 行",
        key=preview + [f"分隔符：{sep}（共 {len(converted)} 字符）"],
        next_="要落盘用 file.write；要按字段过滤/聚合用 data 家族的 query",
        data={"from": from_fmt, "to": to_fmt, "header": header, "rows": rows, "text": converted},
    )


# ---------------------------------------------------------------------------
# 分发
# ---------------------------------------------------------------------------
_SUB: dict[str, Callable[[str, Mapping[str, Any], int], dict[str, Any]]] = {
    "stats": _stats,
    "diff": _diff,
    "regex": _regex,
    "replace": _replace,
    "extract": _extract,
    "lines": _lines,
    "wrap": _wrap,
    "encode": _encode,
    "template": _template,
    "table": _table,
}


def run(sub: str, task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    """执行 text 家族子命令。"""
    handler = _SUB.get(str(sub or "").strip().lower())
    if handler is None:
        return R.fail(
            f"text 不支持子命令 {sub!r}",
            key=[f"可用：{'、'.join(_SUB)}"],
            next_="用 dah_help query=text 看子命令说明",
        )
    return handler(task, params or {}, int(budget or 0))
