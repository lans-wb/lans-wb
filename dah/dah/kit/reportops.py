"""dah/kit/reportops.py — 报告家族：模板渲染 / 表格 / 报告组装 / README / 变更日志 / 大纲。

这是「输出组装层（非生成式）」：只把结构化信息填进模板/骨架，**不编内容**。
机关在于：模型只提供事实（变量、行、段落），组装由确定性代码完成 → 格式稳定、
不漏项、缺变量直接报错（而不是悄悄留个空）。

边界：纯字符串处理，零网络零 LLM；落盘走 safety.resolve_write（允许根内）。
"""

from __future__ import annotations

import json
import re
from typing import Any

from . import result as R
from . import safety
from .spec import Spec, Sub

#: 模板变量上限（防炸）
MAX_VARS = 500
MAX_CHARS = 200_000

#: 占位符：{var} / ${var} / {{var}}（三种都支持，先匹配双花括号避免误伤）
PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\{\{\s*([A-Za-z_][\w.\-]*)\s*\}\}"),
    re.compile(r"\$\{\s*([A-Za-z_][\w.\-]*)\s*\}"),
    re.compile(r"\{([A-Za-z_][\w.\-]*)\}"),
)

SPEC = Spec(
    name="report",
    subs=(
        Sub("render", "模板渲染（{var}/${var}/{{var}}，缺变量报错）", "template?, vars?, template_path?, out?"),
        Sub("table", "数据转 Markdown/CSV 表格", "rows, columns?, fmt?, out?"),
        Sub("report", "组装结构化报告（标题/摘要/小节/表格/结论）", "title?, sections?, out?"),
        Sub("readme", "生成 README 骨架", "name?, description?, usage?, tree?, out?"),
        Sub("changelog", "生成变更日志（Keep a Changelog 风格）", "entries?, files?, version?, out?"),
        Sub("outline", "生成文档大纲骨架", "text?, headings?, title?, out?"),
    ),
    when="模板渲染/表格生成/报告与 README 组装（非生成式）",
    args="sub?, template?, vars?, rows?, sections?, title?, out?",
    example='{"action":"report","params":{"sub":"render","template":"# {title}\\n{body}","vars":{"title":"日报","body":"全部通过"}}}',
    keywords={
        "生成报告": 3, "写报告": 3, "周报": 3, "报告文档": 3, "渲染模板": 3,
        "填充占位符": 3, "表格生成": 3, "readme": 3, "变更日志": 3, "changelog": 3,
        "大纲": 3, "文档骨架": 3, "输出组装": 3, "组装文本": 3, "日报": 2,
    },
    module=__name__,
    cost="fast",
    notes="只做模板/骨架，不生成内容；缺变量直接失败",
)


# ---------------------------------------------------------------------------
# 变量解析
# ---------------------------------------------------------------------------
def _load_vars(params: dict[str, Any]) -> tuple[dict[str, Any], str]:
    """从 params.vars / params.vars_file / params.data 取变量表。"""
    raw = params.get("vars")
    if isinstance(raw, dict):
        return {str(key): value for key, value in raw.items()}, ""
    if isinstance(raw, str) and raw.strip():
        try:
            loaded = json.loads(raw)
        except ValueError as exc:
            return {}, f"vars 不是合法 JSON：{exc}"
        if isinstance(loaded, dict):
            return {str(key): value for key, value in loaded.items()}, ""
        return {}, "vars JSON 必须是对象"
    data = params.get("data")
    if isinstance(data, dict):
        return {str(key): value for key, value in data.items()}, ""
    path = str(params.get("vars_file") or "").strip()
    if path:
        target, why = safety.resolve_read(path, params)
        if target is None:
            return {}, why
        text, _encoding, _cut = R.read_text(target)
        try:
            loaded = json.loads(text)
        except ValueError as exc:
            return {}, f"vars_file 解析失败：{exc}"
        if not isinstance(loaded, dict):
            return {}, "vars_file 必须是 JSON 对象"
        return {str(key): value for key, value in loaded.items()}, ""
    return {}, ""


def _lookup(name: str, variables: dict[str, Any]) -> tuple[bool, Any]:
    """支持点号取值：user.name / items.0。"""
    if name in variables:
        return True, variables[name]
    current: Any = variables
    for part in name.split("."):
        if isinstance(current, dict) and part in current:
            current = current[part]
            continue
        if isinstance(current, list):
            try:
                current = current[int(part)]
                continue
            except (ValueError, IndexError):
                return False, None
        return False, None
    return True, current


def _stringify(value: Any) -> str:
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return ""
    return str(value)


