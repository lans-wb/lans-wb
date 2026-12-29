"""从需求文本解析 Blueprint（结构化 markdown 章节 + 可选 fenced json 蓝图块）。

设计目标（确定性、不抛异常）：
1. 优先读取 ``## 蓝图`` 章节下的 ```json 块（与 ``dah.demo.EXPENSE_SPEC`` / ``TASK_SPEC`` 对齐）；
2. 没有 json 块时，从「目录结构 / 实体字段 / 公开接口 / 操作 / 命令行 / 存储 / 依赖」章节推断；
3. 解析不足只追加 ``warnings``（不抛异常），由 ``validate_blueprint`` 汇总为可读问题清单；
4. 同一输入两次解析结果完全一致（不依赖时间/随机/文件系统）。
"""

from __future__ import annotations

import json
import re
from typing import Any, Iterable

from ..schemas import Blueprint, CLISpec, EntitySpec, FieldSpec, OperationSpec

#: 生成器支持的 kind。
SUPPORTED_KINDS: tuple[str, ...] = ("crud-cli", "data-report", "http-json-api")
#: 全部已知存储。
SUPPORTED_STORAGE: tuple[str, ...] = ("json", "csv", "sqlite")
#: kind -> 允许的存储（严格校验，不做静默降级）。
STORAGE_BY_KIND: dict[str, tuple[str, ...]] = {
    "crud-cli": ("json", "csv"),
    "data-report": ("csv",),
    "http-json-api": ("sqlite",),
}
#: 已知操作（顺序即 CLI/测试生成顺序）。
KNOWN_OPERATIONS: tuple[str, ...] = (
    "add",
    "list",
    "get",
    "update",
    "delete",
    "search",
    "sum",
    "report",
)
#: 操作别名 -> 规范操作名（http-json-api 常用 create/read/update/delete/summary）。
OPERATION_ALIASES: dict[str, str] = {
    "add": "add",
    "create": "add",
    "new": "add",
    "list": "list",
    "get": "get",
    "read": "get",
    "retrieve": "get",
    "fetch": "get",
    "detail": "get",
    "update": "update",
    "edit": "update",
    "patch": "update",
    "delete": "delete",
    "remove": "delete",
    "search": "search",
    "find": "search",
    "query": "search",
    "sum": "sum",
    "summary": "sum",
    "stats": "sum",
    "report": "report",
}


def canonical_operation(name: str) -> str:
    """操作名归一化：``create`` -> ``add``、``summary`` -> ``sum`` 等。"""

    text = str(name or "").strip().lower()
    return OPERATION_ALIASES.get(text, text)
#: 模块角色（文件名 -> 角色）。
_ROLE_BY_NAME: dict[str, str] = {
    "__init__.py": "init",
    "models.py": "models",
    "store.py": "store",
    "db.py": "store",
    "service.py": "service",
    "ops.py": "service",
    "api.py": "api",
    "handlers.py": "handlers",
    "server.py": "api",
    "index.html": "web_html",
    "styles.css": "web_css",
    "app.js": "web_js",
    "cli.py": "cli",
    "main.py": "entry",
    "app.py": "entry",
    "__main__.py": "entry",
    "test_store.py": "test_store",
    "test_service.py": "test_service",
    "test_store_csv.py": "test_store",
    "test_cli.py": "test_cli",
    "test_api.py": "test_api",
    "test_ops.py": "test_cli",
    "README.md": "readme",
    "run.bat": "run_bat",
    "report.py": "report",
    "test_report.py": "test_report",
    "requirements.txt": "requirements",
}
#: 中文操作词 -> 操作名（用于无操作章节时兜底）。
_OPERATION_WORDS: tuple[tuple[str, str], ...] = (
    ("新增", "add"),
    ("添加", "add"),
    ("创建", "add"),
    ("新建", "add"),
    ("列出", "list"),
    ("列表", "list"),
    ("查询", "search"),
    ("搜索", "search"),
    ("查找", "search"),
    ("更新", "update"),
    ("修改", "update"),
    ("删除", "delete"),
    ("详情", "get"),
    ("读取", "get"),
    ("按主键", "get"),
    ("汇总", "sum"),
    ("统计", "sum"),
    ("求和", "sum"),
    ("报告", "report"),
)
#: 类型别名 -> 规范类型。
_TYPE_ALIASES: dict[str, str] = {
    "str": "str",
    "string": "str",
    "text": "str",
    "varchar": "str",
    "字符串": "str",
    "文本": "str",
    "int": "int",
    "integer": "int",
    "整数": "int",
    "long": "int",
    "float": "float",
    "double": "float",
    "decimal": "float",
    "number": "float",
    "金额": "float",
    "小数": "float",
    "bool": "bool",
    "boolean": "bool",
    "布尔": "bool",
}

