"""④ 规格确认书 SPEC.md：Markdown 序列化 / 解析 / 校验 / 冻结（OWNED BY teammate: front-half）。

接口契约（不得改签名）：
    to_markdown(spec: SpecDoc) -> str
    from_markdown(text: str) -> SpecDoc          # 解析本章节格式（容错缺章节）
    validate(spec: SpecDoc) -> list[str]          # 返回阻塞问题，空=可冻结
    freeze(spec: SpecDoc) -> SpecDoc              # 校验通过才冻结（status=frozen, version+1）

Markdown 必须与 `<slm2-root>\\sidecar\\guard_server\\contract.py` 的契约提取器兼容：
    # <项目名>
    ## 目标
    ## 预期结果
    ## 目录结构           （```text fence，每行一个路径）
    ## 公开接口           （```python fence，原样输出 blueprint["interfaces"]）
    ## 命令行             （```text fence，每行一个可执行命令）
    ## 依赖
    ## 硬约束
    ## 成功标准
    ## 验收标准           （可选；guard 也会当质量要求提取）
    ## 范围               （范围内 / 范围外）
    ## 假设
    ## 蓝图               （```json fence，spec.blueprint 原样序列化）

设计要点：
- 章节标题按关键词归类（顺序无关、可容错缺失）；
- 目录结构/公开接口/命令行/依赖在 SpecDoc 无对应字段时，通过解析出的动态属性
  （`spec.files` / `spec.interfaces` / `spec.cli_lines` / `spec.dependencies` / `spec.stdlib_only`）
  保留，供 scaffold 计划与 Markdown 往返确定性使用（不改 Lead 拥有的 schemas.py）；
- 末尾写一条 HTML 注释元数据 `<!-- dah-spec: {...} -->`（spec_id/时间/状态/answers 等），
  使 from_markdown(to_markdown(spec)) 可恢复；其中反引号转成 JSON `\\u0060` 转义，
  避免被 guard 的行内路径正则误识别；
- 所有函数对 None/非字符串/坏 JSON 容错，不抛未捕获异常；同输入同输出（确定性）。
"""

from __future__ import annotations

import json
import re
from typing import Any

from .schemas import DIMENSIONS, SpecDoc  # noqa: F401  (DIMENSIONS 供调用方参考)

# ---------------------------------------------------------------------------
# 正则与常量
# ---------------------------------------------------------------------------
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")
_PATH_LINE_RE = re.compile(
    r"^(?:[│├└─|\s+*\-]*)?`?([A-Za-z0-9_][\w./\\-]*\.(?:py|md|txt|json|toml|cfg|ini|bat|sh|csv|yaml|yml))`?"
    r"\s*(?:#.*)?$"
)
_BULLET_RE = re.compile(r"^(?:[-*+•]|\d+[.、)])\s*")
_META_RE = re.compile(r"<!--\s*dah-spec:\s*(\{.*?\})\s*-->", re.S)
_FENCE_RE = re.compile(r"^```([A-Za-z0-9_+#.-]*)\s*$")

_PLACEHOLDER_TEXT = {
    "",
    "（未填写）",
    "(未填写)",
    "未填写",
    "无",
    "暂无",
    "N/A",
    "n/a",
    "待定",
    "TODO",
}

_RESERVED_TITLES = {"项目规格确认书", "规格确认书", "需求规格说明书", "spec", "specdoc", "spec.md"}

_STDLIB_HINT_RE = re.compile(r"(?:仅使用|只用|仅依赖|只依赖)?\s*(?:python\s*)?标准库|无第三方|不引入第三方|stdlib", re.I)

#: 章节标题 -> 字段类别（按顺序匹配；越具体的越靠前）
_SECTION_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("blueprint", ("蓝图", "blueprint")),
    ("interfaces", ("公开接口", "接口", "api")),
    ("files", ("目录结构", "文件清单", "文件结构", "项目结构", "交付物", "目录安排")),
    ("cli", ("命令行", "运行方式", "启动方式", "使用方式")),
    ("dependencies", ("依赖", "第三方", "requirements")),
    ("expected_result", ("预期结果", "预期成果", "交付结果", "验收结果")),
    ("goal", ("目标", "需求")),
    ("constraints", ("硬约束", "硬性要求", "质量要求", "约束", "禁止")),
    ("success", ("成功标准", "成功条件")),
    ("acceptance", ("验收标准", "验收")),
    ("scope", ("范围",)),
    ("assumptions", ("假设", "前提")),
)