def _fill(template: str, variables: dict[str, Any], *, strict: bool = True) -> tuple[str, list[str], list[str]]:
    """填充模板：返回 (结果, 缺失变量, 使用过的变量)。"""
    missing: list[str] = []
    used: list[str] = []

    def replace(match: re.Match[str]) -> str:
        name = match.group(1)
        found, value = _lookup(name, variables)
        if not found:
            if name not in missing:
                missing.append(name)
            return match.group(0) if strict else ""
        if name not in used:
            used.append(name)
        return _stringify(value)

    text = str(template)
    for pattern in PATTERNS:
        text = pattern.sub(replace, text)
    return text, missing, used


# ---------------------------------------------------------------------------
# 落盘助手
# ---------------------------------------------------------------------------
def _emit(content: str, params: dict[str, Any], *, summary: str, key: list[str], data: dict[str, Any]) -> dict[str, Any]:
    """按需落盘（params.out），并返回 payload。"""
    out = str(params.get("out") or params.get("path") or "").strip()
    if not out:
        return R.ok(summary, key=key, data=data)
    target, why = safety.resolve_write(out, params)
    if target is None:
        return R.fail(why, next_='给允许根内的 out（如 "out/report.md"），或不传 out 直接拿内容')
    if len(content.encode("utf-8", errors="replace")) > safety.MAX_WRITE_BYTES:
        return R.fail("内容超过 32MB 写入上限", next_="拆分后分批写")
    target.write_text(content, encoding="utf-8")
    return R.ok(
        f"{summary}，已写入 {R.rel(target)}（{R.size(len(content.encode('utf-8')))}）",
        key=key + [f"文件：{target}"],
        data={**data, "out": str(target), "bytes": len(content.encode("utf-8"))},
    )