_JSON_FENCE_RE = re.compile(
    r"```[ \t]*(?P<lang>[A-Za-z0-9_+-]*)[ \t]*\r?\n(?P<body>.*?)\r?\n```", re.DOTALL
)
_HEADING_RE = re.compile(r"^(#{1,6})\s+(?P<title>.+?)\s*$", re.MULTILINE)
_BOLD_HEADING_RE = re.compile(r"^\*\*(?P<title>.+?)\*\*\s*$", re.MULTILINE)
_PATH_RE = re.compile(r"^[\w./\\-]+\.(?:py|md|txt|json|bat|csv|toml|cfg|ini|html|css|js)$")
_INLINE_PATH_RE = re.compile(r"`([\w./\\-]+\.(?:py|md|txt|json|bat|csv|toml|cfg|ini|html|css|js))`")
_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


# ---------------------------------------------------------------------------
# 公共 API
# ---------------------------------------------------------------------------
def parse_blueprint(requirement: str) -> Blueprint:
    """从需求文本解析 Blueprint；解析失败/不足时返回带 warnings 的蓝图而不抛异常。"""

    text = requirement or ""
    if not text.strip():
        blueprint = Blueprint(name="app", kind="crud-cli", storage="json")
        blueprint.warnings.append("需求文本为空：无法解析蓝图")
        return _finalize_blueprint(blueprint)

    payload = _extract_json_payload(text)
    if payload is not None:
        try:
            blueprint = _blueprint_from_mapping(payload)
        except (TypeError, ValueError) as exc:
            blueprint = Blueprint(name="app", kind="crud-cli", storage="json")
            blueprint.warnings.append(f"蓝图 json 块解析失败（{type(exc).__name__}: {exc}），降级到 markdown 推断")
            _infer_markdown(blueprint, text)
        else:
            blueprint.warnings.extend(_cross_check_with_text(blueprint, text))
        return _finalize_blueprint(blueprint)

    blueprint = Blueprint(name="app", kind="crud-cli", storage="json")
    blueprint.warnings.append("未找到 `## 蓝图` 下的 fenced json 块：已按 markdown 章节推断（建议补充 json 蓝图）")
    _infer_markdown(blueprint, text)
    return _finalize_blueprint(blueprint)


def validate_blueprint(blueprint: Blueprint) -> list[str]:
    """校验蓝图是否可被确定性生成器完整实现；返回问题列表（空=可生成）。"""

    problems: list[str] = []
    kind = (blueprint.kind or "").strip().lower()
    if kind not in SUPPORTED_KINDS:
        problems.append(f"不支持的 kind={kind or '<空>'}（支持: {', '.join(SUPPORTED_KINDS)}）")
    storage = (blueprint.storage or "").strip().lower()
    allowed_storage = STORAGE_BY_KIND.get(kind, SUPPORTED_STORAGE)
    if kind in SUPPORTED_KINDS:
        if storage not in allowed_storage:
            problems.append(
                f"kind={kind} 不支持 storage={storage or '<空>'}（该类型支持: {', '.join(allowed_storage)}）"
            )
    else:
        problems.append(f"未知 kind 无法校验 storage={storage or '<空>'}（已知类型: {', '.join(SUPPORTED_KINDS)}）")
    if not blueprint.modules:
        problems.append("modules 为空：无法确定要生成的文件集合（请提供「目录结构」或蓝图 json）")

    seen_roles: set[str] = set()
    valid_roles = set(_ROLE_BY_NAME.values()) | {"service", "report", "data", "requirements"}
    for path, role in blueprint.modules.items():
        if not str(path).strip():
            problems.append("modules 中存在空路径")
            continue
        if str(role) not in valid_roles:
            problems.append(f"不支持的模块角色: {role}（{path}）")
        seen_roles.add(str(role))
    if blueprint.modules and "entry" not in seen_roles and kind in SUPPORTED_KINDS:
        problems.append("modules 缺少入口（entry）角色：main.py 未声明")
    if kind == "http-json-api":
        for required in ("models", "store", "service"):
            if blueprint.modules and required not in seen_roles:
                problems.append(f"http-json-api 缺少必需模块角色: {required}")
        if blueprint.modules and not seen_roles & {"api", "handlers"}:
            problems.append("http-json-api 缺少 API 路由模块角色：api 或 handlers")

    if kind in ("crud-cli", "http-json-api"):
        fields = _business_fields(blueprint)
        if not fields:
            problems.append(f"实体字段为空：{kind} 至少需要一个业务字段")
        identifiers: set[str] = set()
        for spec in fields:
            if not _IDENT_RE.match(spec.name or ""):
                problems.append(f"字段名不是合法标识符: {spec.name!r}")
            if spec.name in identifiers:
                problems.append(f"字段重复: {spec.name}")
            identifiers.add(spec.name)
            if spec.type not in ("str", "int", "float", "bool"):
                problems.append(f"字段 {spec.name} 的类型不支持: {spec.type}")
        id_field = blueprint.entity.id_field or "id"
        if not _IDENT_RE.match(id_field):
            problems.append(f"主键字段名不是合法标识符: {id_field!r}")
        if id_field in identifiers:
            problems.append(f"主键字段 {id_field} 不能同时作为业务字段")

    operations = [op for op in blueprint.operations if op]
    if not operations:
        problems.append("未声明任何操作（operations 为空）")
    known = set(KNOWN_OPERATIONS)
    business_names = [field.name for field in _business_fields(blueprint)]
    for op in operations:
        raw_name = (op.name or "").strip()
        name = canonical_operation(raw_name)
        if name not in known:
            problems.append(f"不支持的操作: {raw_name or '<空>'}（支持: {', '.join(KNOWN_OPERATIONS)}）")
        if kind == "http-json-api" and name == "report":
            problems.append("http-json-api 不支持 report 操作（请用 sum/summary）")
        command = op.command or raw_name
        if not re.match(r"^[A-Za-z][\w-]*$", command or ""):
            problems.append(f"操作 {raw_name} 的命令名非法: {command!r}")
        if name == "add":
            unknown_args = [arg for arg in op.args if arg not in business_names]
            if unknown_args:
                problems.append(f"add/create 声明的字段不存在: {', '.join(unknown_args)}")
        if name in ("sum", "report") and kind in ("crud-cli", "http-json-api"):
            numeric = [field.name for field in _business_fields(blueprint) if field.type in ("int", "float")]
            target = op.field or (numeric[0] if numeric else "")
            if not target:
                problems.append(f"{raw_name} 缺少可汇总的数值字段")
            elif blueprints_type(blueprint, target) not in ("int", "float"):
                problems.append(f"{raw_name} 的汇总字段不是数值类型: {target}")
            if op.group_by and blueprints_type(blueprint, op.group_by) is None:
                problems.append(f"{raw_name} 的分组字段不存在: {op.group_by}")

    entry = (blueprint.cli.entry or "main.py").strip()
    if blueprint.modules and entry not in {str(path).replace("\\", "/") for path in blueprint.modules}:
        problems.append(f"CLI 入口 {entry} 不在 modules 中")

    for raw in blueprint.interfaces:
        line = str(raw).strip()
        if not line or line.startswith("#"):
            continue
        if not line.startswith(("def ", "class ")):
            problems.append(f"公开接口行无法解析: {line[:80]}")
    return list(dict.fromkeys(problems))