_META_KEYS = ("spec_id", "project_key", "status", "version", "source", "created_at", "answers")


# ---------------------------------------------------------------------------
# 公共 API
# ---------------------------------------------------------------------------
def to_markdown(spec: SpecDoc) -> str:
    """把 SpecDoc 渲染成 guard 可识别的 SPEC.md（确定性；容错任意输入）。"""
    spec = _coerce_spec(spec)
    blueprint = spec.blueprint if isinstance(spec.blueprint, dict) else {}
    name = spec.project_key or str(blueprint.get("name") or "").strip() or "项目规格确认书"

    blocks: list[str] = [f"# {name}", ""]
    _append_section(blocks, "目标", [_text_or_placeholder(spec.goal)])
    _append_section(blocks, "预期结果", [_text_or_placeholder(spec.expected_result)])

    files = _render_files(spec, blueprint)
    if files:
        _append_section(blocks, "目录结构", ["```text", *files, "```"])

    interfaces = _render_interfaces(spec, blueprint)
    if interfaces:
        _append_section(blocks, "公开接口", ["```python", *interfaces, "```"])

    cli_lines = _render_cli_lines(spec, blueprint)
    if cli_lines:
        _append_section(blocks, "命令行", ["```text", *cli_lines, "```"])

    dependencies = _render_dependencies(spec, blueprint)
    if dependencies:
        _append_section(blocks, "依赖", dependencies)

    _append_section(blocks, "硬约束", _bullets(spec.hard_constraints))
    _append_section(blocks, "成功标准", _bullets(spec.success_criteria))
    if spec.acceptance and spec.acceptance != spec.success_criteria:
        _append_section(blocks, "验收标准", _bullets(spec.acceptance))
    _append_section(blocks, "范围", _render_scope(spec.scope_in, spec.scope_out))
    _append_section(blocks, "假设", _bullets(spec.assumptions))

    if isinstance(spec.blueprint, dict) and spec.blueprint:
        payload = json.dumps(spec.blueprint, ensure_ascii=False, indent=2, sort_keys=False)
        _append_section(blocks, "蓝图", ["```json", *payload.splitlines(), "```"])

    metadata = _metadata_line(spec)
    if metadata:
        blocks.append(metadata)
    return "\n".join(blocks).rstrip("\n") + "\n"


def from_markdown(text: str) -> SpecDoc:
    """解析 SPEC.md → SpecDoc；缺章节/坏 JSON/空输入都返回可用对象（不抛异常）。"""
    raw = _prepare_text(text)
    spec = SpecDoc()

    metadata = _extract_metadata(raw)
    title = _first_h1_title(raw)
    if metadata:
        _apply_metadata(spec, metadata)
    if not spec.project_key:
        spec.project_key = _project_key_from_title(title)

    parsed = _parse_sections(raw)
    interfaces: list[str] = []
    cli_lines: list[str] = []
    dependencies: list[str] = []
    files: list[str] = []
    stdlib_only = False

    spec.goal = parsed["goal"]
    spec.expected_result = parsed["expected_result"]
    spec.hard_constraints = parsed["constraints"]
    spec.success_criteria = parsed["success"]
    spec.acceptance = parsed["acceptance"]
    spec.scope_in = parsed["scope_in"]
    spec.scope_out = parsed["scope_out"]
    spec.assumptions = parsed["assumptions"]
    interfaces = parsed["interfaces"]
    cli_lines = parsed["cli_lines"]
    dependencies = parsed["dependencies"]
    files = parsed["files"]
    stdlib_only = parsed["stdlib_only"]
    spec.blueprint = parsed["blueprint"]

    if not spec.answers:
        spec.answers = {}
    # 动态属性（schemas 无对应字段，供 scaffold / 往返确定性使用）
    spec.files = files
    spec.interfaces = interfaces
    spec.cli_lines = cli_lines
    spec.dependencies = dependencies
    spec.stdlib_only = stdlib_only
    return spec