# ---------------------------------------------------------------------------
# 子命令
# ---------------------------------------------------------------------------
def _render(task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    template = params.get("template") or params.get("text") or params.get("content") or ""
    if not template and params.get("template_path"):
        target, why = safety.resolve_read(params.get("template_path"), params)
        if target is None:
            return R.fail(why, next_='检查 template_path')
        template, _encoding, _cut = R.read_text(target)
    if not str(template or "").strip():
        return R.fail("render 需要 template（或 template_path / text）",
                      next_='如 {"sub":"render","template":"# {title}","vars":{"title":"日报"}}')
    if len(str(template)) > MAX_CHARS:
        return R.fail("模板过大（>200k 字符）", next_="拆模板或改用 file.write")
    variables, why = _load_vars(params)
    if why:
        return R.fail(why, next_='vars 传对象，或 vars_file 传 JSON 文件路径')
    if len(variables) > MAX_VARS:
        return R.fail("变量过多（>500）", next_="拆成多次渲染")
    filled, missing, used = _fill(str(template), variables, strict=not R.env_flag(params, "loose"))
    if missing:
        return R.fail(
            f"模板缺 {len(missing)} 个变量：{'、'.join(missing[:6])}",
            next_="补齐 vars 里这些键（或传 loose=true 允许留空）",
            key=[f"已提供：{'、'.join(list(variables)[:8]) or '（无）'}"],
            data={"missing": missing, "provided": list(variables)},
        )
    unused = [name for name in variables if name not in used]
    key = [f"已填充 {len(used)} 个变量，共 {len(filled)} 字符"]
    if unused:
        key.append(f"未用到：{'、'.join(unused[:6])}")
    key.extend(R.block(filled, limit=max(3, min(10, budget // 60)), width=170))
    return _emit(filled, params, summary=f"模板渲染完成（{len(used)} 个变量）", key=key,
                 data={"chars": len(filled), "used": used, "content": filled})


def _rows(params: dict[str, Any]) -> tuple[list[str], list[list[Any]], str]:
    """规范化表格输入：返回 (列名, 行, 错误)。"""
    raw = params.get("rows")
    if isinstance(raw, str) and raw.strip():
        try:
            raw = json.loads(raw)
        except ValueError as exc:
            return [], [], f"rows 不是合法 JSON：{exc}"
    if raw is None and params.get("data") is not None:
        raw = params.get("data")
    if not isinstance(raw, list) or not raw:
        return [], [], "需要 rows（非空数组，元素是对象或数组）"
    if isinstance(raw[0], dict):
        columns = params.get("columns") or list(raw[0].keys())
        columns = [str(item) for item in columns]
        rows = [[item.get(column, "") for column in columns] for item in raw if isinstance(item, dict)]
        return columns, rows, ""
    if isinstance(raw[0], (list, tuple)):
        columns = params.get("columns") or [f"c{index + 1}" for index in range(len(raw[0]))]
        rows = [list(row) for row in raw if isinstance(row, (list, tuple))]
        return [str(item) for item in columns], rows, ""
    return [], [], "rows 元素必须是对象或数组"


def _md_table(columns: list[str], rows: list[list[Any]], *, align: str = "") -> str:
    def cell(value: Any) -> str:
        text = _stringify(value).replace("|", "\\|").replace("\n", " ")
        return text

    header = "| " + " | ".join(cell(item) for item in columns) + " |"
    if align == "right":
        sep = "| " + " | ".join("---:" for _ in columns) + " |"
    elif align == "center":
        sep = "| " + " | ".join(":---:" for _ in columns) + " |"
    else:
        sep = "| " + " | ".join("---" for _ in columns) + " |"
    body = ["| " + " | ".join(cell(value) for value in row) + " |" for row in rows]
    return "\n".join([header, sep, *body])


def _csv_text(columns: list[str], rows: list[list[Any]]) -> str:
    import csv
    import io

    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(columns)
    for row in rows:
        writer.writerow([_stringify(value) for value in row])
    return buffer.getvalue()


def _table(task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    columns, rows, why = _rows(params)
    if why:
        return R.fail(why, next_='如 {"sub":"table","rows":[{"a":1,"b":2}],"fmt":"md"}')
    fmt = str(params.get("fmt") or params.get("format") or "md").strip().lower()
    if fmt in ("md", "markdown", "table"):
        content = _md_table(columns, rows, align=str(params.get("align") or ""))
    elif fmt in ("csv", "tsv"):
        content = _csv_text(columns, rows)
        if fmt == "tsv":
            content = content.replace(",", "\t")
    elif fmt == "json":
        content = json.dumps([dict(zip(columns, row)) for row in rows], ensure_ascii=False, indent=2)
    else:
        return R.fail(f"不支持的 fmt={fmt!r}", next_="fmt 用 md/csv/tsv/json")
    key = [f"{len(columns)} 列 × {len(rows)} 行 → {fmt}"]
    key.extend(R.block(content, limit=max(3, min(8, budget // 70)), width=170))
    return _emit(content, params, summary=f"表格已生成（{len(rows)} 行）", key=key,
                 data={"columns": columns, "rows": len(rows), "fmt": fmt, "content": content})


def _report(task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    title = str(params.get("title") or params.get("name") or task or "报告").strip()
    sections = params.get("sections")
    if isinstance(sections, str) and sections.strip():
        try:
            sections = json.loads(sections)
        except ValueError as exc:
            return R.fail(f"sections 不是合法 JSON：{exc}", next_="sections 传数组")
    if not isinstance(sections, list) or not sections:
        return R.fail("report 需要 sections（非空数组，元素 {title, body?, table?/rows?}）",
                      next_='如 {"sub":"report","title":"周报","sections":[{"title":"进展","body":"…"}]}')
    lines: list[str] = [f"# {title}", ""]
    summary = str(params.get("summary") or "").strip()
    if summary:
        lines.extend(["## 摘要", "", summary, ""])
    meta = params.get("meta")
    if isinstance(meta, dict) and meta:
        lines.extend(["## 元信息", ""])
        lines.extend([f"- **{key}**：{_stringify(value)}" for key, value in meta.items()])
        lines.append("")
    for index, section in enumerate(sections, 1):
        if not isinstance(section, dict):
            return R.fail(f"第 {index} 个小节不是对象", next_="每个 section 用 {title, body, rows}")
        # 小节标题：`title` 与 `heading` 都认（第 49 轮实测：只认 title，于是用 heading 的调用
        # 静默退化成「第 N 节」，交付出去的报告每节标题都是无意义的编号）。
        heading = str(
            section.get("title") or section.get("heading") or section.get("name")
            or f"第 {index} 节"
        ).strip()
        lines.extend([f"## {index}. {heading}", ""])
        body = section.get("body") or section.get("text") or ""
        if body:
            lines.extend([str(body).strip(), ""])
        rows = section.get("rows") or section.get("table")
        if rows:
            columns, table_rows, why = _rows({"rows": rows, "columns": section.get("columns"), "data": None})
            if why:
                return R.fail(f"第 {index} 节表格有误：{why}", next_="rows 用数组")
            lines.extend([_md_table(columns, table_rows), ""])
        bullets = section.get("bullets") or section.get("items")
        if bullets:
            for item in list(bullets)[:20]:
                lines.append(f"- {_stringify(item)}")
            lines.append("")
    conclusion = str(params.get("conclusion") or params.get("verdict") or "").strip()
    if conclusion:
        lines.extend(["## 结论", "", conclusion, ""])
    content = "\n".join(lines).rstrip() + "\n"
    key = [f"{len(sections)} 个小节，{len(content)} 字符"]
    key.extend(R.block(content, limit=max(3, min(8, budget // 70)), width=170))
    return _emit(content, params, summary=f"报告已组装（{len(sections)} 节）", key=key,
                 data={"sections": len(sections), "chars": len(content), "content": content})


def _readme(task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    name = str(params.get("name") or params.get("title") or task or "project").strip()
    description = str(params.get("description") or "（一句话说明这个项目解决什么问题）").strip()
    install = str(params.get("install") or "").strip()
    usage = str(params.get("usage") or "").strip()
    tree = params.get("tree")
    lines = [f"# {name}", "", description, "", "## 安装", ""]
    if install:
        lines.extend(["```bash", install, "```", ""])
    else:
        lines.extend(["```bash", "# 依赖安装命令", "```", ""])
    lines.extend(["## 用法", ""])
    if usage:
        lines.extend(["```bash", usage, "```", ""])
    else:
        lines.extend(["```bash", "# 最小可运行示例", "```", ""])
    if tree:
        items = tree if isinstance(tree, list) else str(tree).splitlines()
        lines.extend(["## 目录结构", "", "```text"])
        lines.extend([str(item) for item in list(items)[:30]])
        lines.extend(["```", ""])
    lines.extend(["## 说明", "", "- 关键设计 / 约束 / 已知边界", ""])
    content = "\n".join(lines)
    key = R.block(content, limit=max(3, min(8, budget // 70)), width=170)
    return _emit(content, params, summary=f"README 骨架已生成（{len(content)} 字符）", key=key,
                 data={"chars": len(content), "content": content})


def _changelog(task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    version = str(params.get("version") or "Unreleased").strip()
    entries = params.get("entries")
    files = params.get("files")
    if isinstance(entries, str) and entries.strip():
        try:
            entries = json.loads(entries)
        except ValueError as exc:
            return R.fail(f"entries 不是合法 JSON：{exc}", next_="entries 传数组")
    if entries and isinstance(entries, list):
        groups: dict[str, list[str]] = {}
        for item in entries:
            if isinstance(item, dict):
                kind = str(item.get("type") or item.get("kind") or "Changed").strip().capitalize()
                text = _stringify(item.get("text") or item.get("body") or item.get("title") or "")
            else:
                kind, text = "Changed", _stringify(item)
            if text:
                groups.setdefault(kind, []).append(text)
    elif files and isinstance(files, list):
        groups = {}
        for name in files:
            path = str(name)
            if path.endswith((".py", ".ts", ".js", ".go", ".rs", ".java")):
                groups.setdefault("Changed", []).append(f"更新 `{path}`")
            else:
                groups.setdefault("Changed", []).append(f"新增 `{path}`")
    else:
        return R.fail("changelog 需要 entries（[{type,text}]）或 files（路径数组）",
                      next_='如 {"sub":"changelog","version":"1.0.0","entries":[{"type":"Added","text":"新家族"}]}')
    order = ["Added", "Changed", "Fixed", "Removed", "Deprecated", "Security"]
    lines = ["# Changelog", "", "## " + version, ""]
    for kind in order + [key for key in groups if key not in order]:
        if kind not in groups:
            continue
        lines.extend([f"### {kind}", ""])
        lines.extend([f"- {item}" for item in groups[kind][:30]])
        lines.append("")
    content = "\n".join(lines).rstrip() + "\n"
    return _emit(content, params, summary=f"变更日志已生成（{len(groups)} 类 / {sum(len(v) for v in groups.values())} 条）",
                 key=R.block(content, limit=max(3, min(8, budget // 70)), width=170),
                 data={"version": version, "groups": {key: len(value) for key, value in groups.items()}, "content": content})


def _outline(task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    title = str(params.get("title") or task or "文档").strip()
    headings = params.get("headings")
    text = str(params.get("text") or "").strip()
    if headings and isinstance(headings, list):
        source = [str(item) for item in headings]
    elif text:
        source = [line.strip() for line in text.splitlines() if line.strip()]
    else:
        return R.fail("outline 需要 headings（标题数组）或 text（每行一个标题）",
                      next_='如 {"sub":"outline","title":"方案","headings":["背景","目标","方案","风险"]}')
    lines = [f"# {title}", ""]
    index = 1
    for item in source[:40]:
        level = 2 if index <= 6 else 3
        lines.extend(["#" * level + f" {item}", "", "（待填）", ""])
        index += 1
    content = "\n".join(lines).rstrip() + "\n"
    return _emit(content, params, summary=f"大纲已生成（{min(len(source), 40)} 节）",
                 key=R.block(content, limit=max(3, min(8, budget // 70)), width=170),
                 data={"sections": min(len(source), 40), "content": content})


_SUB = {
    "render": _render,
    "table": _table,
    "report": _report,
    "readme": _readme,
    "changelog": _changelog,
    "outline": _outline,
}


def run(sub: str, task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    """report 家族统一入口。"""
    handler = _SUB.get(sub)
    if handler is None:
        return R.fail(f"report 不支持 {sub}", next_="可用 sub：" + " ".join(_SUB))
    return handler(task, params or {}, budget)