def blueprints_type(blueprint: Blueprint, name: str) -> str | None:
    """返回业务字段类型；不存在返回 None。"""

    for spec in _business_fields(blueprint):
        if spec.name == name:
            return spec.type
    return None


def business_field_specs(blueprint: Blueprint) -> list[FieldSpec]:
    """返回业务字段（排除主键）——供生成器/门禁复用。"""

    return _business_fields(blueprint)


# ---------------------------------------------------------------------------
# json 蓝图块
# ---------------------------------------------------------------------------
def _extract_json_payload(text: str) -> dict[str, Any] | None:
    """从文本中提取蓝图 json：优先「蓝图」章节，其次包含 entity/kind 的 json 块。"""

    for match in _JSON_FENCE_RE.finditer(text):
        block = match.group("body").strip()
        language = (match.group("lang") or "").strip().lower()
        if language not in ("", "json"):
            continue
        if not block.startswith("{"):
            continue
        try:
            payload = json.loads(block)
        except json.JSONDecodeError:
            continue
        if not isinstance(payload, dict):
            continue
        heading_zone = text[max(0, match.start() - 400) : match.start()]
        looks_like_blueprint = any(key in payload for key in ("entity", "operations", "modules", "kind", "storage"))
        if "蓝图" in heading_zone or looks_like_blueprint:
            if isinstance(payload.get("blueprint"), dict):
                return payload["blueprint"]
            return payload
    return None


def _blueprint_from_mapping(payload: dict[str, Any]) -> Blueprint:
    """把蓝图 json dict 转成 Blueprint（嵌套结构逐层转换，未知键忽略）。"""

    blueprint = Blueprint()
    blueprint.name = str(payload.get("name") or payload.get("project") or "app")
    blueprint.kind = _normalize_kind(str(payload.get("kind") or "crud-cli"))
    default_storage = "sqlite" if blueprint.kind == "http-json-api" else "json"
    blueprint.storage = str(payload.get("storage") or default_storage)

    entity_payload = payload.get("entity")
    blueprint.entity = _entity_from_mapping(entity_payload if isinstance(entity_payload, dict) else {})

    raw_operations = payload.get("operations") or []
    if isinstance(raw_operations, list):
        blueprint.operations = [_operation_from_mapping(item) for item in raw_operations if isinstance(item, dict)]
    cli_payload = payload.get("cli")
    if isinstance(cli_payload, dict):
        blueprint.cli = CLISpec(
            prog=str(cli_payload.get("prog") or blueprint.name),
            entry=str(cli_payload.get("entry") or "main.py"),
            commands=[str(item) for item in (cli_payload.get("commands") or [])],
            selftest=bool(cli_payload.get("selftest", True)),
        )
    modules_payload = payload.get("modules")
    if isinstance(modules_payload, dict):
        blueprint.modules = {
            _normalize_path(key): str(value) for key, value in modules_payload.items() if str(key).strip()
        }
    interfaces = payload.get("interfaces")
    if isinstance(interfaces, list):
        blueprint.interfaces = [str(item) for item in interfaces if str(item).strip()]
    for key in ("dependencies", "quality", "acceptance", "data_files", "warnings"):
        values = payload.get(key)
        if isinstance(values, list):
            setattr(blueprint, key, [str(item) for item in values if str(item).strip()])
    return blueprint