_PLACEHOLDER_CHECK_RE = re.compile(r"(?:待定|随便|看着办|(?<![A-Za-z])(?:todo|tbd)(?![A-Za-z]))", re.I)


def _strip_inline_code(text: str) -> str:
    """去掉行内代码（`...`）后再做占位符检查，避免把 CLI 参数值 todo 误判为占位符。"""
    return re.sub(r"`[^`\n]*`", " ", text or "")


def validate(spec: SpecDoc) -> list[str]:
    """返回阻塞冻结的问题（空列表=可冻结）。"""
    spec = _coerce_spec(spec)
    problems: list[str] = []
    goal = _clean_text(spec.goal)
    expected = _clean_text(spec.expected_result)
    if not goal:
        problems.append("缺少目标：`## 目标` 为空")
    if not expected:
        problems.append("缺少预期结果：`## 预期结果` 为空")
    if not spec.success_criteria and not spec.acceptance:
        problems.append("缺少成功标准/验收项：至少给出 1 条可验证标准")
    for field_name, value in (("目标", goal), ("预期结果", expected)):
        if _PLACEHOLDER_CHECK_RE.search(_strip_inline_code(value)):
            problems.append(f"{field_name}仍含占位符（待定/TODO/随便），请先澄清")
    return list(dict.fromkeys(problems))


def lint(spec: SpecDoc) -> list[str]:
    """返回全部问题（阻塞项 + 质量警告），用于生成质量报告。"""
    spec = _coerce_spec(spec)
    issues = list(validate(spec))
    blueprint = spec.blueprint if isinstance(spec.blueprint, dict) else {}
    modules = blueprint.get("modules") if isinstance(blueprint.get("modules"), dict) else {}
    files = _render_files(spec, blueprint)
    if not spec.hard_constraints:
        issues.append("警告：未声明硬约束（`## 硬约束` 为空）")
    if not spec.scope_in:
        issues.append("警告：未声明范围（`## 范围` 范围内为空）")
    if not spec.assumptions:
        issues.append("警告：未记录假设（`## 假设` 为空）")
    if not files:
        issues.append("警告：未提取到交付文件清单（`## 目录结构` 为空）")
    if blueprint and not modules:
        issues.append("警告：蓝图缺少 modules（无法编译为文件任务）")
    for path in files:
        if _normalize_rel_path(path) != path:
            issues.append(f"警告：文件路径不规范：{path}")
    for label, values in (
        ("硬约束", spec.hard_constraints),
        ("成功标准", spec.success_criteria),
        ("范围", spec.scope_in),
        ("验收", spec.acceptance),
    ):
        duplicates = sorted({item for item in values if values.count(item) > 1})
        if duplicates:
            issues.append(f"警告：{label}存在重复项：{', '.join(duplicates[:3])}")
    return issues


def freeze(spec: SpecDoc) -> SpecDoc:
    """校验通过才冻结：返回 status=frozen、version+1 的新对象；不通过保持 draft 原版本。"""
    spec = _coerce_spec(spec)
    frozen = SpecDoc.from_dict(spec.to_dict())
    _copy_dynamic_attrs(spec, frozen)
    if validate(spec):
        frozen.status = "draft"
        return frozen
    frozen.status = "frozen"
    frozen.version = max(1, int(spec.version)) + 1
    return frozen


# ---------------------------------------------------------------------------
# 序列化辅助
# ---------------------------------------------------------------------------
def _append_section(blocks: list[str], heading: str, lines: list[str]) -> None:
    while blocks and blocks[-1] == "":
        blocks.pop()
    blocks.append("")
    blocks.append(f"## {heading}")
    blocks.append("")
    blocks.extend(lines)
    blocks.append("")


def _bullets(items: list[str] | tuple[str, ...]) -> list[str]:
    cleaned = [f"- {_clean_text(item)}" for item in items or [] if _clean_text(item)]
    return list(dict.fromkeys(cleaned))


