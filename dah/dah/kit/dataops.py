"""dah/kit/dataops.py — 结构化数据家族：JSON / CSV / YAML / TOML / SQLite / 转换 / Schema / 校验 / 查询。

定位：模型最常做、最容易出错的一类工作——"把这个 JSON 取出来""这个 CSV 统计一下"
"这两个格式转一下"。全部确定性完成，不猜、不编、不靠 LLM。

依赖策略：JSON/CSV/TOML/SQLite 全用 stdlib（tomllib 需 3.11+）；YAML 用**内置子集**解析
（映射/序列/标量/引号/注释/缩进；不支持锚点/多文档/复杂流式，遇到就诚实报边界），
装了 PyYAML 时自动用它（更完整）。
"""

from __future__ import annotations

import base64
import csv
import datetime as dt
import io
import json
import re
import sqlite3
import tomllib
from pathlib import Path
from typing import Any

from . import optdep
from . import nlintake
from . import result as R
from . import safety
from .spec import Spec, Sub

#: 单次处理字符上限
MAX_CHARS = 400_000

#: sqlite 返回行上限
MAX_ROWS = 200

SPEC = Spec(
    name="data",
    subs=(
        Sub("json", "解析/查询/格式化/校验 JSON（内置 jsonpath 子集）", "text?, file?, path?, indent?"),
        Sub("csv", "读取/过滤/排序/聚合/写出 CSV", "text?, file?, where?, select?, order?, limit?, out?"),
        Sub("yaml", "解析/生成 YAML（内置子集）", "text?, file?, out?"),
        Sub("toml", "解析/生成 TOML（读用 tomllib）", "text?, file?, out?"),
        Sub("sqlite", "SQLite 只读查询（库须在允许根内）", "db?, sql, limit?"),
        Sub("convert", "结构化格式互转（json/csv/yaml/toml；不传 from 时自动识别并说明依据）", "text?, file?, from?, to?, out?"),
        Sub("schema", "推断数据结构与字段类型", "text?, file?, rows?"),
        Sub("validate", "校验格式（json/yaml/toml/csv，报行列）", "text?, file?, kind?"),
        Sub("query", "对行数据做 where/select/order/limit/group", "rows?, text?, where?, select?, order?, limit?, group?"),
    ),
    when="JSON/CSV/YAML/TOML/SQLite 解析、转换、统计、校验",
    args="sub?, text?, file?, jsonpath?, sql?, where?, select?, limit?, from?, to?, out?",
    example='{"action":"data","params":{"sub":"json","text":"{\\"a\\":1}","path":"$.a"}}',
    keywords={
        "有多少行": 3,
        "多少行": 3,
        "统计": 1,
        "汇总": 1,
        "分组": 2,
        "求平均": 2,
        "去重后": 2,
        "json": 3, "csv": 3, "yaml": 3, "toml": 3, "解析json": 3, "json路径": 3,
        "jsonpath": 3, "查询语句": 3, "sql": 3, "sqlite": 3, "建表": 3, "字段类型": 3,
        "数据结构": 3, "格式校验": 3, "数据清洗": 3, "csv转json": 3, "json转csv": 3,
        "聚合分组": 3, "透视表": 3, "校验json": 3,
    },
    module=__name__,
    cost="fast",
    safety=("fs:read",),
    notes="sqlite 默认只读；YAML 为内置子集（无锚点/多文档）",
)


# ---------------------------------------------------------------------------
# 输入 / 输出
# ---------------------------------------------------------------------------
def _input_text(params: dict[str, Any], task: str = "", *, allow_path: bool = True) -> tuple[str, str]:
    """取输入文本：params.text → params.file（allow_path 时也认 path）→ task。

    `allow_path=False` 只给 `json` 用：那里的 `path` 是 **JSONPath**（`$.a.b`），不是文件路径，
    否则「只传 path="$.a"」会被当成文件去读（code-ops 报的歧义，v1.0 修）。
    """
    for name in ("text", "content", "data_text"):
        value = params.get(name)
        if isinstance(value, str) and value.strip():
            return value, ""
    raw_file = params.get("file") or (params.get("path") if allow_path else "")
    if raw_file:
        target, why = safety.resolve_read(raw_file, params)
        if target is None:
            return "", why
        text, _encoding, cut = R.read_text(target)
        if cut:
            text += "\n…（文件过大已截断）"
        return text, ""
    text = nlintake.json_text_or_task(params, task).strip()
    if text:
        return text, ""
    return "", "缺少输入：params.text / params.file / params.path / task 都没给内容"


def _resolve_data(value: Any) -> tuple[Any, str]:
    """把「可能是 JSON 字符串」的值解析成对象；不是 JSON 就原样返回。"""
    if isinstance(value, (dict, list)):
        return value, ""
    text = str(value or "").strip()
    if not text:
        return None, "空输入"
    try:
        return json.loads(text), ""
    except ValueError:
        return text, ""


def _emit(text: str, params: dict[str, Any], *, summary: str, key: list[str], data: dict[str, Any]) -> dict[str, Any]:
    """按需落盘 + 返回。"""
    out = str(params.get("out") or "").strip()
    if not out:
        return R.ok(summary, key=key, data={**data, "content": text})
    target, why = safety.resolve_write(out, params)
    if target is None:
        return R.fail(why, next_="给允许根内的 out，或不传 out 直接拿内容")
    target.write_text(text, encoding="utf-8")
    return R.ok(f"{summary}，已写入 {R.rel(target)}", key=key + [f"文件：{target}"],
                data={**data, "out": str(target), "bytes": len(text.encode("utf-8"))})