def _entity_from_mapping(payload: dict[str, Any]) -> EntitySpec:
    fields_payload = payload.get("fields") or []
    fields: list[FieldSpec] = []
    if isinstance(fields_payload, list):
        for item in fields_payload:
            if isinstance(item, dict):
                fields.append(_field_from_mapping(item))
            elif isinstance(item, str):
                parsed = _field_from_line(item)
                if parsed:
                    fields.append(parsed)
    name = str(payload.get("name") or "").strip()
    table = str(payload.get("table") or "").strip()
    if not name:
        name = "Item"
    if not table:
        table = _plural_snake(name)
    return EntitySpec(
        name=name,
        table=table,
        fields=fields,
        id_field=str(payload.get("id_field") or "id"),
    )


def _field_from_mapping(payload: dict[str, Any]) -> FieldSpec:
    name = str(payload.get("name") or "").strip()
    raw_type = str(payload.get("type") or "str").strip().lower()
    default = payload.get("default")
    return FieldSpec(
        name=name,
        type=_normalize_type(raw_type),
        required=bool(payload.get("required", default is None)),
        default=None if default is None else str(default),
        description=str(payload.get("description") or ""),
    )


def _operation_from_mapping(payload: dict[str, Any]) -> OperationSpec:
    name = str(payload.get("name") or "").strip().lower()
    return OperationSpec(
        name=name,
        command=str(payload.get("command") or name),
        args=[str(item) for item in (payload.get("args") or [])],
        opts=[str(item) for item in (payload.get("opts") or [])],
        field=str(payload.get("field") or ""),
        group_by=str(payload.get("group_by") or ""),
        description=str(payload.get("description") or ""),
    )


# ---------------------------------------------------------------------------
# markdown 推断
# ---------------------------------------------------------------------------
def _sections(text: str) -> dict[str, str]:
    """按标题切分章节：标题（去 markdown 修饰）-> 正文。"""

    sections: dict[str, str] = {}
    matches = list(_HEADING_RE.finditer(text)) + list(_BOLD_HEADING_RE.finditer(text))
    matches.sort(key=lambda match: match.start())
    for index, match in enumerate(matches):
        title = re.sub(r"[`*_#>]", "", match.group("title")).strip()
        start = match.end()
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        body = text[start:end].strip()
        if title:
            sections[title] = body
    return sections


def _find_section(sections: dict[str, str], keywords: Iterable[str]) -> str:
    """按章节标题关键词找正文（任意关键词命中即返回，保持章节顺序）。"""

    for title, body in sections.items():
        if any(keyword in title for keyword in keywords):
            return body
    return ""


def _infer_markdown(blueprint: Blueprint, text: str) -> None:
    """从 markdown 章节推断蓝图（尽力而为，全部信息不足都写入 warnings）。"""

    sections = _sections(text)
    title_match = re.search(r"^#\s+(.+?)\s*$", text, re.MULTILINE)
    title = title_match.group(1).strip() if title_match else ""
    blueprint.name = _slug_name(title or "app")
    blueprint.cli.prog = blueprint.name

    # 目录结构 -> modules
    modules_text = _find_section(sections, ("目录结构", "文件结构", "文件清单", "目录"))
    modules = _parse_modules(modules_text or text)
    if not modules:
        modules = _parse_modules(_find_section(sections, ("交付物", "文件")))
    blueprint.modules = modules
    if not modules:
        blueprint.warnings.append("未解析到目录结构（modules 为空）：请补充「目录结构」或蓝图 json")
    if modules:
        entry_candidates = [path for path, role in modules.items() if role == "entry"]
        if entry_candidates:
            blueprint.cli.entry = entry_candidates[0]

    # 实体字段
    fields_text = _find_section(sections, ("实体字段", "数据字段", "字段"))
    fields = _parse_fields(fields_text) if fields_text else []
    blueprint.interfaces = _parse_interfaces_section(text)
    entity_name = ""
    name_match = re.search(r"实体(?:名|名称)?\s*[：:]\s*([A-Za-z][A-Za-z0-9_]*)", fields_text or text)
    if name_match:
        entity_name = name_match.group(1)
    if not entity_name:
        entity_name = _camel_from_name(blueprint.name)
    if not fields:
        fields = _fields_from_interfaces(text)
        if fields:
            blueprint.warnings.append("未解析到「实体字段」章节：已从「公开接口」的 add_* 参数推断字段")
    if not fields:
        fields = [FieldSpec(name="name", type="str"), FieldSpec(name="value", type="int")]
        blueprint.warnings.append("未解析到任何字段：使用默认字段 name(str)/value(int)")
    table_match = re.search(r"(?:表名|数据表|table)\s*[：:]\s*([A-Za-z][A-Za-z0-9_]*)", fields_text or text)
    blueprint.entity = EntitySpec(
        name=entity_name,
        table=table_match.group(1) if table_match else _plural_snake(entity_name),
        fields=fields,
        id_field="id",
    )
    if not any(spec.name == "id" for spec in fields):
        blueprint.entity.fields.insert(0, FieldSpec(name="id", type="int", description="主键"))

    # 操作
    operations_text = _find_section(sections, ("操作", "子命令", "命令", "功能"))
    blueprint.operations = _parse_operations(operations_text, text, blueprint)
    if not blueprint.operations:
        blueprint.warnings.append("未解析到操作：默认生成 add/list 两个操作")
        blueprint.operations = [OperationSpec(name="add"), OperationSpec(name="list")]

    # CLI 命令
    if not blueprint.cli.commands:
        blueprint.cli.commands = [op.command or op.name for op in blueprint.operations]
    if not blueprint.cli.entry:
        blueprint.cli.entry = "main.py"
    blueprint.cli.selftest = True

    # 存储 / kind / 依赖 / 验收
    storage = _infer_storage(text)
    blueprint.storage = storage
    kind = _infer_kind(text, storage)
    blueprint.kind = kind
    blueprint.dependencies = _parse_dependencies(_find_section(sections, ("依赖", "环境")))
    blueprint.acceptance = _parse_bullet_lines(_find_section(sections, ("成功标准", "验收标准", "验收")))
    blueprint.quality = _parse_bullet_lines(_find_section(sections, ("质量", "硬约束", "约束")))
    if blueprint.dependencies:
        blueprint.warnings.append(f"检测到依赖声明: {', '.join(blueprint.dependencies)}（生成器只保证标准库可运行）")