def _text_or_placeholder(text: str) -> str:
    cleaned = _clean_text(text)
    return cleaned if cleaned else "（未填写）"


def _render_files(spec: SpecDoc, blueprint: dict[str, Any]) -> list[str]:
    """优先用解析出的动态属性（保证 Markdown 往返一致），其次 blueprint["modules"]。"""
    files: list[str] = []
    dynamic = getattr(spec, "files", None)
    if isinstance(dynamic, (list, tuple)):
        files = [_normalize_rel_path(str(path)) for path in dynamic if str(path).strip()]
    if not files:
        modules = blueprint.get("modules")
        if isinstance(modules, dict):
            files = [_normalize_rel_path(str(path)) for path in modules if str(path).strip()]
    seen: list[str] = []
    for path in files:
        if path and path not in seen:
            seen.append(path)
    return seen


def _render_interfaces(spec: SpecDoc, blueprint: dict[str, Any]) -> list[str]:
    """优先用解析出的动态属性，其次 blueprint["interfaces"]（内容原样输出）。"""
    dynamic = getattr(spec, "interfaces", None)
    if isinstance(dynamic, (list, tuple)):
        lines = [str(item).rstrip() for item in dynamic if str(item).strip()]
        if lines:
            return lines
    raw = blueprint.get("interfaces")
    return [str(item).rstrip() for item in raw or [] if str(item).strip()] if isinstance(raw, list) else []


def _render_cli_lines(spec: SpecDoc, blueprint: dict[str, Any]) -> list[str]:
    dynamic = getattr(spec, "cli_lines", None)
    if isinstance(dynamic, (list, tuple)):
        lines = [str(item).strip() for item in dynamic if str(item).strip()]
        if lines:
            return lines
    cli = blueprint.get("cli") if isinstance(blueprint.get("cli"), dict) else {}
    entry = _normalize_rel_path(str(cli.get("entry") or "main.py")) or "main.py"
    commands = [str(item) for item in (cli.get("commands") or []) if str(item).strip()] if isinstance(
        cli.get("commands"), list
    ) else []
    lines = [f"python {entry} --help"]
    lines.extend(f"python {entry} {command} --help" for command in commands[:10])
    return lines


def _render_dependencies(spec: SpecDoc, blueprint: dict[str, Any]) -> list[str]:
    """优先动态属性（解析结果），其次 blueprint["dependencies"]，最后标准库声明。"""
    dynamic = getattr(spec, "dependencies", None)
    if isinstance(dynamic, (list, tuple)) and dynamic:
        return _bullets([str(item) for item in dynamic if str(item).strip()])
    declared = blueprint.get("dependencies")
    if isinstance(declared, list) and declared:
        return _bullets([str(item) for item in declared if str(item).strip()])
    stdlib_only = bool(getattr(spec, "stdlib_only", False))
    text = " ".join([spec.goal, spec.expected_result, " ".join(spec.hard_constraints)])
    if stdlib_only or _STDLIB_HINT_RE.search(text):
        return ["- 仅使用标准库"]
    return []


def _render_scope(scope_in: list[str], scope_out: list[str]) -> list[str]:
    lines: list[str] = []
    for item in scope_in or []:
        cleaned = _clean_text(item)
        if cleaned:
            lines.append(f"- 范围内：{cleaned}")
    for item in scope_out or []:
        cleaned = _clean_text(item)
        if cleaned:
            lines.append(f"- 范围外：{cleaned}")
    return lines