# ---------------------------------------------------------------------------
# YAML 子集
# ---------------------------------------------------------------------------
def _yaml_scalar(text: str) -> Any:
    raw = text.strip()
    if not raw:
        return None
    if raw in ("null", "~", "Null", "NULL"):
        return None
    if raw.lower() in ("true", "yes", "on"):
        return True
    if raw.lower() in ("false", "no", "off"):
        return False
    if (raw.startswith('"') and raw.endswith('"')) or (raw.startswith("'") and raw.endswith("'")):
        return raw[1:-1]
    if raw.startswith("[") and raw.endswith("]"):
        inner = raw[1:-1].strip()
        if not inner:
            return []
        return [_yaml_scalar(part) for part in _split_inline(inner)]
    if raw.startswith("{") and raw.endswith("}"):
        inner = raw[1:-1].strip()
        if not inner:
            return {}
        result: dict[str, Any] = {}
        for part in _split_inline(inner):
            key, _, value = part.partition(":")
            result[str(_yaml_scalar(key.strip()))] = _yaml_scalar(value)
        return result
    try:
        return int(raw)
    except ValueError:
        pass
    try:
        return float(raw)
    except ValueError:
        return raw


def _split_inline(text: str) -> list[str]:
    """按逗号切分（跳过引号内的逗号）。"""
    parts: list[str] = []
    buffer = ""
    quote = ""
    for char in text:
        if quote:
            buffer += char
            if char == quote:
                quote = ""
            continue
        if char in "\"'":
            quote = char
            buffer += char
            continue
        if char == ",":
            parts.append(buffer)
            buffer = ""
            continue
        buffer += char
    if buffer.strip():
        parts.append(buffer)
    return parts


def _strip_comment(line: str) -> str:
    quote = ""
    for index, char in enumerate(line):
        if quote:
            if char == quote:
                quote = ""
            continue
        if char in "\"'":
            quote = char
            continue
        if char == "#" and (index == 0 or line[index - 1].isspace()):
            return line[:index]
    return line


def yaml_load_subset(text: str) -> Any:
    """解析 YAML 子集：映射/序列/标量/注释/缩进嵌套。"""
    lines: list[tuple[int, str]] = []
    for raw in text.replace("\r\n", "\n").split("\n"):
        clean = _strip_comment(raw).rstrip()
        if not clean.strip():
            continue
        if clean.strip() in ("---", "..."):
            continue
        indent = len(clean) - len(clean.lstrip(" "))
        lines.append((indent, clean.strip()))
    if not lines:
        return None

    def parse_block(index: int, indent: int) -> tuple[Any, int]:
        if index >= len(lines):
            return None, index
        if lines[index][1].startswith("- "):
            items: list[Any] = []
            while index < len(lines):
                current_indent, content = lines[index]
                if current_indent < indent or not content.startswith("- "):
                    break
                if current_indent > indent:
                    break
                rest = content[2:].strip()
                if not rest:
                    index += 1
                    value, index = parse_block(index, indent + 2)
                    items.append(value)
                    continue
                if ":" in rest and not rest.startswith(("'", '"', "[", "{")):
                    # 行内映射：- key: value
                    sub_indent = current_indent + 2
                    sub_lines: list[tuple[int, str]] = [(sub_indent, rest)]
                    index += 1
                    while index < len(lines) and lines[index][0] > current_indent:
                        sub_lines.append(lines[index])
                        index += 1
                    value, _ = _parse_lines(sub_lines, 0, sub_indent)
                    items.append(value)
                    continue
                items.append(_yaml_scalar(rest))
                index += 1
            return items, index
        mapping: dict[str, Any] = {}
        while index < len(lines):
            current_indent, content = lines[index]
            if current_indent < indent:
                break
            if current_indent > indent:
                break
            if ":" not in content:
                index += 1
                continue
            raw_key, _, raw_value = content.partition(":")
            key = str(_yaml_scalar(raw_key.strip()))
            raw_value = raw_value.strip()
            index += 1
            if raw_value:
                mapping[key] = _yaml_scalar(raw_value)
            else:
                # 空值：看下一个块是不是更深缩进
                if index < len(lines) and lines[index][0] > current_indent:
                    value, index = parse_block(index, lines[index][0])
                    mapping[key] = value
                elif index < len(lines) and lines[index][0] == current_indent and lines[index][1].startswith("- "):
                    value, index = parse_block(index, current_indent)
                    mapping[key] = value
                else:
                    mapping[key] = None
        return mapping, index

    def _parse_lines(sub: list[tuple[int, str]], start: int, base: int) -> tuple[Any, int]:
        # 复用主解析器：临时替换全局 lines 的方式不优雅，这里直接递归构造
        saved = lines[:]
        try:
            lines[:] = sub
            return parse_block(start, base)
        finally:
            lines[:] = saved

    value, _ = parse_block(0, lines[0][0])
    return value


def yaml_dump_subset(value: Any, indent: int = 0) -> str:
    """生成 YAML（子集）。"""
    pad = "  " * indent
    lines: list[str] = []
    if isinstance(value, dict):
        for key, item in value.items():
            if isinstance(item, (dict, list)):
                lines.append(f"{pad}{key}:")
                lines.append(yaml_dump_subset(item, indent + 1).rstrip("\n"))
            else:
                lines.append(f"{pad}{key}: {_yaml_repr(item)}")
        return "\n".join(lines) + "\n"
    if isinstance(value, list):
        for item in value:
            if isinstance(item, (dict, list)):
                inner = yaml_dump_subset(item, indent + 1).rstrip("\n")
                lines.append(f"{pad}-")
                lines.append(inner)
            else:
                lines.append(f"{pad}- {_yaml_repr(item)}")
        return "\n".join(lines) + "\n"
    return f"{pad}{_yaml_repr(value)}\n"