def _parse_modules(text: str) -> dict[str, str]:
    """从目录结构文本解析 ``文件路径 -> 角色``（稳定顺序、去重）。"""

    modules: dict[str, str] = {}
    for raw_line in (text or "").splitlines():
        line = raw_line.strip().strip("`").strip()
        line = re.sub(r"^[-*+\d.、)\s]+", "", line).strip()
        if not line:
            continue
        inline_paths = _INLINE_PATH_RE.findall(line)
        candidate = inline_paths[0] if inline_paths else line
        candidate = candidate.strip().strip("`").replace("\\", "/")
        if candidate.startswith("./"):
            candidate = candidate[2:]
        if not _PATH_RE.match(candidate):
            continue
        name = candidate.rsplit("/", 1)[-1]
        role = _ROLE_BY_NAME.get(name)
        if role is None and name.startswith("test_") and name.endswith(".py"):
            role = "test_store" if "store" in name else "test_cli"
        if role is None and candidate.endswith(".py"):
            role = "source"
        if role is None:
            continue
        modules[candidate] = role
    return modules


def _parse_fields(text: str) -> list[FieldSpec]:
    """从「实体字段」文本解析字段（支持列表/表格/``name: type`` 三种写法）。"""

    fields: list[FieldSpec] = []
    seen: set[str] = set()
    for raw_line in (text or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if re.match(r"^[-+|:\s]+$", line):
            continue
        spec = _field_from_line(line)
        if spec is None or spec.name in seen or spec.name in ("字段", "field", "名称", "name字段"):
            continue
        seen.add(spec.name)
        fields.append(spec)
    return fields


def _field_from_line(line: str) -> FieldSpec | None:
    """单行字段解析：返回 FieldSpec 或 None。"""

    text = line.strip().strip("`").strip()
    text = re.sub(r"^[-*+\d.、)\s]+", "", text).strip()
    if not text:
        return None
    # 表格行：| name | type | 必填 | 说明 |
    if text.startswith("|"):
        cells = [cell.strip() for cell in text.strip("|").split("|")]
        if len(cells) < 2:
            return None
        name = cells[0].strip("` ")
        raw_type = cells[1].strip("` ").lower()
        if not _IDENT_RE.match(name or "") or raw_type in ("type", "类型", "字段类型") or set(raw_type) <= {"-", ":"}:
            return None
        requirement = cells[2].strip().lower() if len(cells) > 2 else ""
        rest = " ".join(cells[3:]) if len(cells) > 3 else ""
        spec = _make_field(name, raw_type, rest)
        if spec is not None and requirement:
            if requirement in ("否", "可选", "optional", "false", "no", "n", "0"):
                spec.required = False
            elif requirement in ("是", "必填", "required", "true", "yes", "y", "1"):
                spec.required = True
        return spec
    # 列表/普通行：name: type / name(type)
    match = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)\s*(?:[：:]\s*([A-Za-z\u4e00-\u9fff]+)|\(([^)]*)\))(.*)$", text)
    if not match:
        return None
    name = match.group(1)
    raw_type = (match.group(2) or match.group(3) or "str").strip().lower()
    return _make_field(name, raw_type, match.group(4) or "")