def _metadata_line(spec: SpecDoc) -> str:
    payload: dict[str, Any] = {
        "spec_id": spec.spec_id,
        "project_key": spec.project_key,
        "status": spec.status,
        "version": int(spec.version),
        "source": spec.source,
        "created_at": spec.created_at,
        "answers": {str(key): str(value) for key, value in (spec.answers or {}).items()},
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    # 反引号转义成 JSON \u0060：避免 guard 的行内路径扫描把 answers 里的路径误当契约文件
    raw = raw.replace("`", "\\u0060")
    return f"<!-- dah-spec: {raw} -->"


# ---------------------------------------------------------------------------
# 解析辅助
# ---------------------------------------------------------------------------
def split_sections(text: str) -> list[tuple[int, str, list[str]]]:
    """按 markdown 标题切章节，返回 [(标题层级, 标题, 正文行)]；fence 内的 # 不切分。"""
    lines = _prepare_text(text).splitlines()
    sections: list[tuple[int, str, list[str]]] = []
    level, title, body = 0, "", []
    in_fence = False
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("```"):
            in_fence = not in_fence
            body.append(line)
            continue
        heading = None if in_fence else _HEADING_RE.match(stripped)
        if heading:
            sections.append((level, title, body))
            level = len(heading.group(1))
            title = heading.group(2).strip()
            body = []
            continue
        body.append(line)
    sections.append((level, title, body))
    return sections


def _parse_sections(text: str) -> dict[str, Any]:
    """把 SPEC.md 解析成字段字典（内部使用，逻辑与 from_markdown 一致）。"""
    result: dict[str, Any] = {
        "goal_parts": [],
        "expected_parts": [],
        "constraints": [],
        "success": [],
        "acceptance": [],
        "scope_in": [],
        "scope_out": [],
        "assumptions": [],
        "interfaces": [],
        "cli_lines": [],
        "dependencies": [],
        "files": [],
        "stdlib_only": False,
        "blueprint": None,
    }
    preamble: list[str] = []
    for level, title, body in split_sections(text):
        category = _classify_title(title)
        if not category:
            if level == 0 and not title:
                preamble.extend(body)
            continue
        if category == "goal":
            result["goal_parts"].extend(_text_lines(body))
        elif category == "expected_result":
            result["expected_parts"].extend(_text_lines(body))
        elif category == "constraints":
            result["constraints"].extend(_list_items(body))
        elif category == "success":
            result["success"].extend(_list_items(body))
        elif category == "acceptance":
            result["acceptance"].extend(_list_items(body))
        elif category == "assumptions":
            result["assumptions"].extend(_list_items(body))
        elif category == "scope":
            scope_in, scope_out = _parse_scope(body)
            result["scope_in"].extend(scope_in)
            result["scope_out"].extend(scope_out)
        elif category == "files":
            result["files"].extend(_parse_files(body))
        elif category == "interfaces":
            result["interfaces"].extend(_parse_interfaces(body))
        elif category == "cli":
            result["cli_lines"].extend(_parse_cli_lines(body))
        elif category == "dependencies":
            deps, stdlib_only = _parse_dependencies(body)
            result["dependencies"].extend(deps)
            result["stdlib_only"] = result["stdlib_only"] or stdlib_only
        elif category == "blueprint":
            payload = _parse_blueprint(body)
            if payload is not None:
                result["blueprint"] = payload
    if not result["goal_parts"] and preamble:
        result["goal_parts"] = _text_lines(preamble)

    return {
        "goal": _join_text(result["goal_parts"]),
        "expected_result": _join_text(result["expected_parts"]),
        "constraints": _dedupe(result["constraints"]),
        "success": _dedupe(result["success"]),
        "acceptance": _dedupe(result["acceptance"]),
        "scope_in": _dedupe(result["scope_in"]),
        "scope_out": _dedupe(result["scope_out"]),
        "assumptions": _dedupe(result["assumptions"]),
        "interfaces": _dedupe(result["interfaces"]),
        "cli_lines": _dedupe(result["cli_lines"]),
        "dependencies": _dedupe(result["dependencies"]),
        "files": _dedupe(result["files"]),
        "stdlib_only": bool(result["stdlib_only"]),
        "blueprint": result["blueprint"],
    }


def _classify_title(title: str) -> str:
    if not title:
        return ""
    lowered = title.lower()
    for category, keywords in _SECTION_RULES:
        if any(keyword in lowered for keyword in keywords):
            return category
    return ""


def _fenced_blocks(body: list[str]) -> list[tuple[str, list[str]]]:
    """提取正文里的 fenced block：[(语言, 行)]。"""
    blocks: list[tuple[str, list[str]]] = []
    current: list[str] | None = None
    language = ""
    for line in body:
        stripped = line.strip()
        match = _FENCE_RE.match(stripped)
        if current is None and match:
            current = []
            language = match.group(1).lower()
            continue
        if current is not None and stripped.startswith("```"):
            blocks.append((language, current))
            current = None
            continue
        if current is not None:
            current.append(line)
    if current is not None:
        blocks.append((language, current))
    return blocks


def _plain_lines(body: list[str]) -> list[str]:
    """去掉 fence 行与空行后的普通正文行。"""
    return [line for line in body if line.strip() and not line.strip().startswith("```")]


def _text_lines(body: list[str]) -> list[str]:
    return [_clean_text(line) for line in _plain_lines(body) if _clean_text(line)]


def _join_text(parts: list[str]) -> str:
    merged = " ".join(item.strip() for item in parts if item.strip())
    return re.sub(r"\s+", " ", merged).strip()


def _list_items(body: list[str]) -> list[str]:
    items: list[str] = []
    for line in _plain_lines(body):
        text = _strip_bullet(line)
        if text and text not in _PLACEHOLDER_TEXT:
            items.append(text)
    return items


def _strip_bullet(line: str) -> str:
    text = line.strip()
    text = _BULLET_RE.sub("", text).strip()
    return text.strip("`").strip() if text.startswith("`") and text.endswith("`") and len(text) > 2 else text


def _parse_files(body: list[str]) -> list[str]:
    blocks = _fenced_blocks(body)
    source_lines: list[str] = []
    if blocks:
        for _language, lines in blocks:
            source_lines.extend(lines)
    else:
        source_lines.extend(_plain_lines(body))
    files: list[str] = []
    for line in source_lines:
        path = _extract_path(line)
        if path and path not in files:
            files.append(path)
    return files


def _extract_path(line: str) -> str:
    text = line.strip().strip("`").strip()
    if not text:
        return ""
    match = _PATH_LINE_RE.match(text)
    if not match:
        return ""
    return _normalize_rel_path(match.group(1))


def _parse_interfaces(body: list[str]) -> list[str]:
    blocks = _fenced_blocks(body)
    if blocks:
        for language, lines in blocks:
            if language in ("python", "py") or any(
                re.match(r"^\s*(?:#\s*\S+\.py|def\s+\w+|class\s+\w+)", line) for line in lines
            ):
                return [line.rstrip() for line in lines if line.strip()]
        return [line.rstrip() for line in blocks[0][1] if line.strip()]
    return [
        line.rstrip()
        for line in _plain_lines(body)
        if re.match(r"^\s*(?:#\s*\S+\.py|def\s+\w+|class\s+\w+)", line)
    ]


def _parse_cli_lines(body: list[str]) -> list[str]:
    blocks = _fenced_blocks(body)
    source = [line for _language, lines in blocks for line in lines] if blocks else _plain_lines(body)
    return [_strip_bullet(line) for line in source if _strip_bullet(line)]


def _parse_dependencies(body: list[str]) -> tuple[list[str], bool]:
    text = "\n".join(body)
    stdlib_only = bool(_STDLIB_HINT_RE.search(text))
    deps: list[str] = []
    for line in _plain_lines(body):
        item = _strip_bullet(line)
        if not item or item in _PLACEHOLDER_TEXT:
            continue
        if _STDLIB_HINT_RE.search(item):
            stdlib_only = True
            continue
        deps.append(item[:120])
    return deps, stdlib_only


def _parse_scope(body: list[str]) -> tuple[list[str], list[str]]:
    scope_in: list[str] = []
    scope_out: list[str] = []
    for line in _plain_lines(body):
        item = _strip_bullet(line)
        if not item:
            continue
        item = re.sub(r"^(?:范围(?:内|外)?|包含|不包含|包括)\s*[：:]\s*", "", item)
        item = item.strip()
        if not item:
            continue
        if re.search(r"(?:范围外|不包含|不做|不涉及|暂不|排除)", line):
            scope_out.append(item)
        elif re.search(r"(?:范围内|包含|包括)", line) or not scope_out:
            scope_in.append(item)
        else:
            scope_in.append(item)
    return scope_in, scope_out


def _parse_blueprint(body: list[str]) -> dict[str, Any] | None:
    blocks = _fenced_blocks(body)
    candidates = blocks if blocks else [("", _plain_lines(body))]
    for _language, lines in candidates:
        text = "\n".join(lines).strip()
        if not text.startswith("{"):
            continue
        try:
            payload = json.loads(text)
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(payload, dict):
            if isinstance(payload.get("blueprint"), dict):
                return payload["blueprint"]
            return payload
    return None


# ---------------------------------------------------------------------------
# 元数据
# ---------------------------------------------------------------------------
def _extract_metadata(text: str) -> dict[str, Any]:
    match = _META_RE.search(text)
    if not match:
        return {}
    try:
        payload = json.loads(match.group(1))
    except (json.JSONDecodeError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _apply_metadata(spec: SpecDoc, metadata: dict[str, Any]) -> None:
    spec_id = metadata.get("spec_id")
    if isinstance(spec_id, str) and spec_id.strip():
        spec.spec_id = spec_id.strip()
    project_key = metadata.get("project_key")
    if isinstance(project_key, str):
        spec.project_key = project_key.strip()[:80]
    status = metadata.get("status")
    if status in ("draft", "confirmed", "frozen"):
        spec.status = status
    try:
        version = int(metadata.get("version") or 1)
    except (TypeError, ValueError):
        version = 1
    spec.version = max(1, version)
    source = metadata.get("source")
    if isinstance(source, str) and source.strip():
        spec.source = source.strip()[:40]
    created_at = metadata.get("created_at")
    if isinstance(created_at, str) and created_at.strip():
        spec.created_at = created_at.strip()[:40]
    answers = metadata.get("answers")
    if isinstance(answers, dict):
        spec.answers = {str(key): str(value) for key, value in answers.items() if str(key).strip()}


def _first_h1_title(text: str) -> str:
    for level, title, _body in split_sections(text):
        if level == 1 and title:
            return title.strip()
    return ""


def _project_key_from_title(title: str) -> str:
    cleaned = (title or "").strip()
    if not cleaned or cleaned.lower() in _RESERVED_TITLES:
        return ""
    match = re.match(r"^([A-Za-z][A-Za-z0-9_.-]{1,59})\b", cleaned)
    if match and not cleaned[:1].isdigit():
        return match.group(1)
    return cleaned[:60]


# ---------------------------------------------------------------------------
# 通用小工具
# ---------------------------------------------------------------------------
def _prepare_text(value: object) -> str:
    if isinstance(value, str):
        raw = value
    elif value is None:
        raw = ""
    else:
        raw = str(value)
    return raw.replace("\r\n", "\n").replace("\r", "\n")


def _coerce_spec(value: object) -> SpecDoc:
    if isinstance(value, SpecDoc):
        return value
    if isinstance(value, dict):
        try:
            return SpecDoc.from_dict(value)
        except (TypeError, ValueError):
            return SpecDoc()
    return SpecDoc()


def _copy_dynamic_attrs(source: SpecDoc, target: SpecDoc) -> None:
    for name in ("files", "interfaces", "cli_lines", "dependencies", "stdlib_only"):
        if hasattr(source, name):
            setattr(target, name, getattr(source, name))


def _clean_text(value: object) -> str:
    text = str(value or "").strip()
    if text in _PLACEHOLDER_TEXT:
        return ""
    return text


def _dedupe(items: list[str]) -> list[str]:
    return list(dict.fromkeys(item for item in items if item))


def _normalize_rel_path(path: str) -> str:
    value = str(path or "").strip().strip("`'\"")
    value = value.replace("\\", "/")
    while value.startswith("./"):
        value = value[2:]
    if not value or value.startswith("/") or ".." in value.split("/"):
        return ""
    parts = [part for part in value.split("/") if part and part != "."]
    return "/".join(parts)


__all__ = ["freeze", "from_markdown", "lint", "split_sections", "to_markdown", "validate"]