def _yaml_repr(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    text = str(value)
    if text == "" or any(char in text for char in ":#{}[],&*!|>'\"%@`\n"):
        return json.dumps(text, ensure_ascii=False)
    return text


def _yaml_subset_limits(text: str) -> list[str]:
    """内置 YAML 子集**不支持**的语法（命中就诚实拒绝，不静默给出错结果）。"""
    raw = str(text or "")
    limits: list[str] = []
    if re.search(r"(?m)^\s*(?:-\s+)?[^#\n]*?:\s+[&*][A-Za-z_]", raw) or re.search(r"(?m)^\s*-\s+[&*][A-Za-z_]", raw):
        limits.append("锚点/别名（& / *）")
    if len(re.findall(r"(?m)^---\s*$", raw)) > 1 or re.search(r"(?m)^\.\.\.\s*$", raw):
        limits.append("多文档（--- / ...）")
    if re.search(r"(?m):\s*[|>][-+]?\s*$", raw):
        limits.append("块标量（| / >）")
    if re.search(r"(?m)^\s*<<\s*:", raw):
        limits.append("合并键（<<）")
    return limits


def _yaml_load(text: str) -> tuple[Any, str]:
    """优先用 PyYAML（完整语法），没有则用内置子集。"""
    yaml = optdep.load("yaml")
    if yaml is not None:
        try:
            return yaml.safe_load(text), ""
        except Exception as exc:  # noqa: BLE001 - 解析失败如实返回
            # PyYAML 的原文太底层（"expected a single document in the stream" 之类），
            # 调用方看不出是"语法错"还是"本工具不支持这种写法"。把常见情况翻译成可操作的话。
            detail = str(exc).splitlines()[0] if str(exc) else type(exc).__name__
            lowered = detail.lower()
            if "single document" in lowered or "expected <document start>" in lowered:
                return None, (
                    f"YAML 解析失败：{detail}（本工具只解析**单文档** YAML；"
                    "多文档请拆成多次调用，或用 -- 分隔后分别处理）"
                )
            if "could not find expected" in lowered or "mapping values" in lowered:
                return None, f"YAML 语法错误：{detail}（检查缩进/冒号后空格/引号配对）"
            return None, f"YAML 解析失败：{detail}"
    try:
        return yaml_load_subset(text), ""
    except Exception as exc:  # noqa: BLE001
        return None, f"YAML 子集解析失败：{exc}（复杂语法请装 PyYAML）"


# ---------------------------------------------------------------------------
# JSON 路径子集
# ---------------------------------------------------------------------------
def json_path(value: Any, path: str) -> tuple[bool, Any]:
    """jsonpath 子集：$.a.b[0].c / a.b / [0]。"""
    text = str(path or "").strip()
    if not text or text in ("$", "."):
        return True, value
    if text.startswith("$"):
        text = text[1:]
    current = value
    for part in text.replace("[", ".").replace("]", "").split("."):
        part = part.strip()
        if not part:
            continue
        if isinstance(current, dict):
            if part not in current:
                return False, None
            current = current[part]
        elif isinstance(current, list):
            try:
                current = current[int(part)]
            except (ValueError, IndexError):
                return False, None
        else:
            return False, None
    return True, current


# ---------------------------------------------------------------------------
# 子命令
# ---------------------------------------------------------------------------
def _json(task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    text, why = _input_text(params, task, allow_path=False)
    if why:
        return R.fail(why, next_='如 {"sub":"json","text":"{\\"a\\":1}"}')
    if len(text) > MAX_CHARS:
        return R.fail(f"输入过大（{len(text)} > {MAX_CHARS} 字符）", next_="用 file.read 分段处理")
    if not text.lstrip().startswith(("{", "[")):
        return R.fail(
            "输入里没有 JSON 片段（看起来不是 JSON）",
            next_='把 JSON 放进 params.text，或用 params.file / params.path 指向 .json 文件',
            key=[f"输入开头：{R.clip(text.lstrip(), 60)}"],
        )
    try:
        value = json.loads(text)
    except ValueError as exc:
        return R.fail(f"JSON 非法：{exc}", next_="先用 sub=validate 定位行号，再修语法")
    path = str(params.get("path") or params.get("jsonpath") or "").strip()
    if path:
        found, picked = json_path(value, path)
        if not found:
            top = list(value)[:8] if isinstance(value, dict) else f"数组[{len(value)}]"
            return R.fail(f"路径 {path} 不存在", next_="检查字段名/下标", key=[f"顶层可用：{top}"])
        value = picked
    indent = safety.clamp_int(params.get("indent"), 2, minimum=0, maximum=8)
    compact = R.env_flag(params, "compact")
    rendered = json.dumps(value, ensure_ascii=False, indent=None if compact else indent)
    kind = type(value).__name__
    detail = f"{len(rendered)} 字符"
    if isinstance(value, list):
        detail = f"数组 {len(value)} 项，{len(rendered)} 字符"
    elif isinstance(value, dict):
        detail = f"对象 {len(value)} 个字段，{len(rendered)} 字符"
    key = [f"类型：{kind}，{detail}"]
    if path:
        key[0] = f"路径 {path} → {kind}，{detail}"
    key.extend(R.block(rendered, limit=max(3, min(12, budget // 40)), width=175))
    return _emit(rendered, params, summary=f"JSON 解析成功（{kind}）", key=key,
                 data={"type": kind, "value": value})


def _csv_rows(text: str) -> tuple[list[str], list[dict[str, Any]], str]:
    """解析 CSV → (列名, 行对象, 错误)。"""
    try:
        sample = text[:4096]
        dialect = csv.Sniffer().sniff(sample, delimiters=",;\t|")
    except csv.Error:
        dialect = csv.excel
    try:
        reader = csv.reader(io.StringIO(text), dialect)
        rows = list(reader)
    except csv.Error as exc:
        return [], [], f"CSV 解析失败：{exc}"
    if not rows:
        return [], [], "CSV 是空的"
    header = [str(item).strip() for item in rows[0]]
    objects: list[dict[str, Any]] = []
    for row in rows[1:]:
        if not any(str(cell).strip() for cell in row):
            continue
        objects.append({header[index]: (row[index] if index < len(row) else "") for index in range(len(header))})
    return header, objects, ""


def _coerce(value: str) -> Any:
    text = str(value).strip()
    if text == "":
        return ""
    try:
        return int(text)
    except ValueError:
        pass
    try:
        return float(text)
    except ValueError:
        return text


#: 支持的聚合函数（select 里写 `sum(amount)` 这种）
_AGG_FUNCS = ("sum", "avg", "min", "max", "count")


def _split_fields(value: str) -> list[str]:
    """逗号切字段（兼容中文逗号与多余空白）。"""
    return [item.strip() for item in str(value or "").replace("，", ",").split(",") if item.strip()]


def _agg_spec(column: str) -> tuple[str, str] | None:
    """`sum(amount)` → ("sum", "amount")；不是聚合写法返回 None。"""
    text = str(column or "").strip()
    lowered = text.lower()
    for func in _AGG_FUNCS:
        prefix = f"{func}("
        if lowered.startswith(prefix) and text.endswith(")"):
            inner = text[len(prefix):-1].strip()
            if func == "count" and inner in ("", "*"):
                return "count", ""
            if inner:
                return func, inner
    return None


def _aggregate(rows: list[dict[str, Any]], spec: tuple[str, str]) -> Any:
    """对一个聚合规格求值（数字用 float，非数字跳过；count 不需要列）。"""
    func, column = spec
    if func == "count":
        return len(rows)
    numbers: list[float] = []
    for row in rows:
        try:
            numbers.append(float(_coerce(str(row.get(column, "")))))
        except (TypeError, ValueError):
            continue
    if func == "count":
        return len(numbers)
    if not numbers:
        return ""
    if func == "sum":
        total = sum(numbers)
        return int(total) if float(total).is_integer() else round(total, 6)
    if func == "avg":
        avg = sum(numbers) / len(numbers)
        return int(avg) if float(avg).is_integer() else round(avg, 6)
    if func == "min":
        return min(numbers)
    return max(numbers)


def _apply_rows(
    rows: list[dict[str, Any]],
    *,
    where: str = "",
    select: str = "",
    order: str = "",
    limit: int = 0,
    group: str = "",
) -> tuple[list[dict[str, Any]], str]:
    """对行做 where/select/order/limit/group（确定性、无 eval）。

    第 44 轮修的两处**静默错**：
    1. `select` 里写不存在的列（如 `sum(amount)`）曾经把整列填成空串、仍报 ok ——
       用户要"求和"却拿到空白还被告知成功。现在：未知列/未知聚合列一律失败并列出可用列；
    2. `group="dept,name"`（多字段）曾经被当成**单个字段名**去 `row.get()`，取不到 →
       全部行落进 `_group=""` 的一个桶，聚合彻底错。现在支持多字段（用 `|` 连接标签）。
    """
    result = [dict(row) for row in rows]
    if where:
        condition = where
        op = "="
        for candidate in (">=", "<=", "!=", ">", "<", "="):
            if candidate in condition:
                op = candidate
                break
        key, _, raw = condition.partition(op)
        key = key.strip()
        raw = raw.strip().strip("'\"")
        if not key:
            return [], f"where 语法：字段{op}值"
        expected = _coerce(raw)
        if op in (">", "<", ">=", "<="):
            def compare(row: dict[str, Any]) -> bool:
                left = _coerce(str(row.get(key, "")))
                try:
                    left_number = float(left)
                    right_number = float(expected)
                except (TypeError, ValueError):
                    return False
                return {
                    ">": left_number > right_number,
                    "<": left_number < right_number,
                    ">=": left_number >= right_number,
                    "<=": left_number <= right_number,
                }[op]
            result = [row for row in result if compare(row)]
        elif op == "!=":
            result = [row for row in result if str(row.get(key, "")) != str(expected)]
        else:
            result = [row for row in result if str(row.get(key, "")) == str(expected)]

    available: list[str] = []
    for row in rows:
        for key in row:
            if key not in available:
                available.append(key)

    group_fields = _split_fields(group)
    if group_fields:
        unknown = [field for field in group_fields if field not in available]
        if unknown:
            return [], f"group 字段不存在：{'、'.join(unknown)}（可用：{'、'.join(available[:12])}）"
        buckets: dict[str, dict[str, Any]] = {}
        for row in result:
            label = "|".join(str(row.get(field, "")) for field in group_fields)
            bucket = buckets.setdefault(label, {"_group": label, "_count": 0})
            bucket["_count"] = int(bucket["_count"]) + 1
        result = list(buckets.values())
        # 分组后可以把聚合结果一起算出来（报表最常用的组合）
        columns = _split_fields(select)
        for spec_text in columns:
            spec = _agg_spec(spec_text)
            if spec is None:
                continue
            func, column = spec
            name = f"{func}({column})" if column else "count(*)"
            for bucket in result:
                members = [
                    row for row in rows
                    if "|".join(str(row.get(field, "")) for field in group_fields) == bucket["_group"]
                    and (not where or True)
                ]
                bucket[name] = _aggregate(members, spec)

    if order:
        field, _, direction = order.partition(" ")
        field = field.strip()
        reverse = direction.strip().lower() in ("desc", "降序")
        result.sort(key=lambda row: _coerce(str(row.get(field, ""))), reverse=reverse)
    if limit > 0:
        result = result[:limit]
    if select:
        columns = _split_fields(select)
        # 先区分"普通列"与"聚合列"
        plain: list[str] = []
        aggs: list[tuple[str, str, tuple[str, str]]] = []
        for column in columns:
            spec = _agg_spec(column)
            if spec is None:
                plain.append(column)
            else:
                func, field = spec
                name = f"{func}({field})" if field else "count(*)"
                aggs.append((column, name, spec))
        # 普通列必须真实存在（分组后只认 _group/_count/已算出的聚合列）
        known = set(available) | set(result[0].keys() if result else ())
        for column in plain:
            if column not in known:
                return [], (
                    f"select 列不存在：{column!r}（可用：{'、'.join(sorted(known)[:12])}）"
                    "；要聚合写成 sum(字段)/avg(字段)/min/max/count()"
                )
        for column, name, spec in aggs:
            column_name = spec[1]
            if column_name and column_name not in available:
                return [], (
                    f"select 聚合列不存在：{column_name!r}（可用：{'、'.join(available[:12])}）"
                )
        if aggs and not group_fields:
            # 不分组：整表聚合成一行
            aggregated = {
                f"{spec[0]}({spec[1]})" if spec[1] else "count(*)": _aggregate(result, spec)
                for _column, _name, spec in aggs
            }
            result = [aggregated]
        else:
            for column, name, spec in aggs:
                for row in result:
                    if name not in row:
                        row[name] = _aggregate([row], spec)

            def _plain_value(row: dict[str, Any], column: str) -> Any:
                """分组后 `dept` 这种分组字段要从 `_group` 里拆回来，否则整列空白。"""
                if column in row:
                    return row.get(column, "")
                if group_fields and column in group_fields and "_group" in row:
                    parts = str(row.get("_group", "")).split("|")
                    index = group_fields.index(column)
                    return parts[index] if index < len(parts) else ""
                return row.get(column, "")

            result = [
                {
                    **{column: _plain_value(row, column) for column in plain},
                    **{name: row.get(name, "") for _column, name, spec in aggs},
                }
                for row in result
            ]
    return result, ""


def _csv(task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    text, why = _input_text(params, task)
    if why:
        return R.fail(why, next_='如 {"sub":"csv","file":"data.csv","where":"status=ok"}')
    header, rows, parse_error = _csv_rows(text)
    if parse_error:
        return R.fail(parse_error, next_="检查分隔符/引号；或先用 file.read 看前几行")
    limit = safety.clamp_int(params.get("limit"), 20, minimum=1, maximum=MAX_ROWS)
    filtered, filter_error = _apply_rows(
        rows,
        where=str(params.get("where") or ""),
        select=str(params.get("select") or ""),
        order=str(params.get("order") or ""),
        limit=limit,
        group=str(params.get("group") or ""),
    )
    if filter_error:
        return R.fail(filter_error, next_='where 用 字段=值 / 字段>数值；select 用逗号分隔字段')
    columns = list(filtered[0]) if filtered else header
    table = R.table(columns, [[row.get(column, "") for column in columns] for row in filtered],
                    max_rows=min(12, limit), max_col=22)
    out = str(params.get("out") or "").strip()
    if out:
        buffer = io.StringIO()
        writer = csv.DictWriter(buffer, fieldnames=columns, lineterminator="\n")
        writer.writeheader()
        for row in filtered:
            writer.writerow({column: row.get(column, "") for column in columns})
        return _emit(buffer.getvalue(), params, summary=f"CSV 处理完成：{len(filtered)}/{len(rows)} 行",
                     key=table, data={"rows": len(filtered), "total": len(rows)})
    return R.ok(f"CSV 读取 {len(rows)} 行，过滤后 {len(filtered)} 行（{len(header)} 列）", key=table,
                data={"rows": filtered, "total": len(rows), "columns": header})


def _yaml(task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    text, why = _input_text(params, task)
    if why:
        return R.fail(why, next_='如 {"sub":"yaml","text":"a: 1\\nb: [2, 3]"}')
    if not optdep.has("yaml"):
        limits = _yaml_subset_limits(text)
        if limits:
            return R.fail(
                f"内置 YAML 子集不支持：{'、'.join(limits)}",
                next_="装 PyYAML（pip install pyyaml）或改用 JSON",
                key=["内置解析器只支持 map/list/标量/引号/注释/缩进"],
            )
    value, error = _yaml_load(text)
    if error:
        return R.fail(error, next_="检查缩进与冒号；复杂语法可装 PyYAML")
    rendered = yaml_dump_subset(value)
    source = "PyYAML" if optdep.has("yaml") else "内置子集"
    key = [f"解析器：{source}", f"类型：{type(value).__name__}"]
    key.extend(R.block(rendered, limit=max(3, min(10, budget // 45)), width=170))
    return _emit(rendered, params, summary=f"YAML 解析成功（{type(value).__name__}）", key=key, data={"value": value})


def _toml(task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    text, why = _input_text(params, task)
    if why:
        return R.fail(why, next_='如 {"sub":"toml","text":"[server]\\nport = 8080"}')
    try:
        value = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        return R.fail(f"TOML 非法：{exc}", next_="检查表头/引号/类型；只支持标准 TOML 1.0")
    rendered = _toml_dump(value)
    key = [f"{len(value)} 个顶层键", f"{len(rendered)} 字符"]
    key.extend(R.block(rendered, limit=max(3, min(10, budget // 45)), width=170))
    return _emit(rendered, params, summary=f"TOML 解析成功（{len(value)} 个顶层键）", key=key, data={"value": value})


def _toml_dump(value: dict[str, Any], prefix: str = "") -> str:
    """最小 TOML 序列化（标量在前，子表在后）。"""
    scalars: list[str] = []
    tables: list[str] = []
    for key, item in value.items():
        if isinstance(item, dict):
            name = f"{prefix}.{key}" if prefix else str(key)
            tables.append(f"[{name}]\n" + _toml_dump(item, name))
        elif isinstance(item, list) and item and all(isinstance(entry, dict) for entry in item):
            name = f"{prefix}.{key}" if prefix else str(key)
            for entry in item:
                tables.append(f"[[{name}]]\n" + _toml_dump(entry, name))
        elif isinstance(item, bool):
            scalars.append(f"{key} = {'true' if item else 'false'}")
        elif isinstance(item, (int, float)):
            scalars.append(f"{key} = {item}")
        elif isinstance(item, list):
            scalars.append(f"{key} = {json.dumps(item, ensure_ascii=False)}")
        else:
            scalars.append(f"{key} = {json.dumps(str(item), ensure_ascii=False)}")
    text = "\n".join(scalars)
    for table in tables:
        text += ("\n\n" if text else "") + table.rstrip("\n")
    return text + "\n"


def _sqlite(task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    db = str(params.get("db") or params.get("path") or params.get("file") or "").strip()
    sql = str(params.get("sql") or params.get("query") or params.get("text") or task or "").strip()
    if not db:
        return R.fail("sqlite 需要 db（库文件路径）", next_='如 {"sub":"sqlite","db":"data.db","sql":"select 1"}')
    if not sql:
        return R.fail("sqlite 需要 sql", next_='如 {"sub":"sqlite","db":"data.db","sql":"select * from t limit 5"}')
    target, why = safety.resolve_read(db, params)
    if target is None:
        return R.fail(why, next_="库必须存在且在允许根内")
    keyword = sql.lstrip().split(" ", 1)[0].lower()
    if keyword not in ("select", "pragma", "explain", "with"):
        return R.fail("sqlite 只允许只读查询（select/pragma/explain/with）", next_="写入请用 file/data 其它能力，或自行在项目里做")
    limit = safety.clamp_int(params.get("limit"), 50, minimum=1, maximum=MAX_ROWS)
    uri = "file:" + str(target).replace("\\", "/") + "?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=5.0)
        conn.row_factory = sqlite3.Row
    except sqlite3.Error as exc:
        return R.fail(f"打不开库：{exc}", next_="确认路径与权限")
    try:
        cursor = conn.execute(sql)
        rows = cursor.fetchmany(limit + 1)
        columns = [item[0] for item in (cursor.description or [])]
    except sqlite3.Error as exc:
        return R.fail(f"SQL 执行失败：{exc}", next_="先用 select name from sqlite_master 看有哪些表")
    finally:
        conn.close()
    truncated = len(rows) > limit
    shown = rows[:limit]
    table = R.table(columns, [[row[column] for column in columns] for row in shown], max_rows=12, max_col=22)
    extra = "（结果超出上限已截断）" if truncated else ""
    return R.ok(f"SQL 返回 {len(shown)} 行 × {len(columns)} 列{extra}", key=table,
                data={"rows": [dict(row) for row in shown], "columns": columns, "truncated": truncated})


#: 目标格式对"值里可能有非 JSON 原生类型"的容忍策略：统一先归一化，再渲染
def _jsonable(value: Any, path: str = "", notes: dict[str, int] | None = None) -> tuple[Any, dict[str, int]]:
    """把 YAML/TOML 里非 JSON 原生的类型转成可序列化形式，并统计"改了多少东西"。

    为什么必须有这层（第 32 轮实测的两个崩溃）：
    - `date: 2024-01-31` 经 PyYAML 解析成 `datetime.date`，`json.dumps` 直接抛
      `TypeError: Object of type date is not JSON serializable`，整个转换变成「内部异常」；
    - `!!binary` 解析成 `bytes`，同样的崩法。
    这两种写法在真实配置里非常常见（带日期的 YAML），不能靠"用户别这么写"绕过。

    归一化规则（确定性、可解释）：
    - date/time/datetime → ISO 字符串（`2024-01-31`、`10:30:00`、带时区的完整串）
    - bytes/bytearray → base64 文本（会在输出里说明"二进制转 base64"）
    - Decimal / 其它非原生标量 → 字符串
    - set/tuple → list；dict 的非字符串键 → 字符串键
    """
    if notes is None:
        notes = {}
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for key, item in value.items():
            name = key if isinstance(key, str) else str(key)
            if not isinstance(key, str):
                notes["键转字符串"] = notes.get("键转字符串", 0) + 1
            result[name] = _jsonable(item, f"{path}.{name}", notes)[0]
        return result, notes
    if isinstance(value, (list, tuple, set)):
        if not isinstance(value, list):
            notes["集合转数组"] = notes.get("集合转数组", 0) + 1
        return [_jsonable(item, f"{path}[{index}]", notes)[0] for index, item in enumerate(value)], notes
    if isinstance(value, (dt.datetime, dt.date, dt.time)):
        notes["日期时间转 ISO 字符串"] = notes.get("日期时间转 ISO 字符串", 0) + 1
        return value.isoformat(), notes
    if isinstance(value, (bytes, bytearray)):
        notes["二进制转 base64"] = notes.get("二进制转 base64", 0) + 1
        return base64.b64encode(bytes(value)).decode("ascii"), notes
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value, notes
    notes["其它类型转字符串"] = notes.get("其它类型转字符串", 0) + 1
    return str(value), notes


def _detect_format(text: str) -> tuple[str, str]:
    """按**能否解析**猜源格式：返回 (格式, 依据)；猜不出返回 ("", 原因)。

    为什么重写（第 32 轮实测的真 bug）：原来是
        if starts with { or [ → json
        elif starts with [      → toml   ← 永远走不到（被上一支吃掉）
    于是带表头的 TOML（`[server]` 开头）被判成 JSON，直接失败：
        「源不是合法 JSON：Expecting value: line 1 column 2」
    现在改成按解析结果判断，并把**依据**写进结果，让模型知道工具猜了什么。
    """
    stripped = str(text or "").lstrip()
    if not stripped:
        return "", "内容为空"
    # 1) JSON：语法最严格，先试
    if stripped[:1] in ("{", "["):
        try:
            json.loads(stripped)
            return "json", "以 { 或 [ 开头且能被 JSON 解析"
        except ValueError:
            pass
    # 2) TOML：能解析成非空 dict 就算（`[表头]` 与 `k = v` 两种形态都覆盖）
    try:
        parsed = tomllib.loads(stripped)
        if isinstance(parsed, dict) and parsed:
            return "toml", "能被 TOML 解析"
    except Exception:  # noqa: BLE001 - tomllib 抛 TOMLDecodeError，这里只是探测
        pass
    # 3) CSV：首行有分隔符、列数 ≥2、每行列数一致（比 YAML 先试，否则"a,b"会被 YAML 当标量）
    lines = [line for line in stripped.splitlines()[:20] if line.strip()]
    if len(lines) >= 2:
        for delimiter in (",", "\t", ";", "|"):
            counts = {len(csv.reader([line], delimiter=delimiter).__next__()) for line in lines}
            if len(counts) == 1:
                width = counts.pop()
                if width >= 2:
                    return "csv", f"首 {len(lines)} 行的 {delimiter!r} 分列数一致（{width} 列）"
    # 4) YAML：上面的都不成立时再试，且必须解析成 dict/list（否则"a = 1"这种会被当标量）
    value, error = _yaml_load(stripped)
    if not error and isinstance(value, (dict, list)):
        return "yaml", "能被 YAML 解析成对象/数组"
    return "", "认不出格式，请显式传 from（json/csv/yaml/toml）"


def _convert(task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    text, why = _input_text(params, task)
    if why:
        return R.fail(why, next_='如 {"sub":"convert","from":"csv","to":"json","text":"a,b\\n1,2"}')
    source = str(params.get("from") or params.get("source_format") or "").strip().lower()
    target = str(params.get("to") or params.get("target_format") or "").strip().lower()
    if not target:
        return R.fail("convert 需要 to（目标格式）", next_="to 用 json/csv/yaml/toml")
    detected_note = ""
    if not source:
        source, detected_note = _detect_format(text)
        if not source:
            return R.fail(f"猜不出源格式：{detected_note}",
                          next_='显式传 from：{"sub":"convert","from":"yaml","to":"json","text":"..."}')
    value: Any
    if source == "json":
        try:
            value = json.loads(text)
        except ValueError as exc:
            return R.fail(f"源不是合法 JSON：{exc}", next_="检查语法或指定 from")
    elif source == "csv":
        header, rows, error = _csv_rows(text)
        if error:
            return R.fail(error, next_="检查 CSV 分隔符")
        value = rows
    elif source == "yaml":
        value, error = _yaml_load(text)
        if error:
            return R.fail(error, next_="检查缩进")
    elif source == "toml":
        try:
            value = tomllib.loads(text)
        except tomllib.TOMLDecodeError as exc:
            return R.fail(f"源不是合法 TOML：{exc}", next_="检查表头与类型")
    else:
        return R.fail(f"不支持的源格式 {source!r}", next_="from 用 json/csv/yaml/toml")
    # 统一归一化：YAML/TOML 会带 date/bytes 这类非 JSON 原生类型，不处理会在渲染时炸
    value, converted_notes = _jsonable(value)
    if target == "json":
        rendered = json.dumps(value, ensure_ascii=False, indent=2)
    elif target == "yaml":
        rendered = yaml_dump_subset(value)
    elif target == "toml":
        if not isinstance(value, dict):
            return R.fail("TOML 顶层必须是对象", next_="先转成 json 再改结构")
        rendered = _toml_dump(value)
    elif target == "csv":
        rows = value if isinstance(value, list) else [value]
        if not rows or not isinstance(rows[0], dict):
            return R.fail("转 CSV 需要对象数组", next_="输入改成 [{...},{...}]")
        columns = list(rows[0].keys())
        buffer = io.StringIO()
        writer = csv.DictWriter(buffer, fieldnames=columns, lineterminator="\n")
        writer.writeheader()
        for row in rows:
            writer.writerow({column: row.get(column, "") for column in columns})
        rendered = buffer.getvalue()
    else:
        return R.fail(f"不支持的目标格式 {target!r}", next_="to 用 json/csv/yaml/toml")
    key = [f"{source} → {target}", f"{len(rendered)} 字符"]
    if source == "csv":
        # CSV 不带类型：1 读出来是 "1"。不说清的话，模型会以为拿到了数字（静默的类型变化）
        key.append("CSV 无类型信息：数值/布尔按文本保留（要真数值需在下游或源里标明类型）")
    if detected_note:
        key.append(f"源格式按「{detected_note}」判定（拿不准就显式传 from）")
    if converted_notes:
        detail = "、".join(f"{name} {count} 处" for name, count in converted_notes.items())
        key.append(f"类型归一化：{detail}（目标格式装不下这些类型，已换成等价文本）")
    key.extend(R.block(rendered, limit=max(3, min(10, budget // 45)), width=170))
    return _emit(rendered, params, summary=f"已从 {source} 转成 {target}", key=key,
                 data={"from": source, "to": target, "detected": detected_note,
                       "normalized": converted_notes, "value": value})


def _schema(task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    if isinstance(params.get("rows"), list):
        rows = [row for row in params["rows"] if isinstance(row, dict)]
        if not rows:
            return R.fail("rows 里没有对象", next_="rows 传 [{...}]")
        fields = list(rows[0].keys())
        table = R.table(("字段", "类型", "非空", "示例"), [
            (field,
             _type_name(next((row.get(field) for row in rows if row.get(field) not in (None, "")), "")),
             f"{sum(1 for row in rows if row.get(field) not in (None, '') )}/{len(rows)}",
             R.clip(str(next((row.get(field) for row in rows if row.get(field) not in (None, "")), "")), 20))
            for field in fields
        ], max_rows=20, max_col=24)
        return R.ok(f"{len(fields)} 个字段 × {len(rows)} 行", key=table,
                    data={"fields": fields, "rows": len(rows)})
    text, why = _input_text(params, task)
    if why:
        return R.fail(why, next_='如 {"sub":"schema","text":"[{\\"a\\":1}]"}')
    try:
        value = json.loads(text)
    except ValueError as exc:
        return R.fail(f"需要 JSON 输入：{exc}", next_="先用 convert 转成 JSON")
    lines: list[str] = []
    if isinstance(value, list) and value and isinstance(value[0], dict):
        params_rows = {"rows": value}
        return _schema(task, {**params, **params_rows}, budget)
    if isinstance(value, dict):
        for field, item in list(value.items())[:20]:
            lines.append(f"· {field}：{_type_name(item)}")
        return R.ok(f"对象 {len(value)} 个字段", key=lines, data={"fields": list(value)})
    if isinstance(value, list):
        return R.ok(f"数组 {len(value)} 项（元素类型 {_type_name(value[0]) if value else '空'}）",
                    key=[f"· 元素类型：{_type_name(value[0]) if value else '空'}"], data={"length": len(value)})
    return R.ok(f"标量：{_type_name(value)}", key=[f"· 类型：{_type_name(value)}"], data={"type": _type_name(value)})


def _type_name(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, int):
        return "int"
    if isinstance(value, float):
        return "float"
    if isinstance(value, (dict, list)):
        return "object" if isinstance(value, dict) else "array"
    return "string"


def _validate(task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    text, why = _input_text(params, task)
    if why:
        return R.fail(why, next_='如 {"sub":"validate","kind":"json","text":"{\\"a\\":1}"}')
    kind = str(params.get("kind") or params.get("format") or "").strip().lower()
    if not kind:
        stripped = text.lstrip()
        kind = "json" if stripped.startswith(("{", "[")) else "yaml"
    if kind == "json":
        try:
            value = json.loads(text)
        except ValueError as exc:
            line, column = _json_error_position(exc, text)
            # 位置必须**同时进 data**：只写在 key 行里，读 data 的调用方拿不到坐标（第 44 轮修）。
            return R.fail(
                f"JSON 非法：{exc}",
                key=[f"位置：第 {line} 行第 {column} 列"],
                next_="按位置修语法",
                data={"kind": "json", "valid": False, "line": line, "column": column},
            )
        return R.ok(
            f"JSON 合法（{type(value).__name__}，{len(text)} 字符）",
            data={"kind": "json", "valid": True, "type": type(value).__name__, "chars": len(text)},
        )
    if kind == "toml":
        try:
            tomllib.loads(text)
        except tomllib.TOMLDecodeError as exc:
            return R.fail(f"TOML 非法：{exc}", next_="检查表头/引号")
        return R.ok("TOML 合法", data={"kind": "toml"})
    if kind == "yaml":
        if not optdep.has("yaml"):
            limits = _yaml_subset_limits(text)
            if limits:
                return R.fail(
                    f"内置 YAML 子集不支持：{'、'.join(limits)}",
                    next_="装 PyYAML（pip install pyyaml）或改用 JSON",
                )
        value, error = _yaml_load(text)
        if error:
            return R.fail(error, next_="检查缩进（子级比父级多空格）与冒号后空格")
        return R.ok(f"YAML 合法（{type(value).__name__}）", data={"kind": "yaml"})
    if kind == "csv":
        header, rows, error = _csv_rows(text)
        if error:
            return R.fail(error, next_="检查分隔符与引号闭合")
        # 列数校验必须看**原始行**：_csv_rows 会把缺列补空成 dict，用 dict 判断永远相等（死判断）
        raw_rows = list(csv.reader(io.StringIO(text)))
        width = len(raw_rows[0]) if raw_rows else 0
        ragged = [(index, len(row)) for index, row in enumerate(raw_rows[1:], 2) if row and len(row) != width]
        if ragged:
            line, got = ragged[0]
            return R.fail(
                f"CSV 列数不一致：第 {line} 行 {got} 列，表头 {width} 列",
                next_="补齐缺失列或修分隔符（含逗号的字段要用双引号包起来）",
                key=[f"共 {len(ragged)} 行列数不符"],
            )
        return R.ok(f"CSV 合法（{len(rows)} 行 × {len(header)} 列）", data={"kind": "csv", "rows": len(rows)})
    return R.fail(f"不支持的 kind={kind!r}", next_="kind 用 json/yaml/toml/csv")


def _json_error_position(exc: ValueError, text: str) -> tuple[int, int]:
    message = str(exc)
    line = column = 1
    if "line " in message:
        try:
            line = int(message.split("line ")[1].split(" ")[0])
        except (IndexError, ValueError):
            pass
    if "column " in message:
        try:
            column = int(message.split("column ")[1].split(" ")[0])
        except (IndexError, ValueError):
            pass
    return line, column


def _query(task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    rows: list[dict[str, Any]] = []
    if isinstance(params.get("rows"), list):
        rows = [row for row in params["rows"] if isinstance(row, dict)]
    else:
        text, why = _input_text(params, task)
        if why:
            return R.fail(why, next_='如 {"sub":"query","rows":[{"a":1}],"where":"a>=1"}')
        try:
            value = json.loads(text)
        except ValueError as exc:
            return R.fail(f"需要 JSON 数组输入：{exc}", next_="先用 convert 转成 JSON")
        if isinstance(value, dict):
            value = [value]
        rows = [row for row in value if isinstance(row, dict)]
    if not rows:
        return R.fail("没有可查询的行对象", next_="rows 传 [{...}]")
    limit = safety.clamp_int(params.get("limit"), 20, minimum=1, maximum=MAX_ROWS)
    filtered, error = _apply_rows(
        rows,
        where=str(params.get("where") or ""),
        select=str(params.get("select") or ""),
        order=str(params.get("order") or ""),
        limit=limit,
        group=str(params.get("group") or ""),
    )
    if error:
        return R.fail(error, next_='where 用 字段=值 / 字段>数值')
    columns = list(filtered[0]) if filtered else list(rows[0])
    table = R.table(columns, [[row.get(column, "") for column in columns] for row in filtered], max_rows=12, max_col=22)
    if not filtered:
        return R.ok(f"条件过滤后 0 行（原 {len(rows)} 行）", next_="放宽 where 条件", data={"rows": [], "total": len(rows)})
    return R.ok(f"查询结果 {len(filtered)}/{len(rows)} 行", key=table, data={"rows": filtered, "total": len(rows)})


_SUB = {
    "json": _json,
    "csv": _csv,
    "yaml": _yaml,
    "toml": _toml,
    "sqlite": _sqlite,
    "convert": _convert,
    "schema": _schema,
    "validate": _validate,
    "query": _query,
}


def run(sub: str, task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    """data 家族统一入口。"""
    handler = _SUB.get(sub)
    if handler is None:
        return R.fail(f"data 不支持 {sub}", next_="可用 sub：" + " ".join(_SUB))
    return handler(task, params or {}, budget)