def _make_field(name: str, raw_type: str, rest: str) -> FieldSpec | None:
    normalized = _normalize_type(raw_type)
    if normalized == "" and raw_type not in _TYPE_ALIASES:
        return None
    text = f"{raw_type} {rest}".lower()
    required = True
    if any(word in text for word in ("可选", "optional", "非必填", "required=false", "required: false")):
        required = False
    if any(word in text for word in ("必填", "required=true", "required: true")):
        required = True
    default: str | None = None
    default_match = re.search(
        r"(?:默认值?|default)\s*[=：:]?\s*(\"[^\"]*\"|'[^']*'|[^\s,，;；|]+)", rest or "", re.IGNORECASE
    )
    if default_match:
        raw_default = default_match.group(1).strip()
        if raw_default[:1] in ("'", '"'):
            raw_default = raw_default[1:-1]
        default = "" if raw_default in ("''", '""') else raw_default
        required = False
    return FieldSpec(
        name=name,
        type=normalized,
        required=required,
        default=default,
        description=(rest or "").strip()[:120],
    )


def _fields_from_interfaces(text: str) -> list[FieldSpec]:
    """从「公开接口」的 add_* 函数签名推断字段（无实体字段章节时的兜底）。"""

    section = ""
    for match in re.finditer(r"(?s)##\s+(公开接口|接口|API).*?(?=\n##\s|\Z)", text):
        section = match.group(0)
        break
    source = section or text
    for match in re.finditer(r"def\s+add_[A-Za-z0-9_]*\s*\(([^)]*)\)", source):
        params = _split_params(match.group(1))
        fields: list[FieldSpec] = []
        for index, (param, default) in enumerate(params):
            if index == 0 and param in ("store", "repository", "repo", "db", "path"):
                continue
            fields.append(
                FieldSpec(
                    name=param,
                    type="str" if default is not None else "str",
                    required=default is None,
                    default=default,
                )
            )
        if fields:
            return fields
    return []


def _parse_interfaces_section(text: str) -> list[str]:
    """解析「公开接口」章节里的 def/class 签名与 ``# 文件路径`` 归属标记。"""

    section = ""
    for match in re.finditer(r"(?s)##\s+(公开接口|接口|API).*?(?=\n##\s|\Z)", text):
        section = match.group(0)
        break
    if not section:
        return []
    lines: list[str] = []
    for raw_line in section.splitlines():
        line = raw_line.strip()
        if line.startswith(("def ", "class ")):
            lines.append(line)
        elif line.startswith("# ") and not line.startswith("##"):
            lines.append(line)
    return lines


def _parse_operations(operations_text: str, full_text: str, blueprint: Blueprint) -> list[OperationSpec]:
    """从操作/命令行章节解析操作（名称 + 参数/汇总字段推断）。"""

    business = [spec.name for spec in _business_fields(blueprint)]
    field_types = {spec.name: spec.type for spec in _business_fields(blueprint)}
    numeric = [name for name, type_name in field_types.items() if type_name in ("int", "float")]
    located: dict[str, OperationSpec] = {}
    candidates = f"{operations_text}\n{_find_section(_sections(full_text), ('命令', '用法'))}\n{_find_section(_sections(full_text), ('预期结果', '目标'))}"

    # 1) 显式英文操作 + 可选括号参数
    for match in re.finditer(
        r"(?<![\w-])(add|create|list|get|read|update|edit|delete|remove|search|find|sum|summary|report)(?:\s*\(([^)]*)\))?(?![\w-])",
        candidates,
        re.IGNORECASE,
    ):
        raw_name = match.group(1).lower()
        name = canonical_operation(raw_name)
        if name in located:
            continue
        args: list[str] = []
        if match.group(2):
            args = [item.strip() for item in re.split(r"[,，\s]+", match.group(2)) if item.strip()]
            args = [item for item in args if item in business]
        description = ""
        line = _line_of(candidates, match.start())
        description_match = re.search(r"[（(]([^（）()]{1,40})[）)]\s*$", line.strip())
        if description_match:
            description = description_match.group(1)
        operation = _build_operation(name, business, field_types, args, description, candidates)
        operation.command = raw_name if raw_name != name else operation.command
        located[name] = operation

    # 2) 中文操作词兜底（只扫需求描述段，避免把命令示例里的字段值当操作）
    description_text = "\n".join(
        _find_section(_sections(full_text), keywords) for keywords in (("目标",), ("预期结果",), ("功能",), ("操作",), ("子命令",))
    )
    for word, name in _OPERATION_WORDS:
        if name in located:
            continue
        if word in description_text:
            located[name] = _build_operation(name, business, field_types, [], "", candidates)

    return [located[name] for name in KNOWN_OPERATIONS if name in located]


def _build_operation(
    name: str,
    business: list[str],
    field_types: dict[str, str],
    args: list[str],
    description: str,
    candidates: str,
) -> OperationSpec:
    """按操作名补齐 args/opts/field/group_by 默认值。"""

    operation = OperationSpec(name=name, command=name, description=description)
    numeric = [field for field, type_name in field_types.items() if type_name in ("int", "float")]
    if name == "add":
        operation.args = list(args or business)
    elif name in ("get", "delete"):
        operation.opts = ["id"]
    elif name == "update":
        operation.args = list(args or business)
        operation.opts = ["id"]
    elif name == "search":
        operation.opts = ["keyword"]
    elif name in ("sum", "report"):
        group = ""
        group_match = re.search(
            rf"{name}\s*(?:命令|operation)?[^\n]*?--group-by\s+([A-Za-z_][A-Za-z0-9_]*)", candidates
        )
        if group_match:
            group = group_match.group(1)
        if not group:
            strings = [field for field, type_name in field_types.items() if type_name == "str"]
            group = strings[0] if strings else ""
        field = ""
        field_match = re.search(
            rf"{name}\s*(?:命令|operation)?[^\n]*?--(?:field|sum-field)\s+([A-Za-z_][A-Za-z0-9_]*)", candidates
        )
        if field_match:
            field = field_match.group(1)
        if not field:
            field = numeric[0] if numeric else ""
        operation.field = field
        operation.group_by = group
    return operation


def _infer_storage(text: str) -> str:
    lowered = (text or "").lower()
    if "sqlite" in lowered or "数据库" in text:
        return "sqlite"
    if re.search(r"\.csv\b|csv", lowered):
        return "csv"
    return "json"


def _infer_kind(text: str, storage: str) -> str:
    lowered = (text or "").lower()
    if "http-json-api" in lowered or "http_json_api" in lowered:
        return "http-json-api"
    http_words = ("http.server", "http api", "json api", "rest api", "http接口", "http 接口")
    if any(word in lowered for word in http_words) or (
        "http" in lowered and ("server" in lowered or "api" in lowered)
    ):
        return "http-json-api"
    if "data-report" in lowered or "data_report" in lowered:
        return "data-report"
    report_words = ("报告", "报表", "聚合", "统计分析", "分组统计")
    if storage == "csv" and any(word in text for word in report_words):
        return "data-report"
    if "scaffold" in lowered:
        return "scaffold"
    return "crud-cli"


def _parse_dependencies(text: str) -> list[str]:
    dependencies: list[str] = []
    for raw_line in (text or "").splitlines():
        line = re.sub(r"^[-*+\d.、)\s]+", "", raw_line.strip())
        if not line:
            continue
        if any(word in line for word in ("仅使用标准库", "无第三方", "标准库", "stdlib")):
            continue
        for token in re.split(r"[,，、;；\s]+", line):
            token = token.strip().strip("`")
            if token and _IDENT_RE.match(token.replace("-", "_")) and token.lower() not in ("and", "or", "the"):
                dependencies.append(token)
    return list(dict.fromkeys(dependencies))


def _parse_bullet_lines(text: str) -> list[str]:
    items: list[str] = []
    for raw_line in (text or "").splitlines():
        line = re.sub(r"^[-*+\d.、)\s]+", "", raw_line.strip())
        if line:
            items.append(line[:160])
    return items


def _cross_check_with_text(blueprint: Blueprint, text: str) -> list[str]:
    """json 蓝图与 markdown 文本的一致性提示（只产生 warnings，不改变蓝图）。"""

    warnings: list[str] = []
    interface_section = ""
    for match in re.finditer(r"(?s)##\s+(公开接口|接口|API).*?(?=\n##\s|\Z)", text):
        interface_section = match.group(0)
        break
    if interface_section and not blueprint.interfaces:
        warnings.append("SPEC 有「公开接口」章节但蓝图 json 未声明 interfaces：按 operations 推断服务函数名")
    if interface_section:
        for name in re.findall(r"def\s+([A-Za-z_][A-Za-z0-9_]*)", interface_section):
            if name.startswith(("add_", "list_", "get_", "update_", "delete_", "search_")) or name == "summarize":
                continue
            warnings.append(f"公开接口 {name} 不在生成器契约命名约定内（可能无法生成）")
    if "sqlite" in (text or "").lower() and blueprint.storage != "sqlite":
        warnings.append("SPEC 提到 sqlite 但蓝图 storage 不是 sqlite：以蓝图为准")
    return warnings


# ---------------------------------------------------------------------------
# 收尾归一化
# ---------------------------------------------------------------------------
def _finalize_blueprint(blueprint: Blueprint) -> Blueprint:
    """归一化枚举/默认值/命令列表（不改变用户显式声明的有效字段）。"""

    blueprint.kind = _normalize_kind(blueprint.kind)
    default_storage = "sqlite" if blueprint.kind == "http-json-api" else "json"
    blueprint.storage = (blueprint.storage or default_storage).strip().lower()
    blueprint.name = str(blueprint.name or "app").strip()
    blueprint.cli.prog = str(blueprint.cli.prog or blueprint.name)
    blueprint.cli.entry = _normalize_path(blueprint.cli.entry or "main.py")
    blueprint.modules = {_normalize_path(path): str(role) for path, role in blueprint.modules.items()}

    # 实体字段：过滤空名/去重（保留原顺序）
    seen: set[str] = set()
    fields: list[FieldSpec] = []
    for spec in blueprint.entity.fields:
        name = (spec.name or "").strip()
        if not name or name in seen:
            continue
        seen.add(name)
        fields.append(
            FieldSpec(
                name=name,
                type=_normalize_type(spec.type or "str") or "str",
                required=bool(spec.required),
                default=spec.default,
                description=spec.description,
            )
        )
    blueprint.entity.fields = fields
    blueprint.entity.name = blueprint.entity.name or _camel_from_name(blueprint.name)
    blueprint.entity.table = blueprint.entity.table or _plural_snake(blueprint.entity.name)
    blueprint.entity.id_field = blueprint.entity.id_field or "id"

    # 操作：规范化别名 + 去重 + command 缺省
    operations: list[OperationSpec] = []
    seen_ops: set[str] = set()
    for operation in blueprint.operations:
        raw_name = (operation.name or "").strip().lower()
        name = canonical_operation(raw_name)
        command = (operation.command or raw_name or name).strip()
        if not name or name in seen_ops:
            continue
        seen_ops.add(name)
        operation.name = name
        operation.command = command
        if name == "add" and not operation.args:
            operation.args = [spec.name for spec in blueprint.entity.fields if spec.name != blueprint.entity.id_field]
        if name in ("sum", "report"):
            numeric = [spec.name for spec in blueprint.entity.fields if spec.type in ("int", "float")]
            if not operation.field and numeric:
                operation.field = numeric[0]
            if not operation.group_by:
                strings = [spec.name for spec in blueprint.entity.fields if spec.type == "str"]
                operation.group_by = strings[0] if strings else ""
        operations.append(operation)
    blueprint.operations = operations

    if not blueprint.cli.commands:
        blueprint.cli.commands = [operation.command or operation.name for operation in operations]
    return blueprint


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------
def _business_fields(blueprint: Blueprint) -> list[FieldSpec]:
    id_field = blueprint.entity.id_field or "id"
    return [spec for spec in blueprint.entity.fields if spec.name != id_field]


def _normalize_type(raw: str) -> str:
    text = str(raw or "").strip().lower().strip("`")
    if text in _TYPE_ALIASES:
        return _TYPE_ALIASES[text]
    for alias, normalized in _TYPE_ALIASES.items():
        if alias and alias in text:
            return normalized
    return "str" if text else ""


def _normalize_kind(raw: str) -> str:
    text = str(raw or "").strip().lower().replace("_", "-")
    if text in ("crud", "cli", "crudcli", "crud-cli"):
        return "crud-cli"
    if text in ("report", "data-report", "data-report-cli", "datareport"):
        return "data-report"
    if text in ("http", "http-api", "json-api", "http-json-api", "httpjsonapi", "rest-api", "restful-api", "api"):
        return "http-json-api"
    if text == "scaffold":
        return "scaffold"
    return text or "crud-cli"


def _normalize_path(path: str) -> str:
    return str(path or "").strip().replace("\\", "/").lstrip("./")


def _slug_name(raw: str) -> str:
    text = re.sub(r"[^\w\s-]", " ", str(raw or ""), flags=re.UNICODE).strip().lower()
    text = re.sub(r"[\s_]+", "-", text)
    text = re.sub(r"-+", "-", text).strip("-")
    return text[:60] or "app"


def _camel_from_name(name: str) -> str:
    parts = [part for part in re.split(r"[^A-Za-z0-9]+", str(name or "")) if part]
    if not parts:
        return "Item"
    parts = [part for part in parts if part.lower() not in ("cli", "app", "tool", "system")]
    if not parts:
        return "Item"
    return "".join(part[:1].upper() + part[1:].lower() for part in parts)


def _plural_snake(name: str) -> str:
    snake = re.sub(r"(?<!^)(?=[A-Z])", "_", str(name or "item")).lower()
    snake = re.sub(r"[^a-z0-9_]+", "_", snake).strip("_") or "item"
    return snake if snake.endswith("s") else f"{snake}s"


def _split_params(text: str) -> list[tuple[str, str | None]]:
    """拆函数参数列表：返回 [(name, default_source_or_None)]。"""

    params: list[tuple[str, str | None]] = []
    for raw in _split_top_level(text):
        item = raw.strip()
        if not item or item in ("*", "/"):
            continue
        if "=" in item:
            name, _, default = item.partition("=")
            params.append((name.strip(), default.strip()))
        else:
            params.append((item.strip(), None))
    return params


def _split_top_level(text: str) -> list[str]:
    """按顶层逗号拆分（忽略括号/字符串里的逗号）。"""

    parts: list[str] = []
    current: list[str] = []
    depth = 0
    quote = ""
    for char in str(text or ""):
        if quote:
            current.append(char)
            if char == quote:
                quote = ""
            continue
        if char in ("'", '"'):
            quote = char
            current.append(char)
            continue
        if char in "([{":
            depth += 1
        elif char in ")]}":
            depth = max(0, depth - 1)
        if char == "," and depth == 0:
            parts.append("".join(current))
            current = []
            continue
        current.append(char)
    if current:
        parts.append("".join(current))
    return parts


def _line_of(text: str, index: int) -> str:
    start = text.rfind("\n", 0, index) + 1
    end = text.find("\n", index)
    return text[start:] if end == -1 else text[start:end]


__all__ = [
    "SUPPORTED_KINDS",
    "SUPPORTED_STORAGE",
    "KNOWN_OPERATIONS",
    "parse_blueprint",
    "validate_blueprint",
    "business_field_specs",
    "blueprints_type",
]
