"""预验证的代码模板（生成内容全部确定性：无时间戳/随机数/外部状态）。

角色（role）约定（见 ``dah.demo`` 蓝图 modules 与 Lead 执行层约定）：
- ``init``       : 包 ``__init__.py``（只放 docstring/版本，禁止 import 未生成模块）
- ``models``     : 实体字段常量 + 类型转换 + 行校验
- ``store``      : ``JsonStore`` / ``CsvStore``（缺失=空、原子写、id=max+1、list/get/create/update/delete）
- ``service``    : 业务函数（薄封装 store，签名与 ``Blueprint.interfaces`` 一致）
- ``cli``        : argparse 子命令 + ``build_parser()`` + ``main(argv) -> int``（--help 退出码 0）
- ``entry``      : ``main.py``（调用 cli.main）
- ``test_store`` : pytest（tmp_path 注入 store 路径）
- ``test_cli``   : pytest（capsys + main([...]) 断言返回码）
- ``readme``     : README.md
- ``run_bat``    : run.bat（python main.py 调用）
- ``report``     : data-report 的 CSV 聚合报告模块
- ``test_report``: data-report 的 pytest
- ``data``       : data-report 的示例 CSV

本模块只负责“把一个文件渲染成真实可运行源码”，不做文件落盘（由 runner 负责）。
"""

from __future__ import annotations

import ast
import json
import posixpath
import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from ..schemas import Blueprint, FieldSpec, OperationSpec
from .blueprint import (
    STORAGE_BY_KIND,
    SUPPORTED_KINDS,
    SUPPORTED_STORAGE,
    business_field_specs,
    canonical_operation,
)

#: 标准操作顺序（CLI/测试生成顺序，保证确定性）。
OPERATION_ORDER: tuple[str, ...] = ("add", "list", "get", "update", "delete", "search", "sum", "report")
#: 每个模块角色允许的文件扩展名。
_ROLE_SUFFIXES: dict[str, tuple[str, ...]] = {
    "init": (".py",),
    "models": (".py",),
    "store": (".py",),
    "service": (".py",),
    "api": (".py",),
    "handlers": (".py",),
    "web_html": (".html",),
    "web_css": (".css",),
    "web_js": (".js",),
    "cli": (".py",),
    "entry": (".py",),
    "report": (".py",),
    "test_store": (".py",),
    "test_service": (".py",),
    "test_api": (".py",),
    "test_cli": (".py",),
    "test_report": (".py",),
    "readme": (".md",),
    "run_bat": (".bat",),
    "data": (".csv",),
}
#: 按字段名固定的示例值（第 0/1 条记录），保证生成内容确定。
_SAMPLES: dict[str, tuple[str, str]] = {
    "title": ("写报告", "第二项任务"),
    "date": ("2026-01-01", "2026-01-02"),
    "category": ("food", "travel"),
    "amount": ("23", "5"),
    "note": ("午餐", "晚餐"),
    "status": ("todo", "doing"),
    "due": ("2026-02-01", "2026-03-01"),
    "priority": ("3", "1"),
    "name": ("示例名称", "第二个名称"),
    "value": ("10", "20"),
    "region": ("华东", "华南"),
}

#: 设计系统不可用时的内置兜底 tokens（保证离线/无 design 模块也能生成可看页面）。
FALLBACK_PALETTE: dict[str, str] = {
    "background": "#0b1220",
    "surface": "#111a2b",
    "text": "#e8eefc",
    "muted": "#9fb0cd",
    "primary": "#2f6fed",
    "accent": "#2ea043",
    "border": "#24324d",
    "on_primary": "#ffffff",
    "on_accent": "#04130a",
}
FALLBACK_FONTS: dict[str, str] = {
    "heading": '"Segoe UI", "PingFang SC", "Noto Sans SC", system-ui, sans-serif',
    "body": '"Segoe UI", "PingFang SC", "Noto Sans SC", system-ui, sans-serif',
    "google_fonts_url": "",
}
#: palette 必须覆盖的变量键（与设计系统契约一致）。
PALETTE_KEYS: tuple[str, ...] = (
    "background",
    "surface",
    "text",
    "muted",
    "primary",
    "accent",
    "border",
    "on_primary",
    "on_accent",
)


class TemplateError(ValueError):
    """模板无法为蓝图渲染出真实可运行代码（能力边界，不写占位内容）。"""


# ---------------------------------------------------------------------------
# 蓝图派生信息
# ---------------------------------------------------------------------------
def business_fields(blueprint: Blueprint) -> list[FieldSpec]:
    """业务字段（排除主键，保持蓝图声明顺序）。"""

    return business_field_specs(blueprint)


def field_type_map(blueprint: Blueprint) -> dict[str, str]:
    """业务字段名 -> 规范化类型。"""

    return {spec.name: spec.type for spec in business_fields(blueprint)}


def role_paths(blueprint: Blueprint, role: str) -> list[str]:
    """返回某角色对应的全部模块路径（稳定顺序）。"""

    return [path for path, item_role in blueprint.modules.items() if item_role == role]


def role_path(blueprint: Blueprint, role: str) -> str:
    """返回某角色的首个模块路径；不存在返回空串。"""

    paths = role_paths(blueprint, role)
    return paths[0] if paths else ""


def package_name(blueprint: Blueprint) -> str:
    """推断包名：``expense_cli/__init__.py`` -> ``expense_cli``；扁平布局返回空串。"""

    init_path = role_path(blueprint, "init")
    if init_path and "/" in init_path:
        return init_path.rsplit("/", 1)[0].split("/")[0]
    models_path = role_path(blueprint, "models")
    if models_path and "/" in models_path:
        return models_path.split("/")[0]
    return ""


def module_name(blueprint: Blueprint, role: str) -> str:
    """返回角色对应的点分模块名（不含包前缀）。"""

    path = role_path(blueprint, role)
    if not path:
        return ""
    package = package_name(blueprint)
    segments = path.split("/")
    if package and segments[0] == package:
        segments = segments[1:]
    stem = "/".join(segments)
    if stem.endswith(".py"):
        stem = stem[:-3]
    return stem.replace("/", ".")


def absolute_module(blueprint: Blueprint, role: str) -> str:
    """返回绝对导入用的模块名（含包前缀）。"""

    package = package_name(blueprint)
    module = module_name(blueprint, role)
    return f"{package}.{module}" if package and module else module


def _import_line(blueprint: Blueprint, role: str, names: str) -> str:
    """包内相对导入；扁平布局用绝对导入。"""

    module = module_name(blueprint, role)
    if package_name(blueprint):
        return f"from .{module} import {names}"
    return f"from {module} import {names}"


def _absolute_import_line(blueprint: Blueprint, role: str, names: str) -> str:
    """包外（tests/entry）绝对导入。"""

    module = absolute_module(blueprint, role)
    return f"from {module} import {names}"


# ---------------------------------------------------------------------------
# 按“当前文件所在包”计算 import（嵌套包/多实例角色的关键）
# ---------------------------------------------------------------------------
def _norm_path(path: str) -> str:
    """规范化模块路径（统一正斜杠、去 ./）。"""

    text = str(path or "").replace("\\", "/").strip()
    while text.startswith("./"):
        text = text[2:]
    return text


def _path_directory(path: str) -> str:
    """返回模块文件所在目录（posix 风格，根目录为 ``""``）。"""

    normalized = _norm_path(path)
    return posixpath.dirname(normalized)


def _path_stem(path: str) -> str:
    """返回模块文件名（不含 .py；``__init__.py`` 返回 ``__init__``）。"""

    name = posixpath.basename(_norm_path(path))
    return name[:-3] if name.endswith(".py") else name


def _dotted_module_for_path(path: str) -> str:
    """模块文件绝对点分名（``app/sub/models.py`` -> ``app.sub.models``）。"""

    normalized = _norm_path(path)
    if not normalized:
        return ""
    segments = normalized.split("/")
    if segments[-1] in ("__init__.py", "__main__.py"):
        segments = segments[:-1]
    else:
        segments[-1] = segments[-1][:-3] if segments[-1].endswith(".py") else segments[-1]
    return ".".join(segment for segment in segments if segment)


def _target_path_for_file(blueprint: Blueprint, current_path: str, role: str) -> str:
    """给当前文件找同目录的目标角色文件；找不到时回退该角色首个路径。"""

    directory = _path_directory(current_path)
    for path, item_role in blueprint.modules.items():
        if str(item_role) == role and _path_directory(path) == directory:
            return _norm_path(path)
    return _norm_path(role_path(blueprint, role))


def _absolute_import_for_path(target_path: str, names: str) -> str:
    """根目录文件（main.py/tests）用绝对导入。"""

    module = _dotted_module_for_path(target_path)
    if not module:
        return f"# TODO 缺少模块路径: {names}"
    return f"from {module} import {names}"


def _import_for_file(blueprint: Blueprint, current_path: str, role: str, names: str) -> str:
    """按当前文件所在包计算兄弟/跨包 import（修复嵌套包相对导入错误）。

    - 同目录：``from .models import ...``
    - 同包不同目录：``from ..other.models import ...``（按当前 package 深度计算点数）
    - 根目录文件（无包）：绝对导入
    """

    target = _target_path_for_file(blueprint, current_path, role)
    if not target:
        return _import_line(blueprint, role, names)
    current_dir = _path_directory(current_path)
    if not current_dir:
        return _absolute_import_for_path(target, names)
    current_parts = [part for part in current_dir.split("/") if part]
    target_parts = [part for part in _path_directory(target).split("/") if part]
    common = 0
    while common < min(len(current_parts), len(target_parts)) and current_parts[common] == target_parts[common]:
        common += 1
    # relative import 的一个点 = 当前 package；每上一级加一个点
    dots = (len(current_parts) - common) + 1
    module_parts = target_parts[common:] + [_path_stem(target)]
    module = ".".join(part for part in module_parts if part)
    return f"from {'.' * dots}{module} import {names}"


def default_data_filename(blueprint: Blueprint) -> str:
    """默认数据文件名（JSON/CSV）：与 SPEC 假设「当前目录下表名文件」一致。"""

    table = (blueprint.entity.table or "items").strip() or "items"
    return f"{table}.json" if (blueprint.storage or "json") != "csv" else f"{table}.csv"


def store_class_name(blueprint: Blueprint) -> str:
    """存储类名：json -> JsonStore；csv -> CsvStore；sqlite -> SqliteStore。"""

    storage = (blueprint.storage or "json").strip().lower()
    if storage == "csv":
        return "CsvStore"
    if storage == "sqlite":
        return "SqliteStore"
    return "JsonStore"


def singular_name(blueprint: Blueprint) -> str:
    """实体单数小写（Expense -> expense；TaskItem -> task_item）。"""

    name = re.sub(r"(?<!^)(?=[A-Z])", "_", blueprint.entity.name or "item").lower()
    name = re.sub(r"[^a-z0-9_]+", "_", name).strip("_") or "item"
    return name


def plural_name(blueprint: Blueprint) -> str:
    """实体复数小写（expense -> expenses；已是复数则不变）。"""

    singular = singular_name(blueprint)
    if singular.endswith("s"):
        return singular
    if singular.endswith("y") and len(singular) > 1 and singular[-2] not in "aeiou":
        return f"{singular[:-1]}ies"
    return f"{singular}s"


def numeric_fields(blueprint: Blueprint) -> list[str]:
    """数值字段（sum/report 用）。"""

    return [spec.name for spec in business_fields(blueprint) if spec.type in ("int", "float")]


def string_fields(blueprint: Blueprint) -> list[str]:
    """字符串字段（search 用）。"""

    return [spec.name for spec in business_fields(blueprint) if spec.type == "str"]


# ---------------------------------------------------------------------------
# 表达式/字面量渲染
# ---------------------------------------------------------------------------
def _literal(value: Any, type_name: str) -> str:
    """把值渲染成目标类型的 Python 字面量源码（确定性）。"""

    raw = "" if value is None else str(value)
    if type_name == "int":
        try:
            return str(int(raw.strip()))
        except (TypeError, ValueError):
            return "0"
    if type_name == "float":
        try:
            return f'Decimal("{Decimal(raw.strip())}")'
        except (InvalidOperation, ValueError):
            return 'Decimal("0")'
    if type_name == "bool":
        return "True" if raw.strip().lower() in ("1", "true", "yes", "y", "是", "on") else "False"
    return repr(raw)


def _schema_literal(value: Any) -> str:
    """字段默认值渲染（int/float/bool 按类型，str 加引号）。"""

    return repr("" if value is None else str(value))


def _sample_value(spec: FieldSpec, index: int) -> str:
    """示例值原始字符串（用于生成测试/自检数据）。"""

    pair = _SAMPLES.get(spec.name)
    if pair:
        return pair[min(index, 1)]
    if spec.type == "int":
        return ("1", "2")[min(index, 1)]
    if spec.type == "float":
        return ("1.5", "2.5")[min(index, 1)]
    if spec.type == "bool":
        return ("true", "false")[min(index, 1)]
    return ("示例", "示例2")[min(index, 1)]


def sample_literal(spec: FieldSpec, index: int = 0) -> str:
    """示例值的 Python 字面量源码。"""

    return _literal(_sample_value(spec, index), spec.type)


def sample_row(blueprint: Blueprint, index: int = 0) -> dict[str, str]:
    """一条示例记录的 ``字段 -> Python 字面量`` 映射。"""

    return {spec.name: sample_literal(spec, index) for spec in business_fields(blueprint)}


# ---------------------------------------------------------------------------
# 公开接口（Blueprint.interfaces）解析
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Signature:
    """一条 ``def`` 公开接口签名（ast 规范化后）。"""

    name: str
    params: tuple[tuple[str, str | None], ...]
    returns: str
    source: str

    @property
    def param_names(self) -> list[str]:
        return [name for name, _ in self.params]

    @property
    def business_params(self) -> list[tuple[str, str | None]]:
        """去掉首个 store 参数后的业务参数。"""

        return list(self.params[1:]) if self.params else []


def parse_interfaces(blueprint: Blueprint) -> dict[str, list[Signature]]:
    """解析 ``Blueprint.interfaces``：``{文件路径: [Signature]}``（文件路径规范化）。"""

    grouped: dict[str, list[Signature]] = {}
    current = ""
    for raw in blueprint.interfaces:
        line = str(raw or "").strip()
        if not line:
            continue
        if line.startswith("#"):
            current = line.lstrip("#").strip().replace("\\", "/").lstrip("./")
            grouped.setdefault(current, [])
            continue
        signature = _parse_signature(line)
        if signature is None:
            continue
        if not current and len(blueprint.modules) == 1:
            current = next(iter(blueprint.modules))
        grouped.setdefault(current, []).append(signature)
    return grouped


def _parse_signature(line: str) -> Signature | None:
    """用 ast 解析一行 ``def ...`` 签名；失败返回 None。"""

    text = line.strip()
    if not text.startswith("def "):
        return None
    parseable = text if text.endswith(":") else f"{text}:"
    try:
        tree = ast.parse(parseable + "\n    pass\n")
    except SyntaxError:
        return None
    node = tree.body[0] if tree.body else None
    if not isinstance(node, ast.FunctionDef):
        return None
    defaults: list[ast.expr | None] = [None] * (len(node.args.args) - len(node.args.defaults))
    defaults.extend(list(node.args.defaults))
    params: list[tuple[str, str | None]] = []
    for argument, default in zip(node.args.args, defaults):
        params.append((argument.arg, ast.unparse(default) if default is not None else None))
    for argument, default in zip(node.args.kwonlyargs, node.args.kw_defaults):
        params.append((argument.arg, ast.unparse(default) if default is not None else None))
    if node.args.vararg is not None:
        params.append((node.args.vararg.arg, "*"))
    if node.args.kwarg is not None:
        params.append((node.args.kwarg.arg, "**"))
    returns = ast.unparse(node.returns) if node.returns is not None else "dict"
    return Signature(name=node.name, params=tuple(params), returns=returns, source=text)


def service_signatures(blueprint: Blueprint) -> list[Signature]:
    """服务层公开函数签名：优先 ``interfaces``，缺失时按操作约定生成。"""

    service_file = role_path(blueprint, "service")
    grouped = parse_interfaces(blueprint)
    signatures = list(grouped.get(service_file, [])) if service_file else []
    if not signatures:
        # interfaces 没有归属标记时：把所有 def 行都归给 service
        headerless = list(grouped.get("", []))
        if headerless:
            signatures = headerless
    if not signatures:
        signatures = conventional_signatures(blueprint)
    return signatures


def conventional_signatures(blueprint: Blueprint) -> list[Signature]:
    """按 Lead 执行层命名约定生成服务函数签名（interfaces 缺失时兜底）。"""

    singular = singular_name(blueprint)
    plural = plural_name(blueprint)
    numeric = numeric_fields(blueprint)
    strings = string_fields(blueprint)
    signatures: list[Signature] = []
    for operation in _ordered_operations(blueprint):
        name = _operation_mode(operation)
        if name == "add":
            params: list[tuple[str, str | None]] = [("store", None)]
            by_name = {spec.name: spec for spec in business_fields(blueprint)}
            names = [item for item in (operation.args or []) if item in by_name]
            ordered_fields = [by_name[item] for item in names] if names else list(business_fields(blueprint))
            # Python 语法要求：无默认参数必须在有默认参数之前
            required_fields = [spec for spec in ordered_fields if not _has_default(spec)]
            defaulted_fields = [spec for spec in ordered_fields if _has_default(spec)]
            for spec in required_fields + defaulted_fields:
                default = _default_source(spec) if _has_default(spec) else None
                params.append((spec.name, default))
            signatures.append(Signature(name=f"add_{singular}", params=tuple(params), returns="dict", source=""))
        elif name == "list":
            signatures.append(
                Signature(name=f"list_{plural}", params=(("store", None),), returns="list[dict]", source="")
            )
        elif name == "get":
            signatures.append(
                Signature(name=f"get_{singular}", params=(("store", None), ("item_id", None)), returns="dict", source="")
            )
        elif name == "update":
            signatures.append(
                Signature(
                    name=f"update_{singular}",
                    params=(("store", None), ("item_id", None), ("fields", "**")),
                    returns="dict",
                    source="",
                )
            )
        elif name == "delete":
            signatures.append(
                Signature(
                    name=f"delete_{singular}",
                    params=(("store", None), ("item_id", None)),
                    returns="bool",
                    source="",
                )
            )
        elif name == "search":
            signatures.append(
                Signature(
                    name=f"search_{plural}",
                    params=(("store", None), ("keyword", None)),
                    returns="list[dict]",
                    source="",
                )
            )
        elif name == "sum":
            field_name = operation.field or (numeric[0] if numeric else "")
            group_by = operation.group_by or (strings[0] if strings else "")
            signatures.append(
                Signature(
                    name="summarize",
                    params=(("store", None), ("field", repr(field_name)), ("group_by", repr(group_by))),
                    returns="dict",
                    source="",
                )
            )
    return signatures


def _function_mode(name: str) -> str:
    """把服务函数名映射到操作模式（add/list/get/update/delete/search/sum）。"""

    text = str(name or "").strip().lower()
    if text in ("summarize", "summary", "stats") or text.startswith(("summarize", "summary_", "stats_")):
        return "sum"
    for prefix, mode in (
        ("add_", "add"),
        ("create_", "add"),
        ("list_", "list"),
        ("get_", "get"),
        ("read_", "get"),
        ("update_", "update"),
        ("delete_", "delete"),
        ("remove_", "delete"),
        ("search_", "search"),
        ("find_", "search"),
    ):
        if text.startswith(prefix):
            return mode
    return ""


def _operation_mode(operation: OperationSpec) -> str:
    """操作 -> 模式（先按别名归一，再按名称匹配）。"""

    name = canonical_operation(operation.name)
    if name == "report":
        return "sum"
    if name in ("add", "list", "get", "update", "delete", "search", "sum"):
        return name
    return ""


def _ordered_operations(blueprint: Blueprint) -> list[OperationSpec]:
    """按 OPERATION_ORDER 排序的操作列表（别名操作归一到规范模式）。"""

    order = {name: index for index, name in enumerate(OPERATION_ORDER)}
    return sorted(
        (operation for operation in blueprint.operations if operation),
        key=lambda operation: (
            order.get(canonical_operation(operation.name), len(order)),
            operation.command or operation.name,
        ),
    )


def _field_by_name(blueprint: Blueprint, name: str) -> FieldSpec | None:
    for spec in business_fields(blueprint):
        if spec.name == name:
            return spec
    return None


def _has_default(spec: FieldSpec) -> bool:
    """字段是否有可用默认值（required=false 或显式 default）。"""

    return spec.default is not None or not spec.required


def _default_source(spec: FieldSpec) -> str:
    """字段默认值的 Python 字面量源码。"""

    if spec.default is not None:
        return _literal(spec.default, spec.type)
    if spec.type == "int":
        return "0"
    if spec.type == "float":
        return 'Decimal("0")'
    if spec.type == "bool":
        return "False"
    return '""'


def _field_annotation(spec: FieldSpec) -> str:
    """字段类型注解源码。"""

    return {"int": "int", "float": "Decimal", "bool": "bool"}.get(spec.type, "str")


# ---------------------------------------------------------------------------
# 角色渲染入口
# ---------------------------------------------------------------------------
def render_role(blueprint: Blueprint, role: str, *, current_path: str = "") -> str:
    """按角色渲染单个文件内容；``current_path`` 用于按当前文件所在包计算 import。

    不支持的角色抛 ``TemplateError``（能力边界，不写占位）。
    """

    kind = (blueprint.kind or "").strip().lower()
    if kind not in SUPPORTED_KINDS:
        raise TemplateError(f"不支持的 kind={kind!r}（支持: {', '.join(SUPPORTED_KINDS)}）")
    if role in ("init",):
        return _render_init(blueprint)
    if role == "models":
        return _render_models(blueprint)
    if role == "store":
        return _render_store(blueprint)
    if role == "service":
        return _render_service(blueprint, current_path)
    if role == "cli":
        if kind == "data-report":
            return _render_report_cli(blueprint, current_path)
        return _render_cli(blueprint, current_path)
    if role == "entry":
        if kind == "http-json-api":
            return _render_http_entry(blueprint)
        return _render_entry(blueprint)
    if role == "test_store":
        if kind == "http-json-api":
            return _render_http_test_store(blueprint)
        return _render_test_store(blueprint)
    if role == "test_cli":
        if kind == "data-report":
            return _render_report_test_cli(blueprint)
        return _render_test_cli(blueprint)
    if role in ("test_service", "test_api"):
        return _render_http_test_service(blueprint) if role == "test_service" else _render_http_test_api(blueprint)
    if role in ("api", "handlers"):
        return _render_http_api(blueprint, current_path)
    if role == "web_html":
        return _render_web_html(blueprint)
    if role == "web_css":
        return _render_web_css(blueprint)
    if role == "web_js":
        return _render_web_js(blueprint)
    if role == "readme":
        if kind == "http-json-api":
            return _render_http_readme(blueprint)
        return _render_readme(blueprint)
    if role == "run_bat":
        return _render_run_bat(blueprint)
    if role == "report":
        return _render_report(blueprint)
    if role == "test_report":
        return _render_test_report(blueprint)
    if role == "data":
        return _render_sample_csv(blueprint)
    raise TemplateError(f"不支持的模块角色: {role!r}（支持: {', '.join(sorted(_ROLE_SUFFIXES))}）")


def unsupported_reasons(blueprint: Blueprint) -> list[str]:
    """列出无法生成的原因（供 runner 给能力边界说明；空=可生成）。"""

    reasons: list[str] = []
    kind = (blueprint.kind or "").strip().lower()
    if kind not in SUPPORTED_KINDS:
        reasons.append(f"不支持的 kind={kind!r}（支持: {', '.join(SUPPORTED_KINDS)}）")
    storage = (blueprint.storage or "").strip().lower()
    allowed_storage = STORAGE_BY_KIND.get(kind, SUPPORTED_STORAGE)
    if kind in SUPPORTED_KINDS and storage not in allowed_storage:
        reasons.append(
            f"kind={kind} 不支持 storage={blueprint.storage!r}（该类型支持: {', '.join(allowed_storage)}）"
        )
    if not blueprint.modules:
        reasons.append("modules 为空：无法确定生成文件集合")
    allowed_roles = {
        "crud-cli": {
            "init",
            "models",
            "store",
            "service",
            "cli",
            "entry",
            "test_store",
            "test_cli",
            "readme",
            "run_bat",
        },
        "data-report": {"init", "report", "cli", "entry", "test_report", "test_cli", "readme", "run_bat", "data"},
        "http-json-api": {
            "init",
            "models",
            "store",
            "service",
            "api",
            "handlers",
            "entry",
            "test_store",
            "test_service",
            "test_api",
            "web_html",
            "web_css",
            "web_js",
            "readme",
            "run_bat",
        },
    }
    kind_roles = allowed_roles.get(kind, set())
    roles = set(blueprint.modules.values())
    for path, role in blueprint.modules.items():
        if role not in _ROLE_SUFFIXES:
            reasons.append(f"不支持的模块角色: {role}（{path}）")
            continue
        if kind in allowed_roles and role not in kind_roles:
            reasons.append(f"{kind} 不支持模块角色: {role}（{path}）")
            continue
        suffix = Path(path).suffix.lower()
        if suffix not in _ROLE_SUFFIXES[role]:
            reasons.append(f"角色 {role} 的文件扩展名不支持: {path}")
    route_role = "api" if "api" in roles else ("handlers" if "handlers" in roles else "")
    entry_deps: tuple[str, ...] = (route_role,) if route_role else ()
    required_by_role: dict[str, tuple[str, ...]] = {
        "store": ("models",),
        "service": ("models", "store"),
        "entry": entry_deps if kind == "http-json-api" else ("cli",),
        "test_store": ("models", "store"),
        "test_service": ("models", "store", "service"),
        "test_api": entry_deps,
    }
    if kind in ("crud-cli", "data-report"):
        required_by_role["cli"] = ("models", "service", "store") if kind == "crud-cli" else ("report",)
        required_by_role["test_cli"] = ("cli",)
        required_by_role["entry"] = ("cli",)
    for role, dependencies in required_by_role.items():
        if role not in roles:
            continue
        missing = [dependency for dependency in dependencies if dependency not in roles]
        if missing:
            reasons.append(f"角色 {role} 依赖缺失的模块角色: {', '.join(missing)}")
    if kind == "http-json-api":
        if not roles & {"api", "handlers"}:
            reasons.append("http-json-api 需要 api（或 handlers）模块角色承载路由")
        if "entry" not in roles:
            reasons.append("http-json-api 需要 entry（main.py）模块角色")
    if kind in ("crud-cli", "http-json-api"):
        if not business_fields(blueprint):
            reasons.append(f"实体字段为空：无法生成 {kind}")
        if not blueprint.operations:
            reasons.append("operations 为空：无法生成服务/路由")
        signatures = service_signatures(blueprint)
        modes = {_function_mode(signature.name) for signature in signatures}
        declared = {canonical_operation(operation.name) for operation in blueprint.operations}
        for operation in blueprint.operations:
            mode = _operation_mode(operation)
            if mode == "" or canonical_operation(operation.name) == "report":
                if kind == "http-json-api":
                    reasons.append(f"http-json-api 不支持操作: {operation.name}")
                    continue
                if canonical_operation(operation.name) == "report":
                    if "sum" not in modes:
                        reasons.append("report 操作需要 summarize 服务函数")
                    continue
            if mode not in modes:
                reasons.append(f"操作 {operation.name} 缺少对应服务函数（服务层签名无法映射）")
        if "search" in declared and not string_fields(blueprint):
            reasons.append("search 操作需要至少一个 str 字段")
        if "sum" in declared and not numeric_fields(blueprint):
            reasons.append("sum/summary 操作需要至少一个 int/float 字段")
    if kind == "data-report":
        if "report" not in roles:
            reasons.append("data-report 需要 report 模块角色")
        if "entry" in roles and "cli" not in roles:
            reasons.append("data-report 的 entry 需要 cli 模块")
    return reasons


def public_symbols(blueprint: Blueprint) -> list[dict[str, str]]:
    """生成器声明的公开符号（供 AST 断言/契约自检）。"""

    symbols: list[dict[str, str]] = []

    def add(role: str, name: str, kind: str) -> None:
        path = role_path(blueprint, role)
        if path:
            symbols.append({"file": path, "name": name, "kind": kind})

    if blueprint.kind == "data-report":
        add("report", "load_csv", "function")
        add("report", "aggregate", "function")
        add("report", "format_report", "function")
        add("cli", "build_parser", "function")
        add("cli", "main", "function")
        return symbols
    add("models", "FIELDS", "constant")
    add("models", "ID_FIELD", "constant")
    add("models", "normalize_row", "function")
    add("models", "validate_row", "function")
    add("store", store_class_name(blueprint), "class")
    for signature in service_signatures(blueprint):
        add("service", signature.name, "function")
    if blueprint.kind == "http-json-api":
        route_role = "api" if role_path(blueprint, "api") else "handlers"
        add(route_role, "serve", "function")
        add(route_role, "selftest", "function")
        add(route_role, "ApiHandler", "class")
        add("entry", "main", "function")
        return symbols
    add("cli", "build_parser", "function")
    add("cli", "main", "function")
    return symbols


# ---------------------------------------------------------------------------
# init / models / store
# ---------------------------------------------------------------------------
def _render_init(blueprint: Blueprint) -> str:
    name = blueprint.name or "app"
    return (
        '"""' + name + "：确定性生成的项目包（纯标准库）。\n\n"
        "本文件只放包级说明/版本，按里程碑顺序生成时不得 import 未生成的模块。\n"
        '"""\n\n'
        "from __future__ import annotations\n\n"
        '__version__ = "0.1.0"\n\n'
        '__all__ = ["__version__"]\n'
    )


def _render_models(blueprint: Blueprint) -> str:
    entity = blueprint.entity.name or "Item"
    id_field = blueprint.entity.id_field or "id"
    fields = business_fields(blueprint)
    field_names = [spec.name for spec in fields]
    field_types = {spec.name: spec.type for spec in fields}
    defaults = {spec.name: _default_source(spec) for spec in fields if _has_default(spec)}
    required = [spec.name for spec in fields if spec.required and not _has_default(spec)]
    descriptions = {spec.name: spec.description for spec in fields if spec.description}

    def tuple_literal(values: list[str]) -> str:
        if not values:
            return "()"
        if len(values) == 1:
            return f"({values[0]!r},)"
        return "(" + ", ".join(repr(value) for value in values) + ")"

    def dict_literal(mapping: dict[str, str]) -> str:
        if not mapping:
            return "{}"
        return "{" + ", ".join(f"{key!r}: {value}" for key, value in mapping.items()) + "}"

    template = '''"""@@ENTITY@@ 数据模型：字段常量、类型转换与行校验（纯标准库，确定性）。"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any, Mapping

FIELDS: tuple[str, ...] = @@FIELDS@@
ID_FIELD: str = @@ID_FIELD@@
FIELD_TYPES: dict[str, str] = @@FIELD_TYPES@@
FIELD_DEFAULTS: dict[str, Any] = @@FIELD_DEFAULTS@@
REQUIRED_FIELDS: tuple[str, ...] = @@REQUIRED@@
FIELD_DESCRIPTIONS: dict[str, str] = @@DESCRIPTIONS@@
TYPE_DEFAULTS: dict[str, Any] = {"str": "", "int": 0, "float": Decimal("0"), "bool": False}


def default_value(type_name: str) -> Any:
    """返回类型默认值（缺失字段填充用）。"""
    return TYPE_DEFAULTS.get(type_name, "")


def cast_value(name: str, value: Any) -> Any:
    """按字段类型转换外部输入（CLI/JSON/CSV）；非法值抛 ValueError。"""
    type_name = FIELD_TYPES.get(name)
    if type_name is None:
        raise ValueError(f"未知字段: {name}")
    if value is None:
        return default_value(type_name)
    if type_name == "int":
        try:
            return int(str(value).strip())
        except (TypeError, ValueError) as exc:
            raise ValueError(f"字段 {name} 需要整数: {value!r}") from exc
    if type_name == "float":
        try:
            return Decimal(str(value).strip())
        except (InvalidOperation, ValueError) as exc:
            raise ValueError(f"字段 {name} 需要数值: {value!r}") from exc
    if type_name == "bool":
        text = str(value).strip().lower()
        if text in ("1", "true", "yes", "y", "是", "on"):
            return True
        if text in ("0", "false", "no", "n", "否", "off", ""):
            return False
        raise ValueError(f"字段 {name} 需要布尔值: {value!r}")
    return str(value)


def normalize_row(data: Mapping[str, Any]) -> dict[str, Any]:
    """把一行数据规范化为完整字段（缺失字段用默认值），非法类型抛 ValueError。"""
    row: dict[str, Any] = {}
    for name in FIELDS:
        if name in data and data[name] is not None:
            row[name] = cast_value(name, data[name])
        elif name in FIELD_DEFAULTS:
            row[name] = cast_value(name, FIELD_DEFAULTS[name])
        else:
            row[name] = default_value(FIELD_TYPES[name])
    raw_id = data.get(ID_FIELD, 0)
    if raw_id is None or str(raw_id).strip() == "":
        row[ID_FIELD] = 0
    else:
        try:
            row[ID_FIELD] = int(raw_id)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"主键 {ID_FIELD} 需要整数: {raw_id!r}") from exc
    return row


def validate_row(row: Mapping[str, Any]) -> list[str]:
    """校验行数据（必填字段非空），返回问题列表（空=通过）。"""
    problems: list[str] = []
    for name in REQUIRED_FIELDS:
        value = row.get(name)
        if value is None or (isinstance(value, str) and not value.strip()):
            problems.append(f"字段 {name} 不能为空")
    return problems


__all__ = [
    "FIELDS",
    "ID_FIELD",
    "FIELD_TYPES",
    "FIELD_DEFAULTS",
    "REQUIRED_FIELDS",
    "FIELD_DESCRIPTIONS",
    "default_value",
    "cast_value",
    "normalize_row",
    "validate_row",
]
'''
    mapping = {
        "@@ENTITY@@": entity,
        "@@FIELDS@@": tuple_literal(field_names),
        "@@ID_FIELD@@": repr(id_field),
        "@@FIELD_TYPES@@": dict_literal({name: repr(type_name) for name, type_name in field_types.items()}),
        "@@FIELD_DEFAULTS@@": dict_literal(defaults),
        "@@REQUIRED@@": tuple_literal(required),
        "@@DESCRIPTIONS@@": dict_literal({name: repr(text) for name, text in descriptions.items()}),
    }
    return _fill(template, mapping)


def _render_store(blueprint: Blueprint) -> str:
    storage = (blueprint.storage or "json").strip().lower()
    if storage == "json":
        return _render_json_store(blueprint)
    if storage == "csv":
        return _render_csv_store(blueprint)
    if storage == "sqlite":
        return _render_sqlite_store(blueprint)
    raise TemplateError(f"不支持的 storage={storage!r}（支持: json/csv/sqlite）")


def _render_sqlite_store(blueprint: Blueprint) -> str:
    """SQLite 存储模板：参数化 SQL、事务、唯一约束、id 自增。"""

    entity = blueprint.entity.name or "Item"
    table = str(blueprint.entity.table or "items")
    fields = business_fields(blueprint)
    field_names = [spec.name for spec in fields]
    unique_field = next((spec.name for spec in fields if spec.type == "str"), "")
    column_lines = [f"    {blueprint.entity.id_field or 'id'} INTEGER PRIMARY KEY AUTOINCREMENT"]
    for spec in fields:
        column_lines.append(f"    {spec.name} TEXT NOT NULL")
    schema = f"CREATE TABLE IF NOT EXISTS {table} (\n" + ",\n".join(column_lines) + "\n)"
    if unique_field:
        schema += f";\nCREATE UNIQUE INDEX IF NOT EXISTS idx_{table}_{unique_field} ON {table}({unique_field})"
    fields_tuple = _tuple_source(field_names)
    template = '''"""@@ENTITY@@ SQLite 存储：参数化 SQL、事务、唯一约束、id 自增（纯标准库）。"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

from .models import FIELDS, ID_FIELD, normalize_row, validate_row

#: 默认数据库文件（SPEC 假设：当前目录下 data/@@TABLE@@.sqlite3）。
DEFAULT_DB_PATH = Path("data/@@TABLE@@.sqlite3")
#: 表名（来自蓝图 entity.table，已做标识符校验）。
TABLE = @@TABLE_REPR@@
#: 唯一约束字段（第一个 str 字段；空串表示无唯一约束）。
UNIQUE_FIELD = @@UNIQUE_REPR@@
#: 建表语句（可重复执行）。
SCHEMA = """@@SCHEMA@@"""


class StoreConflictError(ValueError):
    """唯一约束冲突（HTTP API 映射为 409 Conflict）。"""


class SqliteStore:
    """SQLite 存储（每次操作独立连接，主键自增，写操作走事务）。"""

    def __init__(self, path: str | Path | None = None) -> None:
        """构造存储：path 为数据库文件路径（缺省 = 当前目录 data/@@TABLE@@.sqlite3）。"""
        self.path = Path(path) if path is not None else DEFAULT_DB_PATH
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        """建立连接（Row 工厂，关闭由调用方负责）。"""
        connection = sqlite3.connect(str(self.path))
        connection.row_factory = sqlite3.Row
        return connection

    def _init_schema(self) -> None:
        """初始化表结构与唯一索引（幂等）。"""
        connection = self._connect()
        try:
            connection.executescript(SCHEMA)
            connection.commit()
        finally:
            connection.close()

    @staticmethod
    def _to_db(value: Any) -> str:
        """Python 值 -> SQLite 存储值（统一 TEXT，读取时按模型类型转换）。"""
        if value is None:
            return ""
        if isinstance(value, bool):
            return "1" if value else "0"
        return str(value)

    @staticmethod
    def _to_row(record: sqlite3.Row) -> dict[str, Any]:
        """SQLite 行 -> 标准 dict（类型转换/默认值补齐）。"""
        return normalize_row(dict(record))

    def count(self) -> int:
        """返回记录数。"""
        connection = self._connect()
        try:
            row = connection.execute(f"SELECT COUNT(*) AS total FROM {TABLE}").fetchone()
            return int(row["total"]) if row is not None else 0
        finally:
            connection.close()

    def list(self) -> list[dict[str, Any]]:
        """按 id 升序返回全部记录（空表返回空列表）。"""
        connection = self._connect()
        try:
            rows = connection.execute(f"SELECT * FROM {TABLE} ORDER BY {ID_FIELD}").fetchall()
        finally:
            connection.close()
        return [self._to_row(row) for row in rows]

    def get(self, item_id: int) -> dict[str, Any] | None:
        """按 id 查询记录；不存在返回 None。"""
        connection = self._connect()
        try:
            row = connection.execute(f"SELECT * FROM {TABLE} WHERE {ID_FIELD} = ?", (int(item_id),)).fetchone()
        finally:
            connection.close()
        return None if row is None else self._to_row(row)

    def create(self, row: dict[str, Any]) -> dict[str, Any]:
        """新增记录：规范化 + 校验 + 参数化 INSERT；唯一冲突抛 StoreConflictError。"""
        record = normalize_row(row)
        problems = validate_row(record)
        if problems:
            raise ValueError("；".join(problems))
        columns = ", ".join(FIELDS)
        placeholders = ", ".join("?" for _ in FIELDS)
        values = [self._to_db(record[name]) for name in FIELDS]
        connection = self._connect()
        try:
            with connection:
                cursor = connection.execute(
                    f"INSERT INTO {TABLE} ({columns}) VALUES ({placeholders})", values
                )
            new_id = int(cursor.lastrowid or 0)
        except sqlite3.IntegrityError as exc:
            raise StoreConflictError(f"唯一约束冲突: {exc}") from exc
        finally:
            connection.close()
        created = self.get(new_id)
        if created is None:  # pragma: no cover - 极端并发兜底
            raise KeyError(f"插入后读取失败: {new_id}")
        return created

    def update(self, item_id: int, changes: dict[str, Any]) -> dict[str, Any]:
        """按 id 更新字段（合并后整体校验）；未找到抛 KeyError，唯一冲突抛 StoreConflictError。"""
        existing = self.get(int(item_id))
        if existing is None:
            raise KeyError(f"记录不存在: {item_id}")
        merged = dict(existing)
        merged.update({key: value for key, value in changes.items() if value is not None})
        merged[ID_FIELD] = int(item_id)
        record = normalize_row(merged)
        problems = validate_row(record)
        if problems:
            raise ValueError("；".join(problems))
        assignments = ", ".join(f"{name} = ?" for name in FIELDS)
        values = [self._to_db(record[name]) for name in FIELDS] + [int(item_id)]
        connection = self._connect()
        try:
            with connection:
                connection.execute(
                    f"UPDATE {TABLE} SET {assignments} WHERE {ID_FIELD} = ?", values
                )
        except sqlite3.IntegrityError as exc:
            raise StoreConflictError(f"唯一约束冲突: {exc}") from exc
        finally:
            connection.close()
        updated = self.get(int(item_id))
        return updated if updated is not None else record

    def delete(self, item_id: int) -> bool:
        """按 id 删除记录；返回是否真的删除了记录。"""
        connection = self._connect()
        try:
            with connection:
                cursor = connection.execute(f"DELETE FROM {TABLE} WHERE {ID_FIELD} = ?", (int(item_id),))
            return int(cursor.rowcount or 0) > 0
        finally:
            connection.close()

    def search(self, keyword: str) -> list[dict[str, Any]]:
        """在 str 字段中做子串匹配（LIKE，参数化），按 id 升序返回。"""
        text = str(keyword or "").strip()
        if not text:
            raise ValueError("搜索关键字不能为空")
        fields = [name for name in FIELDS if FIELD_TYPES.get(name) == "str"]
        if not fields:
            return []
        pattern = f"%{text}%"
        where = " OR ".join(f"{name} LIKE ?" for name in fields)
        connection = self._connect()
        try:
            rows = connection.execute(
                f"SELECT * FROM {TABLE} WHERE {where} ORDER BY {ID_FIELD}", [pattern for _ in fields]
            ).fetchall()
        finally:
            connection.close()
        return [self._to_row(row) for row in rows]
'''
    # 模板里引用了 FIELD_TYPES，补进 models import
    template = template.replace(
        "from .models import FIELDS, ID_FIELD, normalize_row, validate_row",
        "from .models import FIELD_TYPES, FIELDS, ID_FIELD, normalize_row, validate_row",
    )
    return _fill(
        template,
        {
            "@@ENTITY@@": entity,
            "@@TABLE@@": table,
            "@@TABLE_REPR@@": repr(table),
            "@@UNIQUE_REPR@@": repr(unique_field),
            "@@SCHEMA@@": schema.replace('"""', '\\"\\"\\"'),
        },
    )


def _render_json_store(blueprint: Blueprint) -> str:
    template = '''"""@@ENTITY@@ JSON 存储：缺失=空、原子写（temp + os.replace）、id=max+1。"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any

from .models import ID_FIELD, normalize_row, validate_row

#: 默认数据文件（SPEC 假设：当前目录下 @@DEFAULT_FILE@@）。
DEFAULT_DATA_PATH = Path(@@DEFAULT_FILE@@)


def _atomic_write_text(path: Path, text: str) -> None:
    """原子写文本：同目录临时文件 + os.replace（Windows 覆盖原子）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=str(path.parent), delete=False, suffix=".tmp")
    try:
        handle.write(text)
        handle.close()
        os.replace(handle.name, path)
    finally:
        if os.path.exists(handle.name):
            try:
                os.unlink(handle.name)
            except OSError:
                pass


class JsonStore:
    """JSON 文件存储（整文件读写；主键自增；写入原子）。"""

    def __init__(self, path: str | Path | None = None) -> None:
        """构造存储：path 为数据文件路径（缺省 = 当前目录下 @@DEFAULT_FILE@@）。"""
        self.path = Path(path) if path is not None else DEFAULT_DATA_PATH

    def list(self) -> list[dict[str, Any]]:
        """按 id 升序返回全部记录；文件缺失或为空返回空列表。"""
        if not self.path.is_file():
            return []
        raw = self.path.read_text(encoding="utf-8")
        if not raw.strip():
            return []
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError(f"数据文件不是合法 JSON: {self.path}: {exc}") from exc
        if not isinstance(payload, list):
            raise ValueError(f"数据文件顶层必须是数组: {self.path}")
        rows = [normalize_row(item) for item in payload if isinstance(item, dict)]
        rows.sort(key=lambda item: int(item[ID_FIELD]))
        return rows

    def get(self, item_id: int) -> dict[str, Any] | None:
        """按 id 查询记录；不存在返回 None。"""
        target = int(item_id)
        for row in self.list():
            if int(row[ID_FIELD]) == target:
                return row
        return None

    def _save(self, rows: list[dict[str, Any]]) -> None:
        """整文件原子保存（JSON 数组 + 可读缩进）。"""
        payload = json.dumps(rows, ensure_ascii=False, indent=2, default=str) + "\\n"
        _atomic_write_text(self.path, payload)

    def create(self, row: dict[str, Any]) -> dict[str, Any]:
        """新增记录：规范化 + 校验 + 分配 id=max+1，返回新行。"""
        record = normalize_row(row)
        problems = validate_row(record)
        if problems:
            raise ValueError("；".join(problems))
        rows = self.list()
        record[ID_FIELD] = max((int(item[ID_FIELD]) for item in rows), default=0) + 1
        rows.append(record)
        self._save(rows)
        return dict(record)

    def update(self, item_id: int, changes: dict[str, Any]) -> dict[str, Any]:
        """按 id 更新字段（合并后整体校验）；未找到抛 KeyError。"""
        rows = self.list()
        for index, row in enumerate(rows):
            if int(row[ID_FIELD]) != int(item_id):
                continue
            merged = dict(row)
            merged.update(changes)
            merged[ID_FIELD] = int(item_id)
            record = normalize_row(merged)
            problems = validate_row(record)
            if problems:
                raise ValueError("；".join(problems))
            rows[index] = record
            self._save(rows)
            return dict(record)
        raise KeyError(f"记录不存在: {item_id}")

    def delete(self, item_id: int) -> bool:
        """按 id 删除记录；返回是否真的删除了记录。"""
        rows = self.list()
        kept = [row for row in rows if int(row[ID_FIELD]) != int(item_id)]
        if len(kept) == len(rows):
            return False
        self._save(kept)
        return True
'''
    mapping = {
        "@@ENTITY@@": blueprint.entity.name or "Item",
        "@@DEFAULT_FILE@@": json.dumps(default_data_filename(blueprint), ensure_ascii=False),
    }
    return _fill(template, mapping)


def _render_csv_store(blueprint: Blueprint) -> str:
    template = '''"""@@ENTITY@@ CSV 存储：缺失=空、utf-8-sig 读取、原子写、id=max+1。"""

from __future__ import annotations

import csv
import os
import tempfile
from pathlib import Path
from typing import Any

from .models import ID_FIELD, normalize_row, validate_row

#: 默认数据文件（SPEC 假设：当前目录下 @@DEFAULT_FILE@@）。
DEFAULT_DATA_PATH = Path(@@DEFAULT_FILE@@)


class CsvStore:
    """CSV 文件存储（DictReader/DictWriter；主键自增；写入原子）。"""

    COLUMNS: tuple[str, ...] = @@COLUMNS@@

    def __init__(self, path: str | Path | None = None) -> None:
        """构造存储：path 为 CSV 文件路径（缺省 = 当前目录下 @@DEFAULT_FILE@@）。"""
        self.path = Path(path) if path is not None else DEFAULT_DATA_PATH

    def list(self) -> list[dict[str, Any]]:
        """按 id 升序返回全部记录；文件缺失或为空返回空列表（utf-8-sig 兼容 BOM）。"""
        if not self.path.is_file():
            return []
        with self.path.open("r", encoding="utf-8-sig", newline="") as handle:
            reader = csv.DictReader(handle)
            payload = [dict(row) for row in reader]
        rows = [normalize_row(item) for item in payload]
        rows.sort(key=lambda item: int(item[ID_FIELD]))
        return rows

    def get(self, item_id: int) -> dict[str, Any] | None:
        """按 id 查询记录；不存在返回 None。"""
        target = int(item_id)
        for row in self.list():
            if int(row[ID_FIELD]) == target:
                return row
        return None

    def _save(self, rows: list[dict[str, Any]]) -> None:
        """整文件原子重写 CSV（含表头）。"""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle = tempfile.NamedTemporaryFile(
            "w", encoding="utf-8", newline="", dir=str(self.path.parent), delete=False, suffix=".tmp"
        )
        try:
            writer = csv.DictWriter(handle, fieldnames=list(self.COLUMNS))
            writer.writeheader()
            for row in rows:
                writer.writerow({column: row.get(column, "") for column in self.COLUMNS})
        finally:
            handle.close()
        os.replace(handle.name, self.path)

    def create(self, row: dict[str, Any]) -> dict[str, Any]:
        """新增记录：规范化 + 校验 + 分配 id=max+1，返回新行。"""
        record = normalize_row(row)
        problems = validate_row(record)
        if problems:
            raise ValueError("；".join(problems))
        rows = self.list()
        record[ID_FIELD] = max((int(item[ID_FIELD]) for item in rows), default=0) + 1
        rows.append(record)
        self._save(rows)
        return dict(record)

    def update(self, item_id: int, changes: dict[str, Any]) -> dict[str, Any]:
        """按 id 更新字段（合并后整体校验）；未找到抛 KeyError。"""
        rows = self.list()
        for index, row in enumerate(rows):
            if int(row[ID_FIELD]) != int(item_id):
                continue
            merged = dict(row)
            merged.update(changes)
            merged[ID_FIELD] = int(item_id)
            record = normalize_row(merged)
            problems = validate_row(record)
            if problems:
                raise ValueError("；".join(problems))
            rows[index] = record
            self._save(rows)
            return dict(record)
        raise KeyError(f"记录不存在: {item_id}")

    def delete(self, item_id: int) -> bool:
        """按 id 删除记录；返回是否真的删除了记录。"""
        rows = self.list()
        kept = [row for row in rows if int(row[ID_FIELD]) != int(item_id)]
        if len(kept) == len(rows):
            return False
        self._save(kept)
        return True
'''
    columns = _tuple_source([blueprint.entity.id_field or "id"] + [spec.name for spec in business_fields(blueprint)])
    return _fill(
        template,
        {
            "@@ENTITY@@": blueprint.entity.name or "Item",
            "@@DEFAULT_FILE@@": json.dumps(default_data_filename(blueprint), ensure_ascii=False),
            "@@COLUMNS@@": columns,
        },
    )


def _tuple_source(values: list[str]) -> str:
    """渲染 Python 元组源码（单元素带尾逗号）。"""

    if not values:
        return "()"
    if len(values) == 1:
        return f"({values[0]!r},)"
    return "(" + ", ".join(repr(value) for value in values) + ")"


def _fill(template: str, mapping: dict[str, str]) -> str:
    """批量替换 @@TOKEN@@（确定性；缺失 token 不报错）。"""

    text = template
    for token, value in mapping.items():
        text = text.replace(token, value)
    return text


# ---------------------------------------------------------------------------
# service
# ---------------------------------------------------------------------------
def _render_service(blueprint: Blueprint, current_path: str = "") -> str:
    signatures = service_signatures(blueprint)
    if not signatures:
        raise TemplateError("服务层没有可用函数签名（interfaces 与 operations 均为空）")
    store_class = store_class_name(blueprint)
    blocks: list[str] = []
    needs_any = False
    needs_decimal = False
    for signature in signatures:
        mode = _function_mode(signature.name)
        if not mode:
            raise TemplateError(
                f"公开接口 {signature.name!r} 不符合服务函数命名约定"
                "（add_/list_/get_/update_/delete_/search_/summarize）"
            )
        block, flags = _service_function_block(blueprint, signature, mode)
        blocks.append(block)
        needs_any = needs_any or flags["any"]
        needs_decimal = needs_decimal or flags["decimal"]
    lines = [
        f'"""{blueprint.entity.name or "Item"} 业务函数：薄封装 {store_class}，签名与契约一致（纯标准库）。"""',
        "",
        "from __future__ import annotations",
        "",
    ]
    if needs_decimal:
        lines.append("from decimal import Decimal")
    if needs_any:
        lines.append("from typing import Any")
    if needs_decimal or needs_any:
        lines.append("")
    lines.append(_import_for_file(blueprint, current_path, "models", "FIELD_TYPES, ID_FIELD, normalize_row, validate_row"))
    lines.append(_import_for_file(blueprint, current_path, "store", store_class))
    lines.append("")
    header = "\n".join(lines)
    return header + "\n\n".join(blocks) + "\n"


def _signature_source(signature: Signature) -> str:
    """渲染 ``def`` 行：有公开接口原文则原文照抄（保证契约签名不变）。"""

    if signature.source:
        text = signature.source.strip()
        return text if text.endswith(":") else f"{text}:"
    parts: list[str] = []
    for name, default in signature.params:
        if default == "**":
            parts.append(f"**{name}")
        elif default == "*":
            parts.append(f"*{name}")
        elif default is None:
            parts.append(name)
        else:
            parts.append(f"{name}={default}")
    return f"def {signature.name}({', '.join(parts)}) -> {signature.returns}:"


def _service_function_block(
    blueprint: Blueprint, signature: Signature, mode: str
) -> tuple[str, dict[str, bool]]:
    """渲染一个服务函数（真实实现，不写 TODO 占位）。"""

    entity = blueprint.entity.name or "Item"
    flags = {"any": False, "decimal": False}
    lines = [_signature_source(signature)]
    if mode == "add":
        params = signature.business_params
        if not params:
            raise TemplateError(f"服务函数 {signature.name} 缺少实体字段参数")
        unknown = [name for name, _ in params if _field_by_name(blueprint, name) is None]
        if unknown:
            raise TemplateError(f"服务函数 {signature.name} 的字段参数不在实体字段中: {', '.join(unknown)}")
        for _, default in params:
            if default and "Decimal(" in default:
                flags["decimal"] = True
        kwargs = ", ".join(f"{name!r}: {name}" for name, _ in params)
        lines.extend(
            [
                f'    """新增一条 {entity} 记录并返回（字段校验 + 主键自增）。"""',
                f"    row = normalize_row({{{kwargs}}})",
                "    problems = validate_row(row)",
                "    if problems:",
                '        raise ValueError("；".join(problems))',
                "    return store.create(row)",
            ]
        )
    elif mode == "list":
        lines.extend([f'    """列出全部 {entity} 记录（按 id 升序）。"""', "    return store.list()"])
    elif mode == "get":
        item_param = _param_name(signature, 1, "item_id")
        lines.extend(
            [
                f'    """按主键查询单条 {entity} 记录；不存在抛 KeyError。"""',
                f"    row = store.get(int({item_param}))",
                "    if row is None:",
                f'        raise KeyError(f"记录不存在: {{{item_param}}}")',
                "    return row",
            ]
        )
    elif mode == "update":
        item_param = _param_name(signature, 1, "item_id")
        fields_param = _param_name(signature, 2, "fields", kinds=("**",))
        lines.extend(
            [
                f'    """按主键更新 {entity} 字段；未找到抛 KeyError。"""',
                f"    if not {fields_param}:",
                '        raise ValueError("update 至少需要一个字段")',
                f"    return store.update(int({item_param}), dict({fields_param}))",
            ]
        )
    elif mode == "delete":
        item_param = _param_name(signature, 1, "item_id")
        lines.extend(
            [
                f'    """按主键删除 {entity} 记录；返回是否删除成功。"""',
                f"    return store.delete(int({item_param}))",
            ]
        )
    elif mode == "search":
        keyword_param = _param_name(signature, 1, "keyword")
        strings = string_fields(blueprint)
        if not strings:
            raise TemplateError("search 服务函数需要至少一个 str 字段")
        flags["any"] = True
        lines.extend(
            [
                f'    """在 str 字段中做子串匹配（大小写不敏感），返回匹配的 {entity} 记录。"""',
                f"    needle = str({keyword_param}).strip().lower()",
                "    if not needle:",
                '        raise ValueError("搜索关键字不能为空")',
                "    matched: list[dict[str, Any]] = []",
                "    for row in store.list():",
                f"        if any(needle in str(row.get(name, \"\")).lower() for name in {_tuple_source(strings)}):",
                "            matched.append(row)",
                "    return matched",
            ]
        )
    elif mode == "sum":
        field_param = _param_name(signature, 1, "field")
        group_param = _param_name(signature, 2, "group_by")
        flags["any"] = True
        lines.extend(
            [
                '    """按分组字段汇总数值字段，返回 {分组: 合计}（合计降序、组名升序）。"""',
                f"    if FIELD_TYPES.get({field_param}) not in (\"int\", \"float\"):",
                f'        raise ValueError(f"汇总字段必须是数值字段: {{{field_param}}}")',
                "    groups: dict[str, Any] = {}",
                "    for row in store.list():",
                f'        key = str(row.get({group_param}, "")) if {group_param} else "合计"',
                f"        groups[key] = groups.get(key, 0) + row.get({field_param}, 0)",
                "    return dict(sorted(groups.items(), key=lambda item: (-item[1], item[0])))",
            ]
        )
    else:  # pragma: no cover - _function_mode 已收敛
        raise TemplateError(f"未知服务函数模式: {mode}")
    return "\n".join(lines) + "\n", flags


def _param_name(signature: Signature, index: int, fallback: str, *, kinds: tuple[str, ...] = ()) -> str:
    """取第 index 个位置参数名（或第一个 ``**kwargs`` 参数名）。"""

    if kinds:
        for name, default in signature.params:
            if default in kinds:
                return name
        return fallback
    if index < len(signature.params):
        return signature.params[index][0]
    return fallback


# ---------------------------------------------------------------------------
# cli
# ---------------------------------------------------------------------------
def _service_index(blueprint: Blueprint) -> dict[str, Signature]:
    """模式 -> 服务函数签名（取第一个匹配）。"""

    index: dict[str, Signature] = {}
    for signature in service_signatures(blueprint):
        mode = _function_mode(signature.name)
        if mode and mode not in index:
            index[mode] = signature
    return index


def _cli_operations(blueprint: Blueprint) -> list[tuple[OperationSpec, Signature, str]]:
    """规划 CLI 操作：返回 [(操作, 服务函数签名, 模式)]，不可生成时抛 TemplateError。"""

    index = _service_index(blueprint)
    planned: list[tuple[OperationSpec, Signature, str]] = []
    for operation in _ordered_operations(blueprint):
        mode = _operation_mode(operation)
        if mode not in OPERATION_ORDER:
            raise TemplateError(f"CLI 不支持的操作: {operation.name}")
        signature = index.get(mode)
        if signature is None:
            raise TemplateError(f"操作 {operation.name} 缺少服务函数（无法生成 CLI 子命令）")
        planned.append((operation, signature, mode))
    if not planned:
        raise TemplateError("operations 为空：无法生成 CLI")
    return planned


def _render_cli(blueprint: Blueprint, current_path: str = "") -> str:
    planned = _cli_operations(blueprint)
    modes = {mode for _, _, mode in planned}
    service_names = sorted({signature.name for _, signature, _ in planned})
    needs_selftest = bool(blueprint.cli.selftest) and "add" in modes and "list" in modes
    id_field = blueprint.entity.id_field or "id"
    store_class = store_class_name(blueprint)

    lines: list[str] = [
        f'"""{blueprint.name or "app"} 命令行入口：argparse 子命令'
        '（退出码 0 成功 / 1 运行失败 / 2 用法错误）。"""',
        "",
        "from __future__ import annotations",
        "",
        "import argparse",
        "import json",
        "import sys",
        "from decimal import Decimal",
    ]
    if needs_selftest:
        lines.append("import tempfile")
    lines.extend(["from pathlib import Path", "from typing import Any, Sequence", ""])
    lines.append(_import_for_file(blueprint, current_path, "models", "FIELDS, ID_FIELD"))
    lines.append(_import_for_file(blueprint, current_path, "service", ", ".join(service_names)))
    lines.append(_import_for_file(blueprint, current_path, "store", f"DEFAULT_DATA_PATH, {store_class}"))
    lines.extend(
        [
            "",
            "EXIT_OK = 0",
            "EXIT_ERROR = 1",
            "EXIT_USAGE = 2",
            f"PROG = {json.dumps(str(blueprint.cli.prog or blueprint.name or 'app'), ensure_ascii=False)}",
            "",
            "",
            "def _json_default(value: Any) -> Any:",
            '    """Decimal 输出为 JSON 数字（整数值转 int），其它类型转字符串。"""',
            "    if isinstance(value, Decimal):",
            "        return int(value) if value == value.to_integral_value() else float(value)",
            "    return str(value)",
            "",
            "",
            "def _emit_json(payload: Any) -> None:",
            '    """打印 JSON（Decimal 等不可序列化值转数字/字符串）。"""',
            "    print(json.dumps(payload, ensure_ascii=False, default=_json_default))",
            "",
            "",
            "def _format_table(rows: list[dict[str, Any]]) -> str:",
            '    """把记录列表格式化为对齐表格（空集合给出明确提示）。"""',
            "    if not rows:",
            '        return "（无记录）"',
            "    columns = [ID_FIELD] + list(FIELDS)",
            "    widths = {column: len(column) for column in columns}",
            "    for row in rows:",
            "        for column in columns:",
            "            widths[column] = max(widths[column], len(str(row.get(column, \"\"))))",
            "    lines = [\"  \".join(column.ljust(widths[column]) for column in columns)]",
            "    lines.append(\"  \".join(\"-\" * widths[column] for column in columns))",
            "    for row in rows:",
            "        lines.append(\"  \".join(str(row.get(column, \"\")).ljust(widths[column]) for column in columns))",
            "    return \"\\n\".join(lines)",
            "",
            "",
            f"def _build_store(options: argparse.Namespace) -> {store_class}:",
            '    """按 --data 构造存储（测试传入 tmp_path，不依赖默认数据文件）。"""',
            f"    return {store_class}(options.data)",
            "",
            "",
            "def build_parser() -> argparse.ArgumentParser:",
            '    """构建 argparse 解析器（与蓝图 operations 一一对应）。"""',
            f"    parser = argparse.ArgumentParser(prog=PROG, description={json.dumps(_cli_description(blueprint), ensure_ascii=False)})",
            '    parser.add_argument("--data", default=str(DEFAULT_DATA_PATH), help="数据文件路径（默认 %(default)s）")',
            '    parser.add_argument("--json", action="store_true", help="以 JSON 输出（便于脚本处理）")',
        ]
    )
    if needs_selftest:
        lines.append('    parser.add_argument("--selftest", action="store_true", help="运行内置自检后退出")')
    lines.append('    subparsers = parser.add_subparsers(dest="command", metavar="SUBCOMMAND")')
    for operation, signature, mode in planned:
        lines.extend(_cli_parser_block(blueprint, operation, signature, mode, id_field))
    lines.extend(["    return parser", "", ""])

    for operation, signature, mode in planned:
        lines.extend(_cli_handler_block(blueprint, operation, signature, mode, id_field))
        lines.append("")

    if needs_selftest:
        lines.extend(_cli_selftest_block(blueprint, planned, store_class, id_field))
        lines.append("")

    lines.append("_HANDLERS = {")
    for operation, _signature, mode in planned:
        command = operation.command or operation.name
        lines.append(f"    {command!r}: _cmd_{mode},")
    lines.extend(["}", "", ""])
    lines.extend(
        [
            "def main(argv: Sequence[str] | None = None) -> int:",
            '    """CLI 入口：返回退出码 0 成功 / 1 运行失败 / 2 用法错误。"""',
            "    parser = build_parser()",
            "    try:",
            "        options = parser.parse_args(list(argv) if argv is not None else None)",
            "    except SystemExit as exc:  # argparse 的 --help/用法错误统一转成返回码",
            "        return int(exc.code) if isinstance(exc.code, int) else EXIT_USAGE",
        ]
    )
    if needs_selftest:
        lines.extend(["    if options.selftest:", "        return _run_selftest()"])
    lines.extend(
        [
            '    command = getattr(options, "command", "") or ""',
            "    if not command:",
            '        print("错误: 缺少子命令（使用 --help 查看用法）", file=sys.stderr)',
            "        return EXIT_USAGE",
            "    handler = _HANDLERS.get(command)",
            "    if handler is None:",
            '        print(f"错误: 未知子命令: {command}", file=sys.stderr)',
            "        return EXIT_USAGE",
            "    try:",
            "        return handler(options)",
            "    except (KeyError, ValueError, OSError) as exc:",
            '        print(f"错误: {exc}", file=sys.stderr)',
            "        return EXIT_ERROR",
        ]
    )
    return "\n".join(lines) + "\n"


def _cli_description(blueprint: Blueprint) -> str:
    entity = blueprint.entity.name or "Item"
    return f"{blueprint.name or 'app'}：{entity} 本地 CLI（纯标准库，确定性）"


def _cli_parser_block(
    blueprint: Blueprint,
    operation: OperationSpec,
    signature: Signature,
    mode: str,
    id_field: str,
) -> list[str]:
    """生成一个子命令的 argparse 声明块。"""

    command = operation.command or operation.name
    var = "parser_" + re.sub(r"\W", "_", command)
    help_text = operation.description or {
        "add": "新增记录",
        "list": "列出全部记录",
        "get": "按 id 查询记录",
        "update": "按 id 更新记录",
        "delete": "按 id 删除记录",
        "search": "按关键字查询",
        "sum": "分组汇总",
    }.get(mode, command)
    lines = [
        "",
        f"    {var} = subparsers.add_parser({command!r}, help={json.dumps(help_text, ensure_ascii=False)})",
    ]
    if mode == "add":
        for field_name in operation.args or [spec.name for spec in business_fields(blueprint)]:
            spec = _field_by_name(blueprint, field_name)
            if spec is None:
                raise TemplateError(f"add 操作声明的字段不存在: {field_name}")
            lines.append(f"    {var}.add_argument({_cli_option(spec, required=not _has_default(spec))})")
    elif mode == "update":
        lines.append(f'    {var}.add_argument("--{id_field}", type=int, required=True, help="记录主键")')
        for field_name in operation.args or [spec.name for spec in business_fields(blueprint)]:
            spec = _field_by_name(blueprint, field_name)
            if spec is None:
                raise TemplateError(f"update 操作声明的字段不存在: {field_name}")
            lines.append(f"    {var}.add_argument({_cli_option(spec, required=False, update=True)})")
    elif mode in ("get", "delete"):
        lines.append(f'    {var}.add_argument("--{id_field}", type=int, required=True, help="记录主键")')
    elif mode == "search":
        keyword_param = _param_name(signature, 1, "keyword")
        lines.append(
            f'    {var}.add_argument("--{keyword_param}", required=True, help="关键字（在 str 字段中匹配）")'
        )
    elif mode == "sum":
        field_default = operation.field or (numeric_fields(blueprint)[0] if numeric_fields(blueprint) else "")
        group_default = operation.group_by or (string_fields(blueprint)[0] if string_fields(blueprint) else "")
        lines.append(
            f'    {var}.add_argument("--field", default={field_default!r}, help="汇总字段（默认 %(default)s）")'
        )
        lines.append(
            f'    {var}.add_argument("--group-by", default={group_default!r}, help="分组字段（默认 %(default)s）")'
        )
    return lines


def _cli_option(spec: FieldSpec, *, required: bool, update: bool = False) -> str:
    """渲染一个 argparse.add_argument 调用参数（--字段名）。"""

    option = f'"--{spec.name}"'
    pieces = [option]
    if spec.type == "int":
        pieces.append("type=int")
    pieces.append(f"required={required}")
    if not required:
        if update:
            pieces.append("default=None")
        elif _has_default(spec):
            pieces.append(f"default={_default_source(spec)}")
        else:
            pieces.append("default=None")
    help_text = f"{spec.name}（{spec.type}）" + (f"：{spec.description}" if spec.description else "")
    pieces.append(f"help={json.dumps(help_text, ensure_ascii=False)}")
    return ", ".join(pieces)


def _cli_handler_block(
    blueprint: Blueprint,
    operation: OperationSpec,
    signature: Signature,
    mode: str,
    id_field: str,
) -> list[str]:
    """生成一个子命令的 handler 函数（模式复用，参数按 operation 读取）。"""

    command = operation.command or operation.name
    var = "parser_" + re.sub(r"\W", "_", command)
    del var  # 仅用于对称性，handler 不引用 parser 变量
    entity = blueprint.entity.name or "Item"
    lines = [f"def _cmd_{mode}(options: argparse.Namespace) -> int:"]
    if mode == "add":
        params = signature.business_params
        kwargs = ", ".join(f"{name}=options.{name}" for name, _ in params)
        lines.extend(
            [
                f'    """新增 {entity} 记录并输出 JSON。"""',
                f"    row = {signature.name}(_build_store(options), {kwargs})",
                "    _emit_json(row)",
                "    return EXIT_OK",
            ]
        )
    elif mode == "list":
        lines.extend(
            [
                f'    """列出全部 {entity} 记录（表格或 JSON）。"""',
                f"    rows = {signature.name}(_build_store(options))",
                "    if options.json:",
                "        _emit_json(rows)",
                "    else:",
                "        print(_format_table(rows))",
                "    return EXIT_OK",
            ]
        )
    elif mode == "get":
        lines.extend(
            [
                f'    """按主键查询 {entity} 记录（不存在时 main 捕获 KeyError 返回 1）。"""',
                f"    row = {signature.name}(_build_store(options), int(options.{id_field}))",
                "    _emit_json(row)",
                "    return EXIT_OK",
            ]
        )
    elif mode == "update":
        fields = operation.args or [spec.name for spec in business_fields(blueprint)]
        lines.append(f'    """更新 {entity} 记录（至少提供一个字段，否则返回用法错误 2）。"""')
        lines.append("    changes = {")
        for field_name in fields:
            lines.append(f'        "{field_name}": options.{field_name},')
        lines.extend(
            [
                "    }",
                "    changes = {name: value for name, value in changes.items() if value is not None}",
                "    if not changes:",
                '        print("错误: update 至少需要提供一个字段", file=sys.stderr)',
                "        return EXIT_USAGE",
                f"    row = {signature.name}(_build_store(options), int(options.{id_field}), **changes)",
                "    _emit_json(row)",
                "    return EXIT_OK",
            ]
        )
    elif mode == "delete":
        lines.extend(
            [
                f'    """按主键删除 {entity} 记录（不存在返回 1）。"""',
                f"    removed = {signature.name}(_build_store(options), int(options.{id_field}))",
                "    if not removed:",
                f'        print(f"错误: 记录不存在: {{options.{id_field}}}", file=sys.stderr)',
                "        return EXIT_ERROR",
                f'    print(f"已删除: {{options.{id_field}}}")',
                "    return EXIT_OK",
            ]
        )
    elif mode == "search":
        keyword_param = _param_name(signature, 1, "keyword")
        lines.extend(
            [
                f'    """按关键字查询 {entity} 记录（表格或 JSON）。"""',
                f"    rows = {signature.name}(_build_store(options), options.{keyword_param})",
                "    if options.json:",
                "        _emit_json(rows)",
                "    else:",
                "        print(_format_table(rows))",
                "    return EXIT_OK",
            ]
        )
    elif mode == "sum":
        field_param = _param_name(signature, 1, "field")
        group_param = _param_name(signature, 2, "group_by")
        lines.extend(
            [
                f'    """分组汇总 {entity} 数值字段（JSON 或 两列表格）。"""',
                f"    groups = {signature.name}("
                f"_build_store(options), {field_param}=options.field, {group_param}=options.group_by)",
                "    if options.json:",
                "        _emit_json(groups)",
                "    else:",
                '        print("分组\\t合计")',
                "        for key, value in groups.items():",
                '            print(f"{key}\\t{value}")',
                "    return EXIT_OK",
            ]
        )
    else:  # pragma: no cover
        raise TemplateError(f"未知 CLI 模式: {mode}")
    return lines


def _cli_selftest_block(
    blueprint: Blueprint,
    planned: list[tuple[OperationSpec, Signature, str]],
    store_class: str,
    id_field: str,
) -> list[str]:
    """生成内置自检：临时目录建库，跑 add/list（及 search/sum）主路径。"""

    modes = {mode: (operation, signature) for operation, signature, mode in planned}
    add_signature = modes["add"][1]
    list_signature = modes["list"][1]
    data_filename = default_data_filename(blueprint)
    lines = [
        "def _run_selftest() -> int:",
        '    """内置自检：临时目录建库，跑核心路径并校验结果（成功返回 0）。"""',
        "    try:",
        f'        with tempfile.TemporaryDirectory(prefix="{blueprint.name or "app"}-selftest-") as tmp:',
        f"            store = {store_class}(Path(tmp) / {json.dumps(data_filename, ensure_ascii=False)})",
    ]
    sample_args = []
    for index in (0, 1):
        kwargs = []
        for name, _default in add_signature.business_params:
            spec = _field_by_name(blueprint, name)
            if spec is None:
                raise TemplateError(f"自检需要字段 {name} 存在于实体字段")
            kwargs.append(f"{name}={sample_literal(spec, index)}")
        sample_args.append(", ".join(kwargs))
    variable = "first"
    lines.append(f"            {variable} = {add_signature.name}(store, {sample_args[0]})")
    lines.append(f"            second = {add_signature.name}(store, {sample_args[1]})")
    lines.extend(
        [
            f'            assert {variable}[ID_FIELD] == 1',
            "            assert second[ID_FIELD] == 2",
            f"            assert len({list_signature.name}(store)) == 2",
        ]
    )
    if "search" in modes:
        search_signature = modes["search"][1]
        first_string = string_fields(blueprint)[0]
        spec = _field_by_name(blueprint, first_string)
        keyword = sample_literal(spec, 0) if spec is not None else '""'
        lines.append(f"            assert {search_signature.name}(store, {keyword})")
    if "sum" in modes:
        sum_operation, sum_signature = modes["sum"]
        field_name = sum_operation.field or (numeric_fields(blueprint)[0] if numeric_fields(blueprint) else "")
        group_by = sum_operation.group_by or (string_fields(blueprint)[0] if string_fields(blueprint) else "")
        spec = _field_by_name(blueprint, field_name)
        if spec is not None:
            total = _sample_total(spec)
            field_param = _param_name(sum_signature, 1, "field")
            group_param = _param_name(sum_signature, 2, "group_by")
            lines.append(
                f"            groups = {sum_signature.name}(store, "
                f"{field_param}={field_name!r}, {group_param}={group_by!r})"
            )
            lines.append(f"            assert sum(groups.values()) == {total}")
    lines.extend(
        [
            '        print("selftest OK")',
            "    except Exception as exc:  # noqa: BLE001 - 自检失败只返回退出码，保留错误信息",
            '        print(f"selftest 失败: {type(exc).__name__}: {exc}", file=sys.stderr)',
            "        return EXIT_ERROR",
            "    return EXIT_OK",
        ]
    )
    return lines


def _sample_total(spec: FieldSpec) -> str:
    """两条示例记录在数值字段上的合计源码。"""

    first = Decimal(_sample_value(spec, 0))
    second = Decimal(_sample_value(spec, 1))
    total = first + second
    if spec.type == "int":
        return str(int(total))
    return f'Decimal("{total}")'


# ---------------------------------------------------------------------------
# entry / tests / readme / run.bat
# ---------------------------------------------------------------------------
def _render_entry(blueprint: Blueprint) -> str:
    cli_path = role_path(blueprint, "cli")
    import_line = (
        _absolute_import_for_path(cli_path, "main") if cli_path else "# 缺少 cli 模块（无法生成入口 import）"
    )
    return (
        '"""' + (blueprint.name or "app") + " 入口：``python main.py <子命令> [...参数]``；``--help`` 查看用法。\n\n"
        "契约要求：``python main.py --help`` 退出码 0。\n"
        '"""\n\n'
        "from __future__ import annotations\n\n"
        "import sys\n\n"
        f"{import_line}\n\n\n"
        'if __name__ == "__main__":\n'
        "    raise SystemExit(main(sys.argv[1:]))\n"
    )


def _render_test_store(blueprint: Blueprint) -> str:
    entity = blueprint.entity.name or "Item"
    store_class = store_class_name(blueprint)
    storage = (blueprint.storage or "json").strip().lower()
    fields = business_fields(blueprint)
    first_field = fields[0]
    update_literal = sample_literal(first_field, 1)
    row_mapping = ", ".join(f"{name!r}: {literal}" for name, literal in sample_row(blueprint).items())
    required_string = next(
        (spec.name for spec in fields if spec.type == "str" and spec.required and not _has_default(spec)), ""
    )
    needs_decimal = any(spec.type == "float" for spec in fields)
    lines = [
        f'"""{entity} 存储测试：缺失=空、原子写、id=max+1、CRUD（pytest + tmp_path）。"""',
        "",
        "from __future__ import annotations",
        "",
        "import sys",
    ]
    if storage == "json":
        lines.append("import json")
    if needs_decimal:
        lines.append("from decimal import Decimal")
    lines.extend(
        [
            "from pathlib import Path",
            "",
            "PROJECT_ROOT = Path(__file__).resolve().parents[1]",
            "if str(PROJECT_ROOT) not in sys.path:",
            "    sys.path.insert(0, str(PROJECT_ROOT))",
            "",
            "import pytest",
            "",
            f"from {absolute_module(blueprint, 'models')} import FIELD_TYPES, FIELDS, ID_FIELD, normalize_row, validate_row",
            f"from {absolute_module(blueprint, 'store')} import {store_class}",
            "",
            "",
            "def _row() -> dict:",
            '    """一条合法示例记录（不含 id）。"""',
            f"    return {{{row_mapping}}}",
            "",
            "",
            "def test_missing_file_is_empty(tmp_path: Path) -> None:",
            '    """数据文件缺失时按空集合处理，且不会创建文件。"""',
            f'    store = {store_class}(tmp_path / "data.{ "csv" if storage == "csv" else "json" }")',
            "    assert store.list() == []",
            "    assert store.get(1) is None",
            f'    assert not (tmp_path / "data.{ "csv" if storage == "csv" else "json" }").exists()',
            "",
            "",
            "def test_create_assigns_monotonic_id(tmp_path: Path) -> None:",
            '    """create 自动分配 id=max+1（单调递增）。"""',
            f'    store = {store_class}(tmp_path / "data.{ "csv" if storage == "csv" else "json" }")',
            "    first = store.create(_row())",
            "    second = store.create(_row())",
            "    assert first[ID_FIELD] == 1",
            "    assert second[ID_FIELD] == 2",
            "    assert [item[ID_FIELD] for item in store.list()] == [1, 2]",
            "",
            "",
            "def test_get_update_delete(tmp_path: Path) -> None:",
            '    """get/update/delete 主路径 + 重复删除返回 False。"""',
            f'    store = {store_class}(tmp_path / "data.{ "csv" if storage == "csv" else "json" }")',
            "    created = store.create(_row())",
            "    assert store.get(created[ID_FIELD]) == created",
            f"    updated = store.update(created[ID_FIELD], {{{first_field.name!r}: {update_literal}}})",
            f"    assert updated[{first_field.name!r}] == {update_literal}",
            "    assert store.delete(created[ID_FIELD]) is True",
            "    assert store.delete(created[ID_FIELD]) is False",
            "    assert store.list() == []",
            "",
            "",
            "def test_update_missing_raises_key_error(tmp_path: Path) -> None:",
            '    """更新不存在的 id 抛 KeyError。"""',
            "    with pytest.raises(KeyError):",
            f'        {store_class}(tmp_path / "data.{ "csv" if storage == "csv" else "json" }").update(99, {{{first_field.name!r}: {update_literal}}})',
            "",
            "",
            "def test_row_normalization_and_validation() -> None:",
            '    """行规范化补齐字段；必填字段为空时校验失败。"""',
            "    row = normalize_row(_row())",
            "    assert set(FIELDS) <= set(row)",
            "    assert validate_row(row) == []",
        ]
    )
    if required_string:
        lines.extend(
            [
                f'    broken = dict(row, **{{{required_string!r}: ""}})',
                "    assert validate_row(broken)",
            ]
        )
    else:
        lines.extend(["    assert set(FIELD_TYPES) == set(FIELDS)"])
    lines.append("")
    if storage == "json":
        lines.extend(
            [
                "",
                "def test_persisted_as_json_array(tmp_path: Path) -> None:",
                '    """落盘是 JSON 数组，且不遗留临时文件（原子写）。"""',
                '    path = tmp_path / "data.json"',
                f"    {store_class}(path).create(_row())",
                '    payload = json.loads(path.read_text(encoding="utf-8"))',
                "    assert isinstance(payload, list) and payload[0][ID_FIELD] == 1",
                '    assert not list(tmp_path.glob("*.tmp"))',
                "",
            ]
        )
    else:
        lines.extend(
            [
                "",
                "def test_persisted_as_csv_with_header(tmp_path: Path) -> None:",
                '    """落盘是含表头的 CSV，且不遗留临时文件（原子写）。"""',
                '    path = tmp_path / "data.csv"',
                f"    {store_class}(path).create(_row())",
                '    text = path.read_text(encoding="utf-8")',
                '    header = text.splitlines()[0].split(",")',
                '    assert "id" in header',
                '    assert not list(tmp_path.glob("*.tmp"))',
                "",
            ]
        )
    return "\n".join(lines)


def _render_test_cli(blueprint: Blueprint) -> str:
    entity = blueprint.entity.name or "Item"
    storage = (blueprint.storage or "json").strip().lower()
    data_filename = default_data_filename(blueprint)
    planned = _cli_operations(blueprint)
    modes = {mode for _, _, mode in planned}
    add_operation = next((op for op, _, mode in planned if mode == "add"), None)
    add_signature = next((sig for _, sig, mode in planned if mode == "add"), None)
    summary_operation = next((op for op, _, mode in planned if mode == "sum"), None)
    summary_signature = next((sig for _, sig, mode in planned if mode == "sum"), None)
    has_add_list = add_operation is not None and add_signature is not None and "list" in modes
    lines = [
        f'"""{entity} CLI 测试：main([...]) 返回码与子命令行为（capsys + tmp_path，不依赖默认数据文件）。"""',
        "",
        "from __future__ import annotations",
        "",
        "import json",
        "import sys",
    ]
    if any(spec.type == "float" for spec in business_fields(blueprint)):
        lines.append("from decimal import Decimal")
    lines.extend(
        [
            "from pathlib import Path",
            "",
            "PROJECT_ROOT = Path(__file__).resolve().parents[1]",
            "if str(PROJECT_ROOT) not in sys.path:",
            "    sys.path.insert(0, str(PROJECT_ROOT))",
            "",
            f"from {absolute_module(blueprint, 'cli')} import EXIT_ERROR, EXIT_OK, EXIT_USAGE, build_parser, main",
            "",
            "",
            f"def _data(tmp_path: Path) -> Path:",
            '    """测试用数据文件（放在 tmp_path，不碰默认数据文件）。"""',
            f"    return tmp_path / {json.dumps(data_filename, ensure_ascii=False)}",
            "",
            "",
            "def test_help_returns_zero(capsys) -> None:",
            '    """``--help`` 必须退出码 0 且打印 usage。"""',
            '    assert main(["--help"]) == EXIT_OK',
            '    assert "usage" in capsys.readouterr().out.lower()',
            f"    assert build_parser().prog == {json.dumps(str(blueprint.cli.prog or blueprint.name or 'app'), ensure_ascii=False)}",
            "",
            "",
            "def test_usage_error_returns_two(tmp_path: Path, capsys) -> None:",
            '    """未知子命令属于用法错误（退出码 2）。"""',
            '    assert main(["--data", str(_data(tmp_path)), "__unknown__"]) == EXIT_USAGE',
            "",
            "",
        ]
    )
    if has_add_list:
        argv_lines = _add_invocation(blueprint, add_operation, add_signature, "_add_argv", index=0)
        lines.extend(
            [
                "def _add_argv(data: Path, index: int = 0) -> list[str]:",
                '    """构造 add 子命令参数（第一/第二条示例记录）。"""',
                '    if index == 0:',
                f"        fields = {argv_lines[0]}",
                "    else:",
                f"        fields = {argv_lines[1]}",
                '    return ["--data", str(data), "add", *fields]',
                "",
                "",
                "def test_add_and_list_roundtrip(tmp_path: Path, capsys) -> None:",
                '    """add 输出 JSON（id=1），list --json 能读回同一记录。"""',
                "    data = _data(tmp_path)",
                "    assert main(_add_argv(data)) == EXIT_OK",
                '    created = json.loads(capsys.readouterr().out.strip())',
                "    assert created[\"id\"] == 1",
                '    assert main(["--data", str(data), "--json", "list"]) == EXIT_OK',
                '    rows = json.loads(capsys.readouterr().out.strip())',
                "    assert len(rows) == 1",
                "    assert rows[0][\"id\"] == created[\"id\"]",
                "",
                "",
            ]
        )
    if has_add_list and "search" in modes:
        strings = string_fields(blueprint)
        spec = _field_by_name(blueprint, strings[0]) if strings else None
        keyword = sample_literal(spec, 0) if spec is not None else '""'
        lines.extend(
            [
                "def test_search_finds_record(tmp_path: Path, capsys) -> None:",
                '    """search 子命令能按 str 字段子串命中记录。"""',
                "    data = _data(tmp_path)",
                "    assert main(_add_argv(data)) == EXIT_OK",
                "    assert main(_add_argv(data, index=1)) == EXIT_OK",
                "    capsys.readouterr()",
                f'    assert main(["--data", str(data), "--json", "search", "--keyword", {keyword}]) == EXIT_OK',
                '    rows = json.loads(capsys.readouterr().out.strip())',
                "    assert len(rows) == 1",
                "",
                "",
            ]
        )
    if (
        has_add_list
        and summary_operation is not None
        and summary_signature is not None
        and "add" in modes
    ):
        field_name = summary_operation.field or (numeric_fields(blueprint)[0] if numeric_fields(blueprint) else "")
        group_by = summary_operation.group_by or (string_fields(blueprint)[0] if string_fields(blueprint) else "")
        spec = _field_by_name(blueprint, field_name)
        total = _sample_total(spec) if spec is not None else "0"
        lines.extend(
            [
                "def test_summarize_groups(tmp_path: Path, capsys) -> None:",
                '    """sum 子命令按分组汇总数值字段，合计等于两条记录之和。"""',
                "    data = _data(tmp_path)",
                "    assert main(_add_argv(data)) == EXIT_OK",
                "    assert main(_add_argv(data, index=1)) == EXIT_OK",
                "    capsys.readouterr()",
                f'    assert main(["--data", str(data), "--json", "sum", "--group-by", {group_by!r}]) == EXIT_OK',
                '    groups = json.loads(capsys.readouterr().out.strip())',
                f"    assert sum(groups.values()) == {total}",
                "",
                "",
            ]
        )
    if has_add_list and "update" in modes:
        update_operation = next(op for op, _, mode in planned if mode == "update")
        first_field = update_operation.args[0] if update_operation.args else (
            business_fields(blueprint)[0].name if business_fields(blueprint) else ""
        )
        spec = _field_by_name(blueprint, first_field)
        if spec is not None:
            value = sample_literal(spec, 1)
            lines.extend(
                [
                    "def test_update_changes_field(tmp_path: Path, capsys) -> None:",
                    '    """update 子命令按 id 更新字段，list 能读回新值。"""',
                    "    data = _data(tmp_path)",
                    "    assert main(_add_argv(data)) == EXIT_OK",
                    "    capsys.readouterr()",
                    f'    assert main(["--data", str(data), "update", "--id", "1", "--{first_field}", {_cli_value(spec, 1)}]) == EXIT_OK',
                    "    capsys.readouterr()",
                    '    assert main(["--data", str(data), "--json", "list"]) == EXIT_OK',
                    '    rows = json.loads(capsys.readouterr().out.strip())',
                    f"    assert rows[0][{first_field!r}] == {value}",
                    "",
                    "",
                ]
            )
    if has_add_list and "delete" in modes:
        lines.extend(
            [
                "def test_delete_then_missing_returns_one(tmp_path: Path, capsys) -> None:",
                '    """delete 成功返回 0；重复删除不存在记录返回 1。"""',
                "    data = _data(tmp_path)",
                "    assert main(_add_argv(data)) == EXIT_OK",
                "    capsys.readouterr()",
                '    assert main(["--data", str(data), "delete", "--id", "1"]) == EXIT_OK',
                '    assert main(["--data", str(data), "delete", "--id", "1"]) == EXIT_ERROR',
                "",
                "",
            ]
        )
    if storage == "json" and "list" in modes:
        lines.extend(
            [
                "def test_runtime_error_returns_one(tmp_path: Path, capsys) -> None:",
                '    """数据文件损坏属于运行失败（退出码 1），不是崩溃。"""',
                "    data = _data(tmp_path)",
                '    data.write_text("not-json", encoding="utf-8")',
                '    assert main(["--data", str(data), "list"]) == EXIT_ERROR',
                "",
                "",
            ]
        )
    if blueprint.cli.selftest and "add" in modes and "list" in modes:
        lines.extend(
            [
                "def test_selftest_returns_zero(capsys) -> None:",
                '    """内置自检可独立运行且返回 0。"""',
                '    assert main(["--selftest"]) == EXIT_OK',
                '    assert "selftest OK" in capsys.readouterr().out',
                "",
            ]
        )
    return "\n".join(lines)


def _cli_value(spec: FieldSpec, index: int) -> str:
    """字段示例值在 CLI 上的文本形式（源码字面量字符串）。"""

    raw = _sample_value(spec, index)
    return json.dumps(raw, ensure_ascii=False)


def _add_invocation(
    blueprint: Blueprint,
    operation: OperationSpec,
    signature: Signature,
    name: str,
    *,
    index: int,
) -> tuple[str, str]:
    """生成 add 子命令参数列表源码（两套示例值）。"""

    fields = []
    for field_name in operation.args or [spec.name for spec in business_fields(blueprint)]:
        spec = _field_by_name(blueprint, field_name)
        if spec is None:
            raise TemplateError(f"add 操作声明的字段不存在: {field_name}")
        fields.append(spec)
    pairs: list[str] = []
    for spec in fields:
        pairs.append(f'"--{spec.name}", {_cli_value(spec, index)}')
    first = "[" + ", ".join(pairs) + "]"
    pairs = []
    for spec in fields:
        pairs.append(f'"--{spec.name}", {_cli_value(spec, index + 1)}')
    second = "[" + ", ".join(pairs) + "]"
    return first, second


def _render_readme(blueprint: Blueprint) -> str:
    if (blueprint.kind or "").strip().lower() == "data-report":
        return _render_report_readme(blueprint)
    entity = blueprint.entity.name or "Item"
    commands = _ordered_operations(blueprint)
    lines = [
        f"# {blueprint.name or 'app'}",
        "",
        f"{blueprint.name or 'app'}：本地 {entity} 命令行工具（纯标准库、确定性生成）。",
        "",
        "## 目录结构",
        "",
        "```text",
    ]
    for path in blueprint.modules:
        lines.append(path)
    lines.extend(["```", "", "## 快速开始", "", "```bat", "run.bat --help", "python main.py --help", "```", ""])
    lines.extend(["## 子命令", "", "| 子命令 | 说明 |", "| --- | --- |"])
    for operation in commands:
        description = operation.description or operation.name
        lines.append(f"| `{operation.command or operation.name}` | {description} |")
    lines.extend(["", "## 示例", "", "```text"])
    for operation in commands:
        lines.append(_operation_usage(blueprint, operation))
    lines.extend(["```", "", "## 数据文件", "", f"- 默认：`{default_data_filename(blueprint)}`（可用 `--data` 覆盖）"])
    if (blueprint.storage or "json").strip().lower() == "json":
        lines.append("- 写入采用临时文件 + `os.replace` 原子替换；文件缺失按空集合处理")
        lines.append("- 主键 `id` 采用 `max(已有 id) + 1`，删除后不重复")
    else:
        lines.append("- CSV 使用 `DictReader`（utf-8-sig 兼容 BOM）读取、`DictWriter` 原子重写")
        lines.append("- 主键 `id` 采用 `max(已有 id) + 1`，删除后不重复")
    lines.extend(["", "## 字段", "", "| 字段 | 类型 | 必填 | 默认值 |", "| --- | --- | --- | --- |"])
    for spec in blueprint.entity.fields:
        default = _default_source(spec) if _has_default(spec) else "-"
        lines.append(f"| `{spec.name}` | {spec.type} | {'是' if spec.required else '否'} | {default} |")
    lines.extend(["", "## 退出码", "", "| 退出码 | 含义 |", "| --- | --- |", "| 0 | 成功 |", "| 1 | 运行失败（校验错误/记录不存在/数据文件损坏） |", "| 2 | 用法错误（参数缺失/未知子命令） |"])
    if blueprint.interfaces:
        lines.extend(["", "## 公开接口", "", "```python"])
        lines.extend(line for line in blueprint.interfaces)
        lines.extend(["```"])
    lines.extend(["", "## 测试", "", "```bat", "python -m pytest -q", "```", ""])
    if blueprint.acceptance:
        lines.extend(["## 验收标准", ""])
        lines.extend(f"- {item}" for item in blueprint.acceptance)
        lines.append("")
    return "\n".join(lines)


def _operation_usage(blueprint: Blueprint, operation: OperationSpec) -> str:
    """生成一条 CLI 用法示例（README 用）。"""

    command = operation.command or operation.name
    mode = _operation_mode(operation)
    if mode == "add":
        parts = []
        for field_name in operation.args or [spec.name for spec in business_fields(blueprint)]:
            spec = _field_by_name(blueprint, field_name)
            if spec is None:
                continue
            parts.append(f'--{spec.name} <{spec.type}>')
        return f"python main.py {command} " + " ".join(parts)
    if mode in ("get", "delete"):
        return f"python main.py {command} --id 1"
    if mode == "update":
        first = operation.args[0] if operation.args else (business_fields(blueprint)[0].name if business_fields(blueprint) else "field")
        return f"python main.py {command} --id 1 --{first} <value>"
    if mode == "search":
        return f"python main.py {command} --keyword <keyword>"
    if mode == "sum":
        return f"python main.py {command} --group-by {operation.group_by or 'category'}"
    return f"python main.py {command}"


def _render_run_bat(blueprint: Blueprint) -> str:
    prog = blueprint.name or "app"
    return (
        "@echo off\n"
        f"rem {prog} 一键运行：run.bat [子命令] [参数]\n"
        "setlocal\n"
        'cd /d "%~dp0"\n'
        "python main.py %*\n"
        "exit /b %errorlevel%\n"
    )


# ---------------------------------------------------------------------------
# http-json-api：标准库 http.server + sqlite3 的 JSON API
# ---------------------------------------------------------------------------
def _http_route_role(blueprint: Blueprint) -> str:
    """API 路由模块角色：优先 ``api``，否则 ``handlers``。"""

    return "api" if role_path(blueprint, "api") else "handlers"


def _http_modes(blueprint: Blueprint) -> list[str]:
    """声明且可映射的操作模式（去重，保持操作声明顺序）。"""

    modes: list[str] = []
    for operation in _ordered_operations(blueprint):
        mode = _operation_mode(operation)
        if mode and mode not in modes:
            modes.append(mode)
    return modes


def _http_service_names(blueprint: Blueprint) -> dict[str, str]:
    """模式 -> 服务函数名（来自 interfaces 或约定签名）。"""

    index = _service_index(blueprint)
    return {mode: signature.name for mode, signature in index.items()}


def _http_add_signature(blueprint: Blueprint) -> Signature | None:
    return _service_index(blueprint).get("add")


def _http_sum_defaults(blueprint: Blueprint) -> tuple[str, str]:
    for operation in _ordered_operations(blueprint):
        if _operation_mode(operation) == "sum":
            return (
                operation.field or (numeric_fields(blueprint)[0] if numeric_fields(blueprint) else ""),
                operation.group_by or (string_fields(blueprint)[0] if string_fields(blueprint) else ""),
            )
    return "", ""


def _http_resource(blueprint: Blueprint) -> str:
    return "/" + plural_name(blueprint)


def _http_sample_body_source(blueprint: Blueprint, index: int = 0) -> str:
    """生成 JSON 请求体源码（所有业务字段都用示例值的字符串形式，模型层负责类型转换）。"""

    pairs = [
        f"{spec.name!r}: {_sample_value(spec, index)!r}"
        for spec in business_fields(blueprint)
    ]
    return "{" + ", ".join(pairs) + "}"


def _http_update_body_source(blueprint: Blueprint) -> str:
    """更新请求体源码：优先改第一个 str 字段，否则改第一个字段。"""

    fields = business_fields(blueprint)
    if not fields:
        return "{}"
    target = next((spec for spec in fields if spec.type == "str"), fields[0])
    return "{" + f"{target.name!r}: {_sample_value(target, 1)!r}" + "}"


def _normalize_palette(raw: Any) -> dict[str, str]:
    """把设计系统返回的 palette（dict/对象）归一化为 9 个 CSS 颜色 token。"""

    data: dict[str, Any] = {}
    if isinstance(raw, dict):
        data = dict(raw)
    elif raw is not None:
        for key in PALETTE_KEYS:
            value = getattr(raw, key, None)
            if value is not None:
                data[key] = value
    palette = dict(FALLBACK_PALETTE)
    for key in PALETTE_KEYS:
        if key in data:
            text = str(data[key]).strip()
            if text:
                palette[key] = text if text.startswith("#") or text.startswith("rgb") or text.startswith("hsl") else text
    return palette


def _normalize_fonts(raw: Any) -> dict[str, str]:
    """把设计系统返回的 fonts 归一化；缺失字段回退到系统字体栈，纯字体名补 fallback。"""

    data: dict[str, Any] = {}
    if isinstance(raw, dict):
        data = dict(raw)
    elif raw is not None:
        for key in ("heading", "body", "google_fonts_url"):
            value = getattr(raw, key, None)
            if value is not None:
                data[key] = value
    fonts = dict(FALLBACK_FONTS)

    def _stack(value: Any, fallback: str) -> str:
        text = str(value or "").strip()
        if not text:
            return fallback
        if "," in text or text.startswith(("var(", '"', "'")):
            return text
        return f'"{text}", {fallback}'

    for key in ("heading", "body"):
        if key in data and str(data[key]).strip():
            fonts[key] = _stack(data[key], FALLBACK_FONTS[key])
    if str(data.get("google_fonts_url") or "").strip():
        fonts["google_fonts_url"] = str(data["google_fonts_url"]).strip()
    return fonts


def _normalize_css_vars(raw: Any) -> str:
    """把设计系统 css_vars() 结果归一化为 CSS 声明文本（dict -> ``--k: v;``；str 原样）。"""

    if raw is None:
        return ""
    if isinstance(raw, str):
        return raw.strip()
    if isinstance(raw, dict):
        lines: list[str] = []
        for key, value in raw.items():
            name = str(key).strip()
            if not name or name.startswith("--"):
                css_name = name if name.startswith("--") else f"--{name}"
                lines.append(f"  {css_name}: {value};")
            else:
                lines.append(f"  --{name}: {value};")
        return "\n".join(lines)
    return ""


def design_tokens(blueprint: Blueprint) -> dict[str, Any]:
    """解析设计 tokens：优先 ``dah.bridge.design``，失败/缺数据用内置 fallback（永不抛异常）。

    返回 ``{"palette": {9 键}, "fonts": {heading,body,google_fonts_url}, "css_vars": str, "source": "design"|"fallback"}``。
    """

    fallback: dict[str, Any] = {
        "palette": dict(FALLBACK_PALETTE),
        "fonts": dict(FALLBACK_FONTS),
        "css_vars": "",
        "source": "fallback",
    }
    design_module: Any = None
    recommend_fn: Any = None
    try:
        from ..bridge import design as design_module  # type: ignore[import-not-found]

        for name in ("recommend", "design_system", "get_design"):
            candidate = getattr(design_module, name, None)
            if callable(candidate):
                recommend_fn = candidate
                break
    except Exception:  # noqa: BLE001 - 设计系统不可用时离线生成
        return fallback
    if recommend_fn is None:
        return fallback
    query = f"{blueprint.name or 'app'} {blueprint.entity.name or 'Item'} management dashboard json api ui"
    attempts = (
        lambda: recommend_fn(query),
        lambda: recommend_fn(query=query),
        lambda: recommend_fn(query, kind="http-json-api"),
        lambda: recommend_fn(query=query, product_type="http-json-api"),
    )
    result: Any = None
    for attempt in attempts:
        try:
            result = attempt()
            break
        except (TypeError, ValueError):
            continue
        except Exception:  # noqa: BLE001 - 设计系统异常不阻塞生成
            return fallback
    if result is None:
        return fallback
    payload: Any = result
    if hasattr(result, "to_dict") and callable(getattr(result, "to_dict")):
        try:
            payload = result.to_dict()
        except Exception:  # noqa: BLE001
            payload = result
    raw_palette: Any = None
    raw_fonts: Any = None
    css_vars = ""
    if isinstance(payload, dict):
        raw_palette = payload.get("palette")
        raw_fonts = payload.get("fonts")
        css_vars = _normalize_css_vars(payload.get("css_vars") or payload.get("css"))
    else:
        raw_palette = getattr(payload, "palette", None)
        raw_fonts = getattr(payload, "fonts", None)
        css_vars_fn = getattr(payload, "css_vars", None)
        if callable(css_vars_fn):
            try:
                css_vars = _normalize_css_vars(css_vars_fn())
            except Exception:  # noqa: BLE001
                css_vars = ""
    if not css_vars:
        for holder, argument in ((design_module, payload), (payload, None)):
            fn = getattr(holder, "css_vars", None)
            if callable(fn):
                try:
                    css_vars = _normalize_css_vars(fn(argument) if argument is not None else fn())
                    break
                except Exception:  # noqa: BLE001
                    continue
    palette = _normalize_palette(raw_palette)
    fonts = _normalize_fonts(raw_fonts)
    source = "design" if (raw_palette is not None or raw_fonts is not None) else "fallback"
    return {"palette": palette, "fonts": fonts, "css_vars": css_vars, "source": source}


def _web_field_type(spec: FieldSpec) -> str:
    """字段 -> HTML input type。"""

    return {"int": "number", "float": "number", "bool": "checkbox"}.get(spec.type, "text")


def _web_default_attr(spec: FieldSpec) -> str:
    """字段默认值 -> HTML value 属性片段。"""

    if not _has_default(spec) or spec.default is None:
        return ""
    return f' value="{_html_escape(str(spec.default))}"'


def _html_escape(text: str) -> str:
    """最小 HTML 转义（用于标题/字段名等生成期静态文本）。"""

    return (
        str(text)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def _render_http_entry(blueprint: Blueprint) -> str:
    """HTTP API 入口 main.py：argparse + ``--selftest``（真实端口端到端自检）。"""

    prog = str(blueprint.cli.prog or blueprint.name or "app")
    api_import = _absolute_import_for_path(role_path(blueprint, _http_route_role(blueprint)), "selftest, serve")
    store_import = _absolute_import_for_path(role_path(blueprint, "store"), "DEFAULT_DB_PATH")
    template = '''"""@@PROG@@ HTTP JSON API 入口：python main.py [--host 127.0.0.1] [--port 8000] [--db path]；--selftest 自检。"""

from __future__ import annotations

import argparse
import json
import sys

@@API_IMPORT@@
@@STORE_IMPORT@@


def main(argv: list[str] | None = None) -> int:
    """启动 HTTP 服务；``--selftest`` 时真实起端口做端到端自检并输出 JSON。"""
    parser = argparse.ArgumentParser(prog=@@PROG_REPR@@, description=@@DESCRIPTION@@)
    parser.add_argument("--host", default="127.0.0.1", help="监听地址（默认 %(default)s）")
    parser.add_argument("--port", type=int, default=8000, help="监听端口（默认 %(default)s）")
    parser.add_argument("--db", default=str(DEFAULT_DB_PATH), help="SQLite 数据库路径（默认 %(default)s）")
    parser.add_argument("--selftest", action="store_true", help="真实端口端到端自检后退出（退出码 0/1）")
    options = parser.parse_args(list(argv) if argv is not None else None)

    if options.selftest:
        try:
            result = selftest()
        except Exception as exc:  # noqa: BLE001 - 自检失败输出 JSON 并返回 1
            print(json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False))
            return 1
        print(json.dumps(result, ensure_ascii=False))
        return 0 if result.get("ok") else 1

    server = serve(options.host, options.port, options.db)
    print(f"HTTP JSON API 启动: http://{options.host}:{server.server_address[1]}（db={options.db}）", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:  # pragma: no cover - 交互退出
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
'''
    return _fill(
        template,
        {
            "@@PROG@@": prog,
            "@@PROG_REPR@@": repr(prog),
            "@@DESCRIPTION@@": repr(f"{prog}：JSON HTTP API（纯标准库）"),
            "@@API_IMPORT@@": api_import,
            "@@STORE_IMPORT@@": store_import,
        },
    )


def _render_http_api(blueprint: Blueprint, current_path: str = "") -> str:
    """HTTP JSON API 路由模块：BaseHTTPRequestHandler + 错误码 400/404/405/409/500 + selftest。"""

    entity = blueprint.entity.name or "Item"
    modes = _http_modes(blueprint)
    names = _http_service_names(blueprint)
    resource = _http_resource(blueprint)
    prog = str(blueprint.cli.prog or blueprint.name or "app")
    sum_field, sum_group = _http_sum_defaults(blueprint)
    add_signature = _http_add_signature(blueprint)
    required_create = [name for name, default in (add_signature.business_params if add_signature else []) if default is None]
    # Web UI 静态资源（按蓝图 modules 判定；未声明时不生成、路由回落 404 JSON）
    web_paths: dict[str, str] = {}
    for role_name in ("web_html", "web_css", "web_js"):
        path = role_path(blueprint, role_name)
        if path:
            web_paths[role_name] = _norm_path(path)
    has_web_ui = bool(web_paths)
    static_map: dict[str, tuple[str, str]] = {}
    if "web_html" in web_paths:
        static_map["/"] = (web_paths["web_html"], "text/html; charset=utf-8")
        static_map["/index.html"] = (web_paths["web_html"], "text/html; charset=utf-8")
    if "web_css" in web_paths:
        static_map["/static/styles.css"] = (web_paths["web_css"], "text/css; charset=utf-8")
    if "web_js" in web_paths:
        static_map["/static/app.js"] = (web_paths["web_js"], "application/javascript; charset=utf-8")
    collection_methods: list[str] = []
    item_methods: list[str] = []
    if "list" in modes or "search" in modes:
        collection_methods.append("GET")
    if "add" in modes:
        collection_methods.append("POST")
    if "get" in modes:
        item_methods.append("GET")
    if "update" in modes:
        item_methods.extend(["PUT", "PATCH"])
    if "delete" in modes:
        item_methods.append("DELETE")

    handlers: list[str] = []

    def method_block(title: str, body_lines: list[str]) -> None:
        handlers.append(title)
        handlers.extend(body_lines)
        handlers.extend(["", ""])

    if "list" in modes or "search" in modes:
        name_list = names.get("list", "")
        name_search = names.get("search", "")
        handler = [
            "    def _handle_collection_get(self, query: dict[str, list[str]]) -> None:",
            '        """GET 集合：有 keyword 且支持 search 时搜索，否则列出全部。"""',
            "        store = self._store()",
        ]
        if "search" in modes and "list" in modes:
            handler.extend(
                [
                    '        keyword = (query.get("keyword") or [""])[0]',
                    "        if keyword:",
                    f"            rows = {name_search}(store, keyword)",
                    "        else:",
                    f"            rows = {name_list}(store)",
                ]
            )
        elif "search" in modes:
            handler.extend(
                [
                    '        keyword = (query.get("keyword") or [""])[0]',
                    "        if not keyword:",
                    '            raise ValueError("缺少 keyword 参数")',
                    f"        rows = {name_search}(store, keyword)",
                ]
            )
        else:
            handler.append(f"        rows = {name_list}(store)")
        handler.extend(["        self._send_json(200, rows)"])
        handlers.extend(handler + ["", ""])
    if "add" in modes:
        add_signature = _http_add_signature(blueprint)
        add_params = [name for name, _default in (add_signature.business_params if add_signature else [])]
        required = [name for name, default in (add_signature.business_params if add_signature else []) if default is None]
        tokens = ", ".join(repr(name) for name in required)
        params_tokens = ", ".join(repr(name) for name in add_params)
        if not required:
            required_line = "        required = ()"
        elif len(required) == 1:
            required_line = f"        required = ({tokens},)"
        else:
            required_line = f"        required = ({tokens})"
        handler = [
            "    def _handle_create(self) -> None:",
            '        """POST 集合：校验必填字段并创建记录（201）。"""',
            "        payload = self._read_json()",
            required_line,
            '        missing = [name for name in required if name not in payload or payload.get(name) in (None, "")]',
            "        if missing:",
            '            raise ValueError("缺少必填字段: " + ", ".join(missing))',
            f"        allowed = {_tuple_source(add_params)}",
            "        data = {name: payload[name] for name in allowed if name in payload}",
            f"        row = {names['add']}(self._store(), **data)",
            "        self._send_json(201, row)",
        ]
        handlers.extend(handler + ["", ""])
    if "get" in modes:
        handler = [
            "    def _handle_get(self, item_id: int) -> None:",
            '        """GET 单条：不存在由 KeyError 映射 404。"""',
            f"        row = {names['get']}(self._store(), int(item_id))",
            "        self._send_json(200, row)",
        ]
        handlers.extend(handler + ["", ""])
    if "update" in modes:
        handler = [
            "    def _handle_update(self, item_id: int) -> None:",
            '        """PUT/PATCH 单条：只更新请求体里出现的字段。"""',
            "        payload = self._read_json()",
            "        changes = {name: payload[name] for name in FIELDS if name in payload}",
            "        if not changes:",
            '            raise ValueError("update 至少需要一个字段")',
            f"        row = {names['update']}(self._store(), int(item_id), **changes)",
            "        self._send_json(200, row)",
        ]
        handlers.extend(handler + ["", ""])
    if "delete" in modes:
        handler = [
            "    def _handle_delete(self, item_id: int) -> None:",
            '        """DELETE 单条：不存在返回 404。"""',
            f"        removed = {names['delete']}(self._store(), int(item_id))",
            "        if not removed:",
            '            raise KeyError(f"记录不存在: {item_id}")',
            '        self._send_json(200, {"deleted": True, "id": int(item_id)})',
        ]
        handlers.extend(handler + ["", ""])
    if "sum" in modes:
        handler = [
            "    def _handle_sum(self, query: dict[str, list[str]]) -> None:",
            '        """GET /stats/sum：按查询参数或默认字段分组汇总。"""',
            f'        field = (query.get("field") or [{sum_field!r}])[0]',
            f'        group_by = (query.get("group_by") or [{sum_group!r}])[0]',
            f"        groups = {names['sum']}(self._store(), field=field, group_by=group_by)",
            "        self._send_json(200, groups)",
        ]
        handlers.extend(handler + ["", ""])

    dispatch: list[str] = [
        '            path = urllib.parse.urlparse(self.path)',
        '            segments = [segment for segment in path.path.split("/") if segment]',
        "            query = urllib.parse.parse_qs(path.query)",
        '            if method == "GET" and self._serve_static(path.path):',
        "                return",
        '            if method == "GET" and path.path.startswith("/static/"):',
        '                self._send_json(404, {"error": f"静态资源不存在: {path.path}"})',
        "                return",
        '            if method == "GET" and segments == ["health"]:',
        '                self._send_json(200, {"ok": True, "service": PROG, "operations": list(OPERATIONS)})',
        "                return",
    ]
    if "sum" in modes:
        dispatch.extend(
            [
                '            if method == "GET" and segments == ["stats", "sum"]:',
                "                self._handle_sum(query)",
                "                return",
            ]
        )
    dispatch.append('            if segments and segments[0] == RESOURCE.strip("/"):')
    dispatch.extend(["                if len(segments) == 1:"])
    if "GET" in collection_methods:
        dispatch.extend(
            [
                '                    if method == "GET":',
                "                        self._handle_collection_get(query)",
                "                        return",
            ]
        )
    if "POST" in collection_methods:
        dispatch.extend(
            [
                '                    if method == "POST":',
                "                        self._handle_create()",
                "                        return",
            ]
        )
    dispatch.extend(
        [
            f"                    self._send_method_not_allowed({tuple(collection_methods)!r})",
            "                    return",
        ]
    )
    dispatch.extend(["                if len(segments) == 2:"])
    dispatch.extend(
        [
            "                    try:",
            "                        item_id = int(segments[1])",
            "                    except ValueError:",
            '                        self._send_json(400, {"error": f"id 必须是整数: {segments[1]}"})',
            "                        return",
        ]
    )
    if "GET" in item_methods:
        dispatch.extend(
            [
                '                    if method == "GET":',
                "                        self._handle_get(item_id)",
                "                        return",
            ]
        )
    if "update" in modes:
        dispatch.extend(
            [
                '                    if method in ("PUT", "PATCH"):',
                "                        self._handle_update(item_id)",
                "                        return",
            ]
        )
    if "DELETE" in item_methods:
        dispatch.extend(
            [
                '                    if method == "DELETE":',
                "                        self._handle_delete(item_id)",
                "                        return",
            ]
        )
    dispatch.extend(
        [
            f"                    self._send_method_not_allowed({tuple(item_methods)!r})",
            "                    return",
            "                self._send_json(404, {\"error\": f\"未知路由: {method} {path.path}\"})",
            "                return",
            "            self._send_json(404, {\"error\": f\"未知路由: {method} {path.path}\"})",
        ]
    )

    # selftest 检查片段
    selftest: list[str] = [
        '            status, payload = _request(base, "GET", "/health")',
        '            assert status == 200 and payload.get("ok") is True, ("health", status, payload)',
        '            checks.append("health")',
    ]
    created_variable = "created = {}"
    selftest.append(f"            {created_variable}")
    if "add" in modes:
        selftest.extend(
            [
                "            create_body = " + _http_sample_body_source(blueprint, 0),
                '            status, created = _request(base, "POST", RESOURCE, create_body)',
                '            assert status == 201, ("create", status, created)',
                '            checks.append("create")',
                "            item_id = int(created[ID_FIELD])",
            ]
        )
        selftest.extend(
            [
                '            if UNIQUE_FIELD:',
                '                status, conflict = _request(base, "POST", RESOURCE, create_body)',
                '                assert status == 409, ("conflict", status, conflict)',
                '                checks.append("conflict")',
            ]
        )
    if "add" in modes and "list" in modes:
        selftest.extend(
            [
                '            status, rows = _request(base, "GET", RESOURCE)',
                "            assert status == 200 and isinstance(rows, list) and len(rows) >= 1, (\"list\", status, rows)",
                '            checks.append("list")',
            ]
        )
    if "add" in modes and "get" in modes:
        selftest.extend(
            [
                '            status, fetched = _request(base, "GET", f"{RESOURCE}/{item_id}")',
                "            assert status == 200 and int(fetched[ID_FIELD]) == item_id, (\"get\", status, fetched)",
                '            checks.append("get")',
            ]
        )
    if "add" in modes and "search" in modes:
        strings = string_fields(blueprint)
        keyword_spec = next((spec for spec in business_fields(blueprint) if spec.name == strings[0]), None) if strings else None
        keyword_value = _sample_value(keyword_spec, 0) if keyword_spec is not None else "示例"
        selftest.extend(
            [
                f'            keyword = urllib.parse.quote({keyword_value!r})',
                '            status, found = _request(base, "GET", RESOURCE + "?keyword=" + keyword)',
                '            assert status == 200 and isinstance(found, list) and len(found) >= 1, ("search", status, found)',
                '            checks.append("search")',
            ]
        )
    if "add" in modes and "update" in modes:
        selftest.extend(
            [
                "            update_body = " + _http_update_body_source(blueprint),
                '            status, updated = _request(base, "PUT", f"{RESOURCE}/{item_id}", update_body)',
                '            assert status == 200, ("update", status, updated)',
                '            checks.append("update")',
            ]
        )
    if "add" in modes and "sum" in modes:
        selftest.extend(
            [
                '            status, groups = _request(base, "GET", "/stats/sum")',
                '            assert status == 200 and isinstance(groups, dict), ("sum", status, groups)',
                '            checks.append("sum")',
            ]
        )
    if "add" in modes and "delete" in modes:
        selftest.extend(
            [
                '            status, deleted = _request(base, "DELETE", f"{RESOURCE}/{item_id}")',
                '            assert status == 200 and deleted.get("deleted") is True, ("delete", status, deleted)',
                '            checks.append("delete")',
            ]
        )
        if "add" in modes and "get" in modes:
            selftest.extend(
                [
                    '            status, missing = _request(base, "GET", f"{RESOURCE}/{item_id}")',
                    '            assert status == 404, ("get_missing", status, missing)',
                    '            checks.append("get_missing")',
                ]
            )

    # Web UI 静态资源自检（仅在蓝图声明了对应 web 模块时检查）
    selftest_web: list[str] = []
    if "web_html" in web_paths:
        selftest_web.extend(
            [
                '            status, ui_html, ui_type = _request_text(base, "/")',
                '            assert status == 200 and "<html" in ui_html.lower(), ("ui_index", status)',
                '            assert "text/html" in ui_type.lower(), ("ui_index_type", ui_type)',
                '            checks.append("ui_index")',
            ]
        )
    if "web_css" in web_paths:
        selftest_web.extend(
            [
                '            status, ui_css, ui_css_type = _request_text(base, "/static/styles.css")',
                '            assert status == 200 and ":root" in ui_css, ("ui_css", status)',
                '            assert "text/css" in ui_css_type.lower(), ("ui_css_type", ui_css_type)',
                '            checks.append("ui_css")',
            ]
        )
    if "web_js" in web_paths:
        selftest_web.extend(
            [
                '            status, ui_js, ui_js_type = _request_text(base, "/static/app.js")',
                '            assert status == 200 and "fetch(" in ui_js, ("ui_js", status)',
                '            assert "javascript" in ui_js_type.lower(), ("ui_js_type", ui_js_type)',
                '            checks.append("ui_js")',
            ]
        )
    if has_web_ui:
        selftest_web.extend(
            [
                '            status, missing_static, _ = _request_text(base, "/static/missing.txt")',
                '            assert status == 404, ("ui_static_404", status)',
                '            checks.append("ui_static_404")',
            ]
        )

    template = '''"""@@ENTITY@@ HTTP JSON API：BaseHTTPRequestHandler 路由（纯标准库）+ 真实端口自检。"""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.parse
import urllib.request
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from .models import FIELDS, ID_FIELD
@@SERVICE_IMPORT@@
@@STORE_IMPORT@@

RESOURCE = @@RESOURCE_REPR@@
PROG = @@PROG_REPR@@
OPERATIONS = @@OPERATIONS@@
BASE_DIR = Path(__file__).resolve().parent.parent
#: 是否包含 Web UI 静态资源（生成期按蓝图 modules 判定）。
HAS_WEB_UI = @@HAS_WEB_UI@@
#: 静态路由：URI -> (相对项目根目录的文件, Content-Type)。
STATIC_MAP = @@STATIC_MAP@@


def _json_default(value: Any) -> Any:
    """Decimal 输出为 JSON 数字（整数值转 int），其它类型转字符串。"""
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    return str(value)


def _dumps(payload: Any) -> bytes:
    """JSON 序列化（UTF-8，中文不转义，Decimal 转数字）。"""
    return json.dumps(payload, ensure_ascii=False, default=_json_default).encode("utf-8")


def _request(base: str, method: str, path: str, body: Any = None) -> tuple[int, Any]:
    """用 urllib 发真实 HTTP 请求；返回 (status, JSON payload)。"""
    data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        base + path, data=data, method=method, headers={"Content-Type": "application/json"}
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return int(response.status), json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            payload = {"raw": raw}
        return int(exc.code), payload


def _request_text(base: str, path: str) -> tuple[int, str, str]:
    """用 urllib 取文本资源（HTML/CSS/JS）；返回 (status, text, content_type)。"""
    request = urllib.request.Request(base + path, method="GET")
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            text = response.read().decode("utf-8", errors="replace")
            return int(response.status), text, str(response.headers.get("Content-Type", ""))
    except urllib.error.HTTPError as exc:
        text = exc.read().decode("utf-8", errors="replace")
        return int(exc.code), text, str(exc.headers.get("Content-Type", ""))


class ApiHandler(BaseHTTPRequestHandler):
    """JSON API 处理器：按路径/方法分派到 service，异常映射 400/404/409/500。"""

    server_version = "dah-api/0.2"
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        """静默访问日志（避免污染 stdout/测试输出）。"""
        return

    # -- 响应/请求工具 -------------------------------------------------
    def _send_json(self, status: int, payload: Any) -> None:
        """发送 JSON 响应（Content-Type/Content-Length 完整）。"""
        body = _dumps(payload)
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_method_not_allowed(self, allowed: tuple[str, ...]) -> None:
        """405 + Allow 头。"""
        body = _dumps({"error": "方法不允许", "allow": list(allowed)})
        self.send_response(405)
        self.send_header("Allow", ", ".join(allowed))
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self) -> dict[str, Any]:
        """读取并解析 JSON 请求体（空体 = {}；非法 JSON/非对象 -> ValueError=400）。"""
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        if not raw:
            return {}
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError(f"请求体不是合法 JSON: {exc}") from exc
        if not isinstance(payload, dict):
            raise ValueError("请求体必须是 JSON 对象")
        return payload

    def _store(self) -> Any:
        """按 server 配置的 db 路径构造存储（连接由 store 管理）。"""
        return @@STORE_CLASS@@(getattr(self.server, "store_path", str(DEFAULT_DB_PATH)))

    def _serve_static(self, uri_path: str) -> bool:
        """尝试返回静态资源（HTML/CSS/JS）；未命中返回 False 交给 JSON 路由。"""
        entry = STATIC_MAP.get(uri_path)
        if not entry:
            return False
        relative, content_type = entry
        target = BASE_DIR / relative
        if not target.is_file():
            self._send_json(404, {"error": f"静态资源不存在: {uri_path}"})
            return True
        body = target.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(body)
        return True

    # -- 业务 handler（由生成器按蓝图 operations 选择） -----------------
@@HANDLERS@@
    # -- 路由 -----------------------------------------------------------
    def _dispatch(self, method: str) -> None:
        """统一路由：Path -> handler；未知路由 404，方法不允许 405。"""
        try:
@@DISPATCH@@
        except KeyError as exc:
            self._send_json(404, {"error": f"记录不存在: {exc}"})
        except StoreConflictError as exc:
            self._send_json(409, {"error": str(exc)})
        except ValueError as exc:
            self._send_json(400, {"error": str(exc)})
        except Exception as exc:  # noqa: BLE001 - 服务端异常统一 500
            self._send_json(500, {"error": f"内部错误: {type(exc).__name__}"})

    def do_GET(self) -> None:  # noqa: N802
        """GET 分发。"""
        self._dispatch("GET")

    def do_POST(self) -> None:  # noqa: N802
        """POST 分发。"""
        self._dispatch("POST")

    def do_PUT(self) -> None:  # noqa: N802
        """PUT 分发。"""
        self._dispatch("PUT")

    def do_PATCH(self) -> None:  # noqa: N802
        """PATCH 分发。"""
        self._dispatch("PATCH")

    def do_DELETE(self) -> None:  # noqa: N802
        """DELETE 分发。"""
        self._dispatch("DELETE")


class ApiServer(ThreadingHTTPServer):
    """带 store_path 的 HTTP server（daemon 线程，测试可 shutdown 退出）。"""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address: tuple[str, int], store_path: str | Path) -> None:
        super().__init__(address, ApiHandler)
        self.store_path = str(store_path)


def serve(host: str = "127.0.0.1", port: int = 0, db_path: str | Path | None = None) -> ApiServer:
    """创建（不阻塞）HTTP server；port=0 由系统分配随机端口（测试/自检用）。"""
    store_path = Path(db_path) if db_path else DEFAULT_DB_PATH
    @@STORE_CLASS@@(store_path)  # 初始化表结构/唯一索引
    return ApiServer((host, int(port)), store_path)


def selftest() -> dict[str, Any]:
    """真实端口端到端自检：临时 SQLite + 线程 server + urllib 请求，全部通过才 ok=True。"""
    import tempfile

    with tempfile.TemporaryDirectory(prefix=@@SELFTEST_PREFIX@@) as temporary:
        db_path = Path(temporary) / "selftest.sqlite3"
        server = serve("127.0.0.1", 0, db_path)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{server.server_address[1]}"
        checks: list[str] = []
        try:
@@SELFTEST@@
@@SELFTEST_WEB@@
            return {"ok": True, "checks": checks, "port": int(server.server_address[1]), "operations": list(OPERATIONS)}
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)
'''
    service_import = _import_for_file(
        blueprint, current_path, "service", ", ".join(names[mode] for mode in modes if mode in names)
    )
    if not (service_import and "import" in service_import):
        raise TemplateError("http-json-api 缺少可生成的服务函数（检查 operations/interfaces）")
    store_import = _import_for_file(
        blueprint,
        current_path,
        "store",
        f"DEFAULT_DB_PATH, {store_class_name(blueprint)}, StoreConflictError, UNIQUE_FIELD",
    )
    return _fill(
        template,
        {
            "@@ENTITY@@": entity,
            "@@RESOURCE_REPR@@": repr(resource),
            "@@PROG_REPR@@": repr(prog),
            "@@OPERATIONS@@": _tuple_source([mode for mode in ("add", "list", "get", "update", "delete", "search", "sum") if mode in modes]),
            "@@STORE_CLASS@@": store_class_name(blueprint),
            "@@STORE_IMPORT@@": store_import,
            "@@SERVICE_IMPORT@@": service_import,
            "@@HANDLERS@@": "\n".join(handlers),
            "@@DISPATCH@@": "\n".join(dispatch),
            "@@HAS_WEB_UI@@": "True" if has_web_ui else "False",
            "@@STATIC_MAP@@": repr(static_map),
            "@@SELFTEST_PREFIX@@": repr(f"{prog}-selftest-"),
            "@@SELFTEST@@": "\n".join(selftest),
            "@@SELFTEST_WEB@@": "\n".join(selftest_web),
        },
    )


def _render_http_readme(blueprint: Blueprint) -> str:
    """http-json-api 的 README：目录结构 / 启动 / API 表 / 错误码 / 自检 / 测试。"""

    prog = str(blueprint.cli.prog or blueprint.name or "app")
    modes = _http_modes(blueprint)
    resource = _http_resource(blueprint)
    entity = blueprint.entity.name or "Item"
    rows: list[str] = [
        "| 方法 | 路径 | 说明 |",
        "| --- | --- | --- |",
        "| GET | `/health` | 健康检查（ok/service/operations） |",
    ]
    if "add" in modes:
        rows.append(f"| POST | `{resource}` | 创建 {entity}（201；400 校验失败；409 唯一冲突） |")
    if "list" in modes:
        rows.append(f"| GET | `{resource}` | 列出全部 {entity}（200） |")
    if "search" in modes:
        rows.append(f"| GET | `{resource}?keyword=xxx` | 按关键字搜索（200） |")
    if "get" in modes:
        rows.append(f"| GET | `{resource}/{{id}}` | 按 id 查询（200；404 不存在） |")
    if "update" in modes:
        rows.append(f"| PUT/PATCH | `{resource}/{{id}}` | 更新字段（200；400/404） |")
    if "delete" in modes:
        rows.append(f"| DELETE | `{resource}/{{id}}` | 删除记录（200；404 不存在） |")
    if "sum" in modes:
        rows.append("| GET | `/stats/sum?field=&group_by=` | 分组汇总（200，JSON 对象） |")
    lines = [
        f"# {prog}",
        "",
        f"{prog}：标准库 `http.server` + `sqlite3` 的 JSON HTTP API（确定性生成、无第三方依赖）。",
        "",
        "## 目录结构",
        "",
        "```text",
        *list(blueprint.modules),
        "```",
        "",
        "## 快速开始",
        "",
        "```bat",
        "run.bat --selftest",
        f"python main.py --host 127.0.0.1 --port 8000 --db data/app.sqlite3",
        "```",
        "",
        "启动后访问 `http://127.0.0.1:8000/health` 检查服务。",
        "",
        "## Web UI",
        "",
        "生成的项目自带美化页面（无框架、无 CDN 必需，离线可用）：",
        "",
        "- `http://127.0.0.1:8000/`：管理页面（`web/index.html`）",
        "- `/static/styles.css`：设计系统 tokens（CSS 变量）+ 响应式布局",
        "- `/static/app.js`：fetch 增删查 + textContent 渲染（防 XSS）",
        "",
        "页面支持空状态/错误提示/hover/focus-visible/`prefers-reduced-motion`；`--selftest` 会一并检查 HTML/CSS。",
        "",
        "## API",
        "",
        *rows,
        "",
        "### 示例",
        "",
        "```bash",
        "curl http://127.0.0.1:8000/health",
    ]
    if "add" in modes:
        body = _http_sample_body_source(blueprint, 0)
        lines.append(f"curl -X POST {resource} -H 'Content-Type: application/json' -d '{body}'")
    if "list" in modes:
        lines.append(f"curl {resource}")
    if "get" in modes:
        lines.append(f"curl {resource}/1")
    if "update" in modes:
        lines.append(f"curl -X PUT {resource}/1 -H 'Content-Type: application/json' -d '{_http_update_body_source(blueprint)}'")
    if "delete" in modes:
        lines.append(f"curl -X DELETE {resource}/1")
    if "sum" in modes:
        lines.append("curl '/stats/sum?group_by=" + _http_sum_defaults(blueprint)[1] + "'")
    lines.extend(
        [
            "```",
            "",
            "## 错误码",
            "",
            "| 状态码 | 含义 |",
            "| --- | --- |",
            "| 200 | 成功 |",
            "| 201 | 创建成功 |",
            "| 400 | 请求体非法 / 字段校验失败 / 缺少必填字段 |",
            "| 404 | 路由不存在 / 记录不存在 |",
            "| 405 | 方法不允许（响应带 Allow 头） |",
            "| 409 | 唯一约束冲突 |",
            "| 500 | 服务端内部错误（响应只给错误类型，不泄露堆栈） |",
            "",
            "## 数据库",
            "",
            f"- SQLite 文件：默认 `data/{blueprint.entity.table or 'items'}.sqlite3`（可用 `--db` 覆盖）",
            "- 建表/唯一索引幂等执行；写操作用事务；SQL 全部参数化（不拼接用户输入）",
            "",
            "## 自检与测试",
            "",
            "```bat",
            "python main.py --selftest   # 临时 db + 随机端口 + urllib 真实请求，输出 JSON 后退出 0/1",
            "python -m pytest -q        # 单测 + 真实端口 API 集成测试",
            "```",
            "",
            "## 退出码",
            "",
            "| 退出码 | 含义 |",
            "| --- | --- |",
            "| 0 | 成功（含 --selftest 全部通过） |",
            "| 1 | 自检失败 / 运行失败 |",
            "| 2 | 用法错误（argparse） |",
            "",
        ]
    )
    if blueprint.acceptance:
        lines.extend(["## 验收标准", ""])
        lines.extend(f"- {item}" for item in blueprint.acceptance)
        lines.append("")
    return "\n".join(lines)


def _render_http_test_store(blueprint: Blueprint) -> str:
    """http-json-api 的 SQLite store 单测（tmp_path + 唯一约束 + 参数化 SQL）。"""

    entity = blueprint.entity.name or "Item"
    fields = business_fields(blueprint)
    default_row = ", ".join(f"{name!r}: {literal}" for name, literal in sample_row(blueprint).items())
    second_row = ", ".join(
        f"{spec.name!r}: {sample_literal(spec, 1)}" for spec in fields
    )
    update_field = fields[0] if fields else FieldSpec(name="value", type="str")
    update_literal = sample_literal(update_field, 1)
    unique_field = next((spec for spec in fields if spec.type == "str"), None)
    required_string = next(
        (spec.name for spec in fields if spec.type == "str" and spec.required and not _has_default(spec)), ""
    )
    lines = [
        f'"""{entity} SQLite 存储测试：建表/唯一约束/CRUD/参数化 SQL（pytest + tmp_path）。"""',
        "",
        "from __future__ import annotations",
        "",
        "import sys",
        "from pathlib import Path",
        "",
        "PROJECT_ROOT = Path(__file__).resolve().parents[1]",
        "if str(PROJECT_ROOT) not in sys.path:",
        "    sys.path.insert(0, str(PROJECT_ROOT))",
        "",
        "import pytest",
        "",
        f"from {absolute_module(blueprint, 'models')} import FIELDS, ID_FIELD",
        f"from {absolute_module(blueprint, 'store')} import SqliteStore, StoreConflictError, UNIQUE_FIELD",
        "",
        "",
        "def _row(index: int = 0) -> dict:",
        '    """一条合法示例记录（不含 id）；index=0/1 取不同示例值，避免唯一约束冲突。"""',
        f"    row = {{{default_row}}}",
        "    if index:",
        f"        row.update({{{second_row}}})",
        "    return row",
        "",
        "",
        "def test_missing_db_is_empty(tmp_path: Path) -> None:",
        '    """数据库文件不存在时自动建表并返回空列表。"""',
        "    store = SqliteStore(tmp_path / \"data.sqlite3\")",
        "    assert store.list() == []",
        "    assert store.count() == 0",
        "    assert store.get(1) is None",
        "",
        "",
        "def test_create_assigns_incrementing_ids(tmp_path: Path) -> None:",
        '    """create 自增 id（1,2,...）。"""',
        "    store = SqliteStore(tmp_path / \"data.sqlite3\")",
        "    first = store.create(_row())",
        "    second = store.create(_row(1))",
        "    assert first[ID_FIELD] == 1",
        "    assert second[ID_FIELD] == 2",
        "    assert [item[ID_FIELD] for item in store.list()] == [1, 2]",
        "",
        "",
        "def test_get_update_delete(tmp_path: Path) -> None:",
        '    """get/update/delete 主路径 + 重复删除返回 False。"""',
        "    store = SqliteStore(tmp_path / \"data.sqlite3\")",
        "    created = store.create(_row())",
        "    assert store.get(created[ID_FIELD]) == created",
        f"    updated = store.update(created[ID_FIELD], {{{update_field.name!r}: {update_literal}}})",
        f"    assert updated[{update_field.name!r}] == {update_literal}",
        "    assert store.delete(created[ID_FIELD]) is True",
        "    assert store.delete(created[ID_FIELD]) is False",
        "    assert store.list() == []",
        "",
        "",
        "def test_update_missing_raises_key_error(tmp_path: Path) -> None:",
        '    """更新不存在的 id 抛 KeyError（API 映射 404）。"""',
        "    with pytest.raises(KeyError):",
        f"        SqliteStore(tmp_path / \"data.sqlite3\").update(99, {{{update_field.name!r}: {update_literal}}})",
        "",
        "",
        "def test_persist_across_instances(tmp_path: Path) -> None:",
        '    """同一数据库文件跨实例可见（真实落盘）。"""',
        "    path = tmp_path / \"data.sqlite3\"",
        "    SqliteStore(path).create(_row())",
        "    assert len(SqliteStore(path).list()) == 1",
        "",
        "",
        "def test_sql_injection_like_value_is_literal(tmp_path: Path) -> None:",
        '    """参数化 SQL：带引号/分号的值按字面量存储，不破坏表。"""',
        "    store = SqliteStore(tmp_path / \"data.sqlite3\")",
        "    row = _row()",
    ]
    if unique_field is not None:
        lines.append(f"    row[{unique_field.name!r}] = \"x'; DROP TABLE items;--\"")
    lines.extend(
        [
            "    created = store.create(row)",
            f"    assert created[{unique_field.name!r}] == \"x'; DROP TABLE items;--\"" if unique_field else "    assert created[ID_FIELD] == 1",
            "    assert store.count() == 1",
            "",
            "",
        ]
    )
    if required_string:
        lines.extend(
            [
                "def test_required_field_blank_rejected(tmp_path: Path) -> None:",
                '    """必填字段为空时校验失败，不写库。"""',
                "    store = SqliteStore(tmp_path / \"data.sqlite3\")",
                "    row = _row()",
                f"    row[{required_string!r}] = \"\"",
                "    with pytest.raises(ValueError):",
                "        store.create(row)",
                "    assert store.count() == 0",
                "",
                "",
            ]
        )
    if unique_field is not None:
        lines.extend(
            [
                "def test_unique_constraint_conflict(tmp_path: Path) -> None:",
                '    """唯一约束冲突抛 StoreConflictError（API 映射 409）。"""',
                "    store = SqliteStore(tmp_path / \"data.sqlite3\")",
                "    store.create(_row())",
                "    with pytest.raises(StoreConflictError):",
                "        store.create(_row())",
                f"    assert UNIQUE_FIELD == {unique_field.name!r}",
                "",
                "",
            ]
        )
    if string_fields(blueprint):
        spec = next(item for item in fields if item.type == "str")
        lines.extend(
            [
                "def test_search_substring(tmp_path: Path) -> None:",
                '    """str 字段子串搜索命中记录。"""',
                "    store = SqliteStore(tmp_path / \"data.sqlite3\")",
                "    store.create(_row())",
                f"    assert len(store.search({_sample_value(spec, 0)!r})) == 1",
                "    assert store.search('不存在的关键字') == []",
                "",
                "",
            ]
        )
    return "\n".join(lines)


def _render_http_test_service(blueprint: Blueprint) -> str:
    """http-json-api 的 service 单测（薄封装 store，覆盖声明的操作）。"""

    entity = blueprint.entity.name or "Item"
    modes = _http_modes(blueprint)
    index = _service_index(blueprint)
    names = {mode: signature.name for mode, signature in index.items()}
    add_signature = index.get("add")
    add_kwargs: list[str] = []
    add_kwargs_blank: list[str] = []
    required_add = [param for param, default in (add_signature.business_params if add_signature else []) if default is None]
    blank_field_name = ""
    if required_add:
        blank_spec = _field_by_name(blueprint, required_add[0])
        if blank_spec is not None and blank_spec.type == "str":
            blank_field_name = required_add[0]
    if add_signature is not None:
        for param, _default in add_signature.business_params:
            spec = _field_by_name(blueprint, param)
            value = sample_literal(spec, 0) if spec is not None else repr("示例")
            add_kwargs.append(f"{param}={value}")
            add_kwargs_blank.append(f'{param}=""' if param == blank_field_name else f"{param}={value}")
    add_call = ", ".join(add_kwargs)
    add_call_blank = ", ".join(add_kwargs_blank)
    get_param = _param_name(index["get"], 1, "item_id") if "get" in index else "item_id"
    delete_param = _param_name(index["delete"], 1, "item_id") if "delete" in index else "item_id"
    update_param = _param_name(index["update"], 1, "item_id") if "update" in index else "item_id"
    search_param = _param_name(index["search"], 1, "keyword") if "search" in index else "keyword"
    sum_signature = index.get("sum")
    sum_field_param = _param_name(sum_signature, 1, "field") if sum_signature else "field"
    sum_group_param = _param_name(sum_signature, 2, "group_by") if sum_signature else "group_by"
    sum_field, sum_group = _http_sum_defaults(blueprint)
    first_field = business_fields(blueprint)[0] if business_fields(blueprint) else FieldSpec(name="value", type="str")
    first_update = sample_literal(first_field, 1)
    first_update_source = sample_literal(first_field, 1)
    keyword_value = ""
    if string_fields(blueprint):
        spec = _field_by_name(blueprint, string_fields(blueprint)[0])
        if spec is not None:
            keyword_value = _sample_value(spec, 0)
    required_add = [param for param, default in (add_signature.business_params if add_signature else []) if default is None]
    lines = [
        f'"""{entity} 业务函数测试：{", ".join(modes) or "（无操作）"}（pytest + tmp_path SQLite）。"""',
        "",
        "from __future__ import annotations",
        "",
        "import sys",
        "from pathlib import Path",
        "",
        "PROJECT_ROOT = Path(__file__).resolve().parents[1]",
        "if str(PROJECT_ROOT) not in sys.path:",
        "    sys.path.insert(0, str(PROJECT_ROOT))",
        "",
        "import pytest",
        "",
    ]
    service_names = sorted({names[mode] for mode in modes if mode in names})
    if service_names:
        lines.append(f"from {absolute_module(blueprint, 'service')} import {', '.join(service_names)}")
    lines.extend(
        [
            f"from {absolute_module(blueprint, 'models')} import ID_FIELD",
            f"from {absolute_module(blueprint, 'store')} import SqliteStore",
            "",
            "",
            "@pytest.fixture()",
            "def store(tmp_path: Path) -> SqliteStore:",
            '    """每条用例独立 SQLite 文件。"""',
            '    return SqliteStore(tmp_path / "service.sqlite3")',
            "",
            "",
        ]
    )
    if "add" in modes and "list" in modes:
        lines.extend(
            [
                "def test_add_and_list(store: SqliteStore) -> None:",
                '    """add 返回含 id 的 dict；list 能读回同一记录。"""',
                f"    created = {names['add']}(store, {add_call})",
                "    assert created[ID_FIELD] == 1",
                f"    assert len({names['list']}(store)) == 1",
                "",
                "",
            ]
        )
    if "add" in modes and blank_field_name:
        lines.extend(
            [
                "def test_add_validation_error(store: SqliteStore) -> None:",
                '    """必填字段空白时 service 抛 ValueError（API 映射 400）。"""',
                "    with pytest.raises(ValueError):",
                f"        {names['add']}(store, {add_call_blank})",
                "",
                "",
            ]
        )
    if "add" in modes and "get" in modes:
        lines.extend(
            [
                "def test_get(store: SqliteStore) -> None:",
                '    """get 命中返回 dict、不存在抛 KeyError。"""',
                f"    created = {names['add']}(store, {add_call})",
                f"    assert {names['get']}(store, created[ID_FIELD])[ID_FIELD] == created[ID_FIELD]",
                "    with pytest.raises(KeyError):",
                f"        {names['get']}(store, 999)",
                "",
                "",
            ]
        )
    if "add" in modes and "update" in modes:
        lines.extend(
            [
                "def test_update(store: SqliteStore) -> None:",
                '    """update 修改字段并返回更新后的记录。"""',
                f"    created = {names['add']}(store, {add_call})",
                f"    updated = {names['update']}(store, created[ID_FIELD], **{{{first_field.name!r}: {first_update}}})",
                f"    assert updated[{first_field.name!r}] == {first_update_source}",
                "",
                "",
            ]
        )
    if "add" in modes and "delete" in modes:
        lines.extend(
            [
                "def test_delete(store: SqliteStore) -> None:",
                '    """delete 删除成功返回 True、重复删除返回 False。"""',
                f"    created = {names['add']}(store, {add_call})",
                f"    assert {names['delete']}(store, created[ID_FIELD]) is True",
                f"    assert {names['delete']}(store, created[ID_FIELD]) is False",
                "",
                "",
            ]
        )
    if "add" in modes and "search" in modes:
        lines.extend(
            [
                "def test_search(store: SqliteStore) -> None:",
                '    """search 命中包含关键字的记录。"""',
                f"    {names['add']}(store, {add_call})",
                f"    assert len({names['search']}(store, {keyword_value!r})) >= 1",
                f"    assert {names['search']}(store, '不存在的关键字') == []",
                "",
                "",
            ]
        )
    if "add" in modes and "sum" in modes:
        lines.extend(
            [
                "def test_summarize(store: SqliteStore) -> None:",
                '    """summarize 返回分组汇总 dict（合计等于单条记录值）。"""',
                f"    {names['add']}(store, {add_call})",
                f"    groups = {names['sum']}(store, {sum_field_param}={sum_field!r}, {sum_group_param}={sum_group!r})",
                "    assert isinstance(groups, dict) and groups",
                "",
                "",
            ]
        )
    return "\n".join(lines)


def _render_http_test_api(blueprint: Blueprint) -> str:
    """http-json-api 的 API 集成测试：真实端口 + urllib（随机端口、不依赖第三方）。"""

    entity = blueprint.entity.name or "Item"
    modes = _http_modes(blueprint)
    resource = _http_resource(blueprint)
    create_body = _http_sample_body_source(blueprint, 0)
    update_body = _http_update_body_source(blueprint)
    unique_field = next((spec for spec in business_fields(blueprint) if spec.type == "str"), None)
    lines = [
        f'"""{entity} HTTP API 集成测试：真实 server + 随机端口 + urllib（pytest）。"""',
        "",
        "from __future__ import annotations",
        "",
        "import json",
        "import sys",
        "import threading",
        "import urllib.error",
        "import urllib.parse",
        "import urllib.request",
        "from pathlib import Path",
        "",
        "PROJECT_ROOT = Path(__file__).resolve().parents[1]",
        "if str(PROJECT_ROOT) not in sys.path:",
        "    sys.path.insert(0, str(PROJECT_ROOT))",
        "",
        "import pytest",
        "",
        f"from {absolute_module(blueprint, _http_route_role(blueprint))} import selftest, serve",
        f"from {absolute_module(blueprint, 'models')} import ID_FIELD",
        "",
        "",
        "@pytest.fixture()",
        "def base_url(tmp_path: Path):",
        '    """起真实 server（port=0 随机端口），用完 shutdown。"""',
        "    server = serve(\"127.0.0.1\", 0, tmp_path / \"api.sqlite3\")",
        "    thread = threading.Thread(target=server.serve_forever, kwargs={\"poll_interval\": 0.02}, daemon=True)",
        "    thread.start()",
        "    yield f\"http://127.0.0.1:{server.server_address[1]}\"",
        "    server.shutdown()",
        "    server.server_close()",
        "    thread.join(timeout=5)",
        "",
        "",
        "def _request(base: str, method: str, path: str, body=None):",
        '    """urllib 请求：返回 (status, parsed_json)。"""',
        "    data = None if body is None else json.dumps(body, ensure_ascii=False).encode(\"utf-8\")",
        "    request = urllib.request.Request(base + path, data=data, method=method, headers={\"Content-Type\": \"application/json\"})",
        "    try:",
        "        with urllib.request.urlopen(request, timeout=10) as response:",
        "            return int(response.status), json.loads(response.read().decode(\"utf-8\"))",
        "    except urllib.error.HTTPError as exc:",
        "        return int(exc.code), json.loads(exc.read().decode(\"utf-8\"))",
        "",
        "",
        "def _request_text(base: str, path: str):",
        '    """urllib 取文本资源（HTML/CSS/JS）：返回 (status, text, content_type)。"""',
        "    request = urllib.request.Request(base + path, method=\"GET\")",
        "    try:",
        "        with urllib.request.urlopen(request, timeout=10) as response:",
        "            return int(response.status), response.read().decode(\"utf-8\", errors=\"replace\"), str(response.headers.get(\"Content-Type\", \"\"))",
        "    except urllib.error.HTTPError as exc:",
        "        return int(exc.code), exc.read().decode(\"utf-8\", errors=\"replace\"), str(exc.headers.get(\"Content-Type\", \"\"))",
        "",
        "",
        "def test_health(base_url: str) -> None:",
        '    """GET /health 返回 ok=True 与操作列表。"""',
        "    status, payload = _request(base_url, \"GET\", \"/health\")",
        "    assert status == 200 and payload[\"ok\"] is True",
        "    assert isinstance(payload[\"operations\"], list)",
        "",
        "",
        "def test_unknown_route_is_404(base_url: str) -> None:",
        '    """未知路由返回 404 JSON。"""',
        "    status, payload = _request(base_url, \"GET\", \"/nope\")",
        "    assert status == 404 and \"error\" in payload",
        "",
        "",
    ]
    if "add" in modes:
        lines.extend(
            [
                "def test_create_and_list(base_url: str) -> None:",
                '    """POST 创建返回 201，GET 集合能读回。"""',
                f"    status, created = _request(base_url, \"POST\", {resource!r}, {create_body})",
                "    assert status == 201 and created[ID_FIELD] == 1",
            ]
        )
        if "list" in modes:
            lines.extend(
                [
                    f"    status, rows = _request(base_url, \"GET\", {resource!r})",
                    "    assert status == 200 and len(rows) == 1",
                ]
            )
        lines.extend(["", ""])
        if unique_field is not None:
            lines.extend(
                [
                    "def test_duplicate_is_409(base_url: str) -> None:",
                    '    """唯一约束冲突返回 409。"""',
                    f"    assert _request(base_url, \"POST\", {resource!r}, {create_body})[0] == 201",
                    f"    assert _request(base_url, \"POST\", {resource!r}, {create_body})[0] == 409",
                    "",
                    "",
                ]
            )
        if "get" in modes:
            lines.extend(
                [
                    "def test_get_by_id(base_url: str) -> None:",
                    '    """GET 单条返回 200，不存在返回 404。"""',
                    f"    _, created = _request(base_url, \"POST\", {resource!r}, {create_body})",
                    f"    status, fetched = _request(base_url, \"GET\", {resource!r} + \"/\" + str(created[ID_FIELD]))",
                    "    assert status == 200 and fetched[ID_FIELD] == created[ID_FIELD]",
                    f"    assert _request(base_url, \"GET\", {resource!r} + \"/999\")[0] == 404",
                    "",
                    "",
                ]
            )
        if "update" in modes:
            lines.extend(
                [
                    "def test_update(base_url: str) -> None:",
                    '    """PUT 更新字段返回 200。"""',
                    f"    _, created = _request(base_url, \"POST\", {resource!r}, {create_body})",
                    f"    status, updated = _request(base_url, \"PUT\", {resource!r} + \"/\" + str(created[ID_FIELD]), {update_body})",
                    "    assert status == 200",
                    "",
                    "",
                ]
            )
        if "delete" in modes:
            lines.extend(
                [
                    "def test_delete(base_url: str) -> None:",
                    '    """DELETE 删除返回 200，重复删除返回 404。"""',
                    f"    _, created = _request(base_url, \"POST\", {resource!r}, {create_body})",
                    f"    path = {resource!r} + \"/\" + str(created[ID_FIELD])",
                    "    assert _request(base_url, \"DELETE\", path)[0] == 200",
                    "    assert _request(base_url, \"DELETE\", path)[0] == 404",
                    "",
                    "",
                ]
            )
        if "search" in modes and string_fields(blueprint):
            spec = _field_by_name(blueprint, string_fields(blueprint)[0])
            keyword = _sample_value(spec, 0) if spec is not None else "示例"
            lines.extend(
                [
                    "def test_search(base_url: str) -> None:",
                    '    """?keyword= 搜索命中记录。"""',
                    f"    _request(base_url, \"POST\", {resource!r}, {create_body})",
                    f"    status, found = _request(base_url, \"GET\", {resource!r} + \"?keyword=\" + urllib.parse.quote({keyword!r}))",
                    "    assert status == 200 and len(found) >= 1",
                    "",
                    "",
                ]
            )
        if "sum" in modes:
            lines.extend(
                [
                    "def test_summary(base_url: str) -> None:",
                    '    """/stats/sum 返回 JSON 对象。"""',
                    f"    _request(base_url, \"POST\", {resource!r}, {create_body})",
                    "    status, groups = _request(base_url, \"GET\", \"/stats/sum\")",
                    "    assert status == 200 and isinstance(groups, dict)",
                    "",
                    "",
                ]
            )
        lines.extend(
            [
                "def test_bad_json_is_400(base_url: str) -> None:",
                '    """非法 JSON 请求体返回 400。"""',
                f"    request = urllib.request.Request(base_url + {resource!r}, data=b\"not-json\", method=\"POST\", headers={{\"Content-Type\": \"application/json\"}})",
                "    try:",
                "        urllib.request.urlopen(request, timeout=10)",
                "    except urllib.error.HTTPError as exc:",
                "        assert int(exc.code) == 400",
                "    else:  # pragma: no cover",
                '        raise AssertionError("非法 JSON 应返回 400")',
                "",
                "",
            ]
        )
    web_roles = {role_name: role_path(blueprint, role_name) for role_name in ("web_html", "web_css", "web_js")}
    web_available = {role_name: path for role_name, path in web_roles.items() if path}
    if web_available:
        ui_lines: list[str] = []
        if "web_html" in web_available:
            ui_lines.extend(
                [
                    "def test_ui_index(base_url: str) -> None:",
                    '    """GET / 返回 HTML 页面（Content-Type text/html）。"""',
                    "    status, html, content_type = _request_text(base_url, \"/\")",
                    "    assert status == 200 and \"<html\" in html.lower()",
                    "    assert \"text/html\" in content_type.lower()",
                    "    assert \"/static/styles.css\" in html and \"/static/app.js\" in html",
                    "",
                    "",
                ]
            )
        if "web_css" in web_available:
            ui_lines.extend(
                [
                    "def test_ui_styles(base_url: str) -> None:",
                    '    """GET /static/styles.css 返回含 :root 的 CSS。"""',
                    "    status, css, content_type = _request_text(base_url, \"/static/styles.css\")",
                    "    assert status == 200 and \":root\" in css and \"var(--color-primary)\" in css",
                    "    assert \"text/css\" in content_type.lower()",
                    "",
                    "",
                ]
            )
        if "web_js" in web_available:
            ui_lines.extend(
                [
                    "def test_ui_script(base_url: str) -> None:",
                    '    """GET /static/app.js 返回含 fetch/textContent 的脚本。"""',
                    "    status, js, content_type = _request_text(base_url, \"/static/app.js\")",
                    "    assert status == 200 and \"fetch(\" in js and \"textContent\" in js",
                    "    assert \"javascript\" in content_type.lower()",
                    "",
                    "",
                ]
            )
        ui_lines.extend(
            [
                "def test_ui_unknown_static_is_404(base_url: str) -> None:",
                '    """未知静态资源返回 404。"""',
                "    status, _body, _content_type = _request_text(base_url, \"/static/missing.txt\")",
                "    assert status == 404",
                "",
                "",
            ]
        )
        lines.extend(ui_lines)
    lines.extend(
        [
            "def test_method_not_allowed_is_405(base_url: str) -> None:",
            '    """集合路径不支持的方法返回 405。"""',
            f"    assert _request(base_url, \"PUT\", {resource!r})[0] == 405",
            "",
            "",
            "def test_selftest_passes() -> None:",
            '    """内置 selftest 真实起端口自检通过。"""',
            "    result = selftest()",
            "    assert result[\"ok\"] is True and result[\"checks\"]",
            "",
        ]
    )
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# http-json-api Web UI：index.html / styles.css / app.js（无第三方依赖）
# ---------------------------------------------------------------------------
def _web_labels(blueprint: Blueprint) -> list[tuple[FieldSpec, str]]:
    """业务字段 -> (字段, 展示标签)。"""

    return [(spec, (spec.description or spec.name)) for spec in business_fields(blueprint)]


def _render_web_html(blueprint: Blueprint) -> str:
    """生成 Web UI HTML：语义化结构 + 表单 + 表格 + 空状态/错误提示（无内联脚本）。"""

    entity = blueprint.entity.name or "Item"
    prog = str(blueprint.cli.prog or blueprint.name or "app")
    modes = _http_modes(blueprint)
    labels = _web_labels(blueprint)
    tokens = design_tokens(blueprint)
    google_url = str(tokens["fonts"].get("google_fonts_url") or "").strip()
    font_link = ""
    if google_url.startswith(("https://", "http://")):
        font_link = (
            '  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>\n'
            f'  <link rel="stylesheet" href="{_html_escape(google_url)}">\n'
        )
    else:
        font_link = "  <!-- 未配置外部字体：使用系统字体栈，离线可用 -->\n"
    form_fields: list[str] = []
    for spec, label in labels:
        input_type = _web_field_type(spec)
        required = " required" if spec.required and not _has_default(spec) else ""
        value_attr = "" if input_type == "checkbox" else _web_default_attr(spec)
        step_attr = ' step="any"' if spec.type == "float" else ""
        placeholder = _html_escape(f"输入 {label}")
        field_id = f"field-{spec.name}"
        if input_type == "checkbox":
            form_fields.append(
                f'          <label class="field field--check" for="{field_id}">\n'
                f'            <input id="{field_id}" name="{_html_escape(spec.name)}" type="checkbox" value="true">\n'
                f'            <span>{_html_escape(label)}</span>\n'
                f"          </label>"
            )
        else:
            form_fields.append(
                f'          <label class="field" for="{field_id}">\n'
                f'            <span>{_html_escape(label)}<em class="field__hint">{_html_escape(spec.type)}</em></span>\n'
                f'            <input id="{field_id}" name="{_html_escape(spec.name)}" type="{input_type}"'
                f'{required}{step_attr}{value_attr} placeholder="{placeholder}" autocomplete="off">\n'
                f"          </label>"
            )
    numeric_names = {spec.name for spec in business_fields(blueprint) if spec.type in ("int", "float")}
    header_cells = ['            <th scope="col" class="num">ID</th>']
    for spec, label in labels:
        cell_class = ' class="num"' if spec.name in numeric_names else ""
        header_cells.append(f'            <th scope="col"{cell_class}>{_html_escape(label)}</th>')
    header_cells.append('            <th scope="col" class="actions">操作</th>')
    toolbar = ""
    if "search" in modes:
        toolbar = (
            '        <div class="toolbar">\n'
            '          <label class="field field--search" for="search-input">\n'
            "            <span>搜索</span>\n"
            '            <input id="search-input" type="search" placeholder="输入关键字（名称/状态…）" autocomplete="off">\n'
            "          </label>\n"
            '          <button class="btn" id="refresh-button" type="button">刷新</button>\n'
            "        </div>\n"
        )
    else:
        toolbar = (
            '        <div class="toolbar">\n'
            '          <button class="btn" id="refresh-button" type="button">刷新</button>\n'
            "        </div>\n"
        )
    template = '''<!DOCTYPE html>
<html lang="zh-CN" data-app="@@PROG@@">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>@@TITLE@@</title>
  <meta name="description" content="@@DESCRIPTION@@">
  <meta name="color-scheme" content="dark light">
@@FONT_LINK@@  <link rel="stylesheet" href="/static/styles.css">
</head>
<body>
  <a class="skip-link" href="#main">跳到主要内容</a>
  <header class="masthead">
    <div class="masthead__inner">
      <div class="masthead__text">
        <p class="eyebrow">DAH 确定性生成 · 标准库 JSON API</p>
        <h1>@@ENTITY@@ 管理台</h1>
        <p class="lede">@@LEDE@@</p>
      </div>
      <div class="masthead__actions">
        <span class="chip" id="health-chip" role="status" aria-live="polite">连接中…</span>
      </div>
    </div>
  </header>
  <noscript><p class="alert alert--warn">当前浏览器禁用了 JavaScript：页面仍可阅读，但新增/删除/搜索需要启用 JS。</p></noscript>
  <main id="main" class="shell">
    <section class="panel panel--create" aria-labelledby="create-title">
      <div class="panel__head">
        <h2 id="create-title">新增 @@ENTITY@@</h2>
        <span class="chip chip--muted">表单校验在服务端</span>
      </div>
      <form id="create-form" class="form-grid" novalidate>
@@FORM_FIELDS@@
        <div class="form-actions">
          <button type="submit" class="btn btn--primary">保存</button>
          <button type="reset" class="btn">重置</button>
        </div>
      </form>
    </section>
    <section class="panel" aria-labelledby="list-title">
      <div class="panel__head">
        <h2 id="list-title">记录列表</h2>
        <span class="chip" id="count-chip">0 条</span>
      </div>
@@TOOLBAR@@      <div id="alert" class="alert" role="alert" aria-live="polite" data-kind="info" hidden></div>
      <div class="table-wrap">
        <table class="data-table">
          <caption class="visually-hidden">@@ENTITY@@ 记录数据表</caption>
          <thead>
            <tr>
@@HEADER_CELLS@@
            </tr>
          </thead>
          <tbody id="rows-body"></tbody>
        </table>
      </div>
      <div id="empty-state" class="empty" hidden>
        <p class="empty__title">暂无记录</p>
        <p class="empty__hint">用上方表单新增第一条 @@ENTITY@@，或调整搜索关键字。</p>
      </div>
    </section>
  </main>
  <footer class="footer">
    <p>数据来自本机 JSON API；页面无第三方依赖，离线可用。</p>
  </footer>
  <script src="/static/app.js" defer></script>
</body>
</html>
'''
    return _fill(
        template,
        {
            "@@PROG@@": _html_escape(prog),
            "@@TITLE@@": _html_escape(f"{entity} 管理台 · {prog}"),
            "@@DESCRIPTION@@": _html_escape(f"{prog}：{entity} 增量管理页面，数据来自本机 JSON API（标准库 http.server + sqlite3）。"),
            "@@ENTITY@@": _html_escape(entity),
            "@@LEDE@@": _html_escape(
                f"{prog} 提供 {', '.join(modes) or '基础'} 操作；页面仅用 fetch + DOM API，所有服务端内容以 textContent 渲染（防 XSS）。"
            ),
            "@@FONT_LINK@@": font_link,
            "@@FORM_FIELDS@@": "\n".join(form_fields),
            "@@TOOLBAR@@": toolbar,
            "@@HEADER_CELLS@@": "\n".join(header_cells),
        },
    )


def _render_web_css(blueprint: Blueprint) -> str:
    """生成 Web UI CSS：设计 tokens 变量 + 响应式 + hover/focus-visible + reduced-motion。"""

    tokens = design_tokens(blueprint)
    palette = tokens["palette"]
    fonts = tokens["fonts"]
    css_vars = tokens.get("css_vars", "")
    extra_css = ""
    root_extra = ""
    if css_vars:
        if "{" in css_vars:
            extra_css = "\n/* 设计系统额外 CSS 变量 */\n" + css_vars + "\n"
        else:
            root_extra = "\n" + "\n".join(f"  {line.strip()}" for line in css_vars.splitlines() if line.strip())
    template = '''/* @@PROG@@ Web UI：设计 tokens（CSS 变量）+ 响应式布局；无第三方依赖、无外链必需。 */
:root {
  --color-background: @@BG@@;
  --color-surface: @@SURFACE@@;
  --color-text: @@TEXT@@;
  --color-muted: @@MUTED@@;
  --color-primary: @@PRIMARY@@;
  --color-accent: @@ACCENT@@;
  --color-border: @@BORDER@@;
  --color-on-primary: @@ON_PRIMARY@@;
  --color-on-accent: @@ON_ACCENT@@;
  --color-danger: #f85149;
  /* 语义派生色：info 由 primary 派生（图标/提示条），error 用 danger；不新增 palette 契约字段 */
  --color-info: color-mix(in srgb, var(--color-primary) 84%, var(--color-text));
  --color-info-soft: color-mix(in srgb, var(--color-primary) 10%, var(--color-surface));
  --color-danger-soft: color-mix(in srgb, var(--color-danger) 10%, var(--color-surface));
  /* 对比度增强：浅色 palette 下边框/说明文字不再与背景融合 */
  --color-border-strong: color-mix(in srgb, var(--color-muted) 55%, var(--color-border));
  --color-muted-strong: color-mix(in srgb, var(--color-muted) 72%, var(--color-text));
  --font-heading: @@FONT_HEADING@@;
  --font-body: @@FONT_BODY@@;
  --radius-sm: 8px;
  --radius-md: 14px;
  --radius-lg: 20px;
  --shadow-soft: 0 18px 45px rgba(0, 0, 0, 0.28);
  --space-1: 4px;
  --space-2: 8px;
  --space-3: 12px;
  --space-4: 16px;
  --space-5: 24px;
  --space-6: 32px;
  --max-wide: 1180px;@@ROOT_EXTRA@@
}
@@EXTRA_CSS@@
*, *::before, *::after { box-sizing: border-box; }
html { color-scheme: dark light; }
body {
  margin: 0;
  min-height: 100vh;
  background:
    radial-gradient(1200px 600px at 15% -10%, color-mix(in srgb, var(--color-primary) 22%, transparent), transparent 60%),
    radial-gradient(900px 500px at 90% 0%, color-mix(in srgb, var(--color-accent) 14%, transparent), transparent 55%),
    var(--color-background);
  color: var(--color-text);
  font-family: var(--font-body);
  font-size: 15px;
  line-height: 1.6;
  -webkit-font-smoothing: antialiased;
}
h1, h2, h3 { font-family: var(--font-heading); line-height: 1.2; margin: 0; }
a { color: var(--color-primary); }
p { margin: 0; }
.visually-hidden {
  position: absolute; width: 1px; height: 1px; padding: 0; margin: -1px;
  overflow: hidden; clip: rect(0 0 0 0); white-space: nowrap; border: 0;
}
.skip-link {
  position: absolute; left: var(--space-4); top: -60px; z-index: 10;
  background: var(--color-primary); color: var(--color-on-primary);
  padding: var(--space-2) var(--space-4); border-radius: var(--radius-sm); text-decoration: none;
}
.skip-link:focus { top: var(--space-3); }
.masthead {
  border-bottom: 1px solid var(--color-border);
  background: color-mix(in srgb, var(--color-surface) 82%, transparent);
  backdrop-filter: blur(10px);
}
.masthead__inner {
  max-width: var(--max-wide); margin: 0 auto; padding: var(--space-6) var(--space-5) var(--space-5);
  display: flex; align-items: flex-start; justify-content: space-between; gap: var(--space-5);
}
.masthead__text { display: grid; gap: var(--space-3); max-width: 70ch; }
.eyebrow {
  margin: 0; font-size: 12px; font-weight: 600; letter-spacing: 0.18em;
  text-transform: uppercase; color: var(--color-muted-strong);
}
.masthead h1 { font-size: clamp(30px, 4.2vw, 44px); letter-spacing: -0.03em; }
.lede { margin: 0; max-width: 64ch; color: var(--color-muted-strong); font-size: 16px; line-height: 1.65; }
.masthead__actions {
  display: flex; gap: var(--space-2); align-items: center;
  margin-left: auto; align-self: flex-start; padding-top: var(--space-1);
}
.chip {
  display: inline-flex; align-items: center; gap: var(--space-1);
  border: 1px solid var(--color-border); border-radius: 999px;
  padding: 4px 12px; font-size: 12px; color: var(--color-text);
  background: color-mix(in srgb, var(--color-surface) 80%, transparent);
}
.chip--muted { color: var(--color-muted-strong); }
.chip[data-status="ok"] { border-color: color-mix(in srgb, var(--color-accent) 70%, transparent); color: var(--color-accent); }
.chip[data-status="error"] { border-color: var(--color-danger); color: var(--color-danger); }
.shell {
  max-width: var(--max-wide); margin: 0 auto;
  padding: var(--space-6) var(--space-5) var(--space-6);
  display: grid; gap: var(--space-5);
}
.panel {
  border: 1px solid var(--color-border); border-radius: var(--radius-lg);
  background: var(--color-surface); box-shadow: var(--shadow-soft);
  padding: var(--space-5);
}
.panel--create { border-top: 2px solid var(--color-primary); }
.panel__head {
  display: flex; align-items: center; justify-content: space-between;
  gap: var(--space-3); margin-bottom: var(--space-4);
}
.panel__head h2 { font-size: 18px; }
.form-grid {
  display: grid; gap: var(--space-4);
  grid-template-columns: repeat(auto-fit, minmax(220px, 1fr));
}
.field { display: flex; flex-direction: column; gap: 6px; min-width: 0; }
.field > span { font-size: 13px; color: var(--color-muted-strong); display: flex; justify-content: space-between; gap: var(--space-2); }
.field__hint { font-style: normal; font-size: 11px; color: var(--color-muted-strong); opacity: 0.85; }
input[type="text"], input[type="number"], input[type="search"] {
  width: 100%; padding: 10px 12px; border-radius: var(--radius-sm);
  border: 1px solid var(--color-border-strong); background: var(--color-surface); color: var(--color-text);
  font: inherit; transition: border-color 120ms ease, box-shadow 120ms ease;
}
input::placeholder { color: color-mix(in srgb, var(--color-muted) 60%, var(--color-text)); }
input:hover { border-color: color-mix(in srgb, var(--color-primary) 60%, var(--color-border-strong)); }
input:focus-visible {
  outline: 2px solid var(--color-primary); outline-offset: 2px;
  box-shadow: 0 0 0 4px color-mix(in srgb, var(--color-primary) 22%, transparent);
}
.field--check { flex-direction: row; align-items: center; gap: var(--space-2); }
.field--check input { width: 18px; height: 18px; accent-color: var(--color-primary); }
.field--search { flex: 1 1 260px; max-width: 420px; }
.form-actions { display: flex; gap: var(--space-3); align-items: center; grid-column: 1 / -1; flex-wrap: wrap; }
.toolbar { display: flex; gap: var(--space-3); align-items: flex-end; flex-wrap: wrap; margin-bottom: var(--space-4); }
.btn {
  display: inline-flex; align-items: center; justify-content: center; gap: 6px;
  border: 1px solid var(--color-border-strong); border-radius: var(--radius-sm);
  background: var(--color-surface); color: var(--color-text);
  padding: 9px 16px; font: inherit; font-weight: 600; cursor: pointer;
  transition: transform 120ms ease, border-color 120ms ease, background 120ms ease;
}
.btn:hover { border-color: var(--color-primary); background: color-mix(in srgb, var(--color-primary) 12%, var(--color-surface)); }
.btn:active { transform: translateY(1px); }
.btn:focus-visible { outline: 2px solid var(--color-primary); outline-offset: 2px; }
.btn:disabled { opacity: 0.55; cursor: not-allowed; transform: none; }
.btn--primary { background: var(--color-primary); border-color: var(--color-primary); color: var(--color-on-primary); }
.btn--primary:hover { background: color-mix(in srgb, var(--color-primary) 85%, white); border-color: color-mix(in srgb, var(--color-primary) 85%, white); }
.btn--ghost { background: transparent; }
/* 提示条语义：默认/alert--info 用 primary 派生的蓝色信息样式；仅 alert--error 用红色。 */
.alert {
  border: 1px solid color-mix(in srgb, var(--color-info) 42%, var(--color-border));
  border-left: 4px solid var(--color-info);
  background: var(--color-info-soft);
  color: var(--color-text); border-radius: var(--radius-sm);
  padding: var(--space-3) var(--space-4); margin: 0 0 var(--space-4);
}
.alert--info { border-left-color: var(--color-info); }
.alert--error {
  border-color: color-mix(in srgb, var(--color-danger) 55%, var(--color-border));
  border-left-color: var(--color-danger);
  background: var(--color-danger-soft);
}
/* noscript/兼容旧类名：信息提示也走蓝色，不再复用错误红。 */
.alert--warn { border-left-color: var(--color-info); }
.table-wrap { overflow-x: auto; border: 1px solid var(--color-border); border-radius: var(--radius-md); }
.data-table { width: 100%; border-collapse: collapse; min-width: 640px; }
.data-table th, .data-table td { padding: 11px 14px; text-align: left; border-bottom: 1px solid var(--color-border); vertical-align: middle; }
.data-table th {
  background: color-mix(in srgb, var(--color-background) 55%, var(--color-surface));
  color: var(--color-muted-strong); font-size: 12px; letter-spacing: 0.06em; text-transform: uppercase;
  position: sticky; top: 0;
}
.data-table tbody tr:hover { background: color-mix(in srgb, var(--color-primary) 8%, transparent); }
.data-table tbody tr:last-child td { border-bottom: 0; }
/* 数字列（ID/优先级等）右对齐 + 等宽数字；文本列保持左对齐。 */
.data-table th.num, .data-table td.num { text-align: right; font-variant-numeric: tabular-nums; }
.data-table th.actions, .data-table td.actions { text-align: right; }
.empty {
  border: 1px dashed color-mix(in srgb, var(--color-muted) 45%, var(--color-border));
  border-radius: var(--radius-md); padding: var(--space-6) var(--space-5); text-align: center;
  background: color-mix(in srgb, var(--color-background) 45%, transparent);
}
.empty__title { font-family: var(--font-heading); font-size: 17px; margin-bottom: var(--space-2); }
.empty__hint { color: var(--color-muted-strong); }
.footer {
  max-width: var(--max-wide); margin: 0 auto; padding: 0 var(--space-5) var(--space-6);
  color: var(--color-muted-strong); font-size: 12px;
}
@media (max-width: 860px) {
  .masthead__inner { flex-direction: column; align-items: flex-start; padding: var(--space-5) var(--space-4); }
  .masthead__actions { margin-left: 0; padding-top: 0; }
  .shell { padding: var(--space-5) var(--space-4); }
  .panel { padding: var(--space-4); }
  .form-grid { grid-template-columns: 1fr; }
  .toolbar { align-items: stretch; }
  .field--search { max-width: none; }
  .data-table { min-width: 520px; }
}
@media (prefers-reduced-motion: reduce) {
  *, *::before, *::after {
    animation-duration: 0.01ms !important;
    animation-iteration-count: 1 !important;
    transition-duration: 0.01ms !important;
    scroll-behavior: auto !important;
  }
}
@@EXTRA_CSS@@
'''
    return _fill(
        template,
        {
            "@@PROG@@": str(blueprint.cli.prog or blueprint.name or "app"),
            "@@BG@@": palette["background"],
            "@@SURFACE@@": palette["surface"],
            "@@TEXT@@": palette["text"],
            "@@MUTED@@": palette["muted"],
            "@@PRIMARY@@": palette["primary"],
            "@@ACCENT@@": palette["accent"],
            "@@BORDER@@": palette["border"],
            "@@ON_PRIMARY@@": palette["on_primary"],
            "@@ON_ACCENT@@": palette["on_accent"],
            "@@FONT_HEADING@@": fonts["heading"],
            "@@FONT_BODY@@": fonts["body"],
            "@@ROOT_EXTRA@@": root_extra,
            "@@EXTRA_CSS@@": extra_css,
        },
    )


def _render_web_js(blueprint: Blueprint) -> str:
    """生成 Web UI JS：fetch 增删查 + textContent 防 XSS + 空状态/错误提示/健康检查。"""

    entity = blueprint.entity.name or "Item"
    modes = _http_modes(blueprint)
    resource = _http_resource(blueprint)
    fields_meta = [
        {"name": spec.name, "type": spec.type, "label": (spec.description or spec.name)}
        for spec in business_fields(blueprint)
    ]
    config = json.dumps(
        {
            "prog": str(blueprint.cli.prog or blueprint.name or "app"),
            "resource": resource,
            "fields": fields_meta,
            "operations": modes,
            "hasSearch": "search" in modes,
            "hasCreate": "add" in modes,
            "hasDelete": "delete" in modes,
        },
        ensure_ascii=False,
    )
    template = '''/* @@PROG@@ Web UI：fetch + textContent（防 XSS）+ 空状态/错误提示；无框架、无外链。 */
"use strict";

const CONFIG = @@CONFIG@@;

const state = { items: [], busy: false, keyword: "" };

const els = {
  rows: document.getElementById("rows-body"),
  empty: document.getElementById("empty-state"),
  alert: document.getElementById("alert"),
  count: document.getElementById("count-chip"),
  health: document.getElementById("health-chip"),
  form: document.getElementById("create-form"),
  search: document.getElementById("search-input"),
  refresh: document.getElementById("refresh-button")
};

function showAlert(message, kind) {
  if (!els.alert) return;
  const tone = kind === "error" ? "error" : "info";
  els.alert.textContent = message;
  els.alert.dataset.kind = tone;
  els.alert.classList.toggle("alert--error", tone === "error");
  els.alert.classList.toggle("alert--info", tone === "info");
  els.alert.hidden = !message;
}

function clearAlert() {
  showAlert("", "info");
}

function setBusy(busy) {
  state.busy = busy;
  if (els.refresh) els.refresh.disabled = busy;
  if (els.form) {
    const buttons = els.form.querySelectorAll("button");
    buttons.forEach(function (button) { button.disabled = busy; });
  }
}

async function request(path, options) {
  const response = await fetch(path, Object.assign({
    headers: { "Accept": "application/json" }
  }, options || {}));
  let payload = null;
  try { payload = await response.json(); } catch (error) { payload = null; }
  if (!response.ok) {
    const message = payload && payload.error ? String(payload.error) : ("HTTP " + response.status);
    throw new Error(message);
  }
  return payload;
}

function formatValue(value) {
  if (value === null || value === undefined || value === "") return "—";
  if (typeof value === "boolean") return value ? "是" : "否";
  if (typeof value === "object") return JSON.stringify(value);
  return String(value);
}

function fieldSpec(name) {
  return CONFIG.fields.find(function (field) { return field.name === name; }) || { name: name, type: "str" };
}

function renderRows(items) {
  if (!els.rows) return;
  els.rows.replaceChildren();
  if (!items.length) {
    if (els.empty) els.empty.hidden = false;
  } else if (els.empty) {
    els.empty.hidden = true;
  }
  items.forEach(function (item) {
    const row = document.createElement("tr");
    const idCell = document.createElement("td");
    idCell.className = "num";
    idCell.textContent = formatValue(item.id);
    row.appendChild(idCell);
    CONFIG.fields.forEach(function (field) {
      const cell = document.createElement("td");
      const value = formatValue(item[field.name]);
      cell.textContent = value;
      if (field.type === "int" || field.type === "float") cell.className = "num";
      row.appendChild(cell);
    });
    const actionCell = document.createElement("td");
    actionCell.className = "actions";
    if (CONFIG.hasDelete) {
      const button = document.createElement("button");
      button.type = "button";
      button.className = "btn btn--ghost";
      button.dataset.action = "delete";
      button.dataset.id = String(item.id);
      button.textContent = "删除";
      button.setAttribute("aria-label", "删除 ID " + item.id);
      actionCell.appendChild(button);
    }
    row.appendChild(actionCell);
    els.rows.appendChild(row);
  });
  if (els.count) els.count.textContent = items.length + " 条";
}

async function loadItems() {
  clearAlert();
  setBusy(true);
  try {
    const path = state.keyword ? CONFIG.resource + "?keyword=" + encodeURIComponent(state.keyword) : CONFIG.resource;
    const items = await request(path, { method: "GET" });
    state.items = Array.isArray(items) ? items : [];
    renderRows(state.items);
  } catch (error) {
    showAlert("加载失败：" + error.message, "error");
    renderRows([]);
  } finally {
    setBusy(false);
  }
}

async function checkHealth() {
  if (!els.health) return;
  try {
    const health = await request("/health", { method: "GET" });
    els.health.textContent = health && health.ok ? "服务正常" : "服务异常";
    els.health.dataset.status = health && health.ok ? "ok" : "error";
  } catch (error) {
    els.health.textContent = "连接失败";
    els.health.dataset.status = "error";
  }
}

function formPayload() {
  if (!els.form) return null;
  const formData = new FormData(els.form);
  const payload = {};
  CONFIG.fields.forEach(function (field) {
    const input = els.form.querySelector("[name='" + field.name + "']");
    if (!input) return;
    if (input.type === "checkbox") {
      payload[field.name] = input.checked;
    } else {
      const value = formData.get(field.name);
      if (value !== null && String(value).trim() !== "") payload[field.name] = String(value).trim();
    }
  });
  return payload;
}

async function submitCreate(event) {
  event.preventDefault();
  if (!CONFIG.hasCreate) return;
  const payload = formPayload();
  if (!payload) return;
  clearAlert();
  setBusy(true);
  try {
    const created = await request(CONFIG.resource, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload)
    });
    if (els.form) els.form.reset();
    showAlert("已新增：" + formatValue(created && created.id), "info");
    await loadItems();
  } catch (error) {
    showAlert("新增失败：" + error.message, "error");
  } finally {
    setBusy(false);
  }
}

async function removeItem(itemId) {
  if (!CONFIG.hasDelete) return;
  const confirmed = window.confirm("确认删除 ID " + itemId + " 的记录？");
  if (!confirmed) return;
  clearAlert();
  try {
    await request(CONFIG.resource + "/" + encodeURIComponent(String(itemId)), { method: "DELETE" });
    await loadItems();
  } catch (error) {
    showAlert("删除失败：" + error.message, "error");
  }
}

function bindEvents() {
  if (els.form) els.form.addEventListener("submit", submitCreate);
  if (els.refresh) els.refresh.addEventListener("click", loadItems);
  if (els.search) {
    let timer = null;
    els.search.addEventListener("input", function () {
      state.keyword = els.search.value;
      window.clearTimeout(timer);
      timer = window.setTimeout(loadItems, 220);
    });
  }
  if (els.rows) {
    els.rows.addEventListener("click", function (event) {
      const target = event.target;
      if (!(target instanceof HTMLElement)) return;
      if (target.dataset.action !== "delete") return;
      const id = Number(target.dataset.id);
      if (Number.isFinite(id) && id > 0) removeItem(id);
    });
  }
}

async function main() {
  bindEvents();
  await checkHealth();
  if (CONFIG.operations.indexOf("list") >= 0 || CONFIG.hasSearch) {
    await loadItems();
  }
  if (CONFIG.hasCreate) showAlert("提示：表单提交后会自动刷新列表。", "info");
}

main().catch(function (error) {
  showAlert("初始化失败：" + error.message, "error");
});
'''
    return _fill(
        template,
        {
            "@@PROG@@": str(blueprint.cli.prog or blueprint.name or "app"),
            "@@CONFIG@@": config,
        },
    )


# ---------------------------------------------------------------------------
# data-report：CSV 分组聚合 + 排序 + 格式化报告
# ---------------------------------------------------------------------------
def _report_config(blueprint: Blueprint) -> tuple[str, str, str]:
    """返回 (group_by, sum_field, 示例 CSV 相对路径)。"""

    operation = next(
        (item for item in _ordered_operations(blueprint) if item.name in ("report", "sum")),
        None,
    )
    group_by = (operation.group_by if operation is not None else "") or "category"
    sum_field = (operation.field if operation is not None else "") or "amount"
    data_path = role_path(blueprint, "data") or "data/sample.csv"
    return group_by, sum_field, data_path


def _report_root_expr(blueprint: Blueprint) -> str:
    """报告模块默认输入路径的项目根表达式。"""

    expr = "Path(__file__).resolve().parent"
    if package_name(blueprint):
        expr += ".parent"
    return expr


def _render_report(blueprint: Blueprint) -> str:
    group_by, sum_field, data_path = _report_config(blueprint)
    template = '''"""CSV 分组聚合报告：加载、聚合、排序、格式化（纯标准库，确定性）。"""

from __future__ import annotations

import csv
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

#: 默认输入 CSV（一键运行时无需参数）。
DEFAULT_INPUT = @@ROOT@@ / @@DATA_PATH@@
#: 默认分组列 / 汇总列（可用 CLI 参数覆盖）。
DEFAULT_GROUP_BY = @@GROUP_BY@@
DEFAULT_SUM_FIELD = @@SUM_FIELD@@


def load_csv(path: str | Path) -> list[dict[str, str]]:
    """加载 CSV（utf-8-sig 兼容 BOM）；文件缺失抛 FileNotFoundError。"""
    target = Path(path)
    if not target.is_file():
        raise FileNotFoundError(f"输入文件不存在: {target}")
    with target.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        return [dict(row) for row in reader if isinstance(row, dict)]


def to_number(value: Any) -> Decimal:
    """把 CSV 文本转成 Decimal；非法数值抛 ValueError。"""
    try:
        return Decimal(str(value).strip())
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"无法解析为数值: {value!r}") from exc


def aggregate(rows: list[dict[str, str]], group_by: str, sum_field: str) -> dict[str, Decimal]:
    """按 group_by 分组汇总 sum_field；返回按合计降序、组名升序的 {分组: 合计}。"""
    if not rows:
        return {}
    header = rows[0]
    for column in (group_by, sum_field):
        if column not in header:
            raise ValueError(f"CSV 缺少列: {column}（现有列: {', '.join(header)}）")
    totals: dict[str, Decimal] = {}
    for row in rows:
        key = str(row.get(group_by, ""))
        totals[key] = totals.get(key, Decimal("0")) + to_number(row.get(sum_field, "0"))
    return dict(sorted(totals.items(), key=lambda item: (-item[1], item[0])))


def counts(rows: list[dict[str, str]], group_by: str) -> dict[str, int]:
    """统计每个分组的记录数。"""
    result: dict[str, int] = {}
    for row in rows:
        key = str(row.get(group_by, ""))
        result[key] = result.get(key, 0) + 1
    return result


def format_report(
    groups: dict[str, Decimal],
    counts: dict[str, int],
    *,
    top: int = 0,
    title: str = "分组汇总",
) -> str:
    """把分组结果渲染成 markdown 报告（合计降序、含占比）。"""
    lines = [f"# {title}", ""]
    if not groups:
        lines.append("（无数据）")
        return "\\n".join(lines) + "\\n"
    total = sum(groups.values(), Decimal("0"))
    lines.extend(
        [
            "| 排名 | 分组 | 合计 | 记录数 | 占比 |",
            "| --- | --- | --- | --- | --- |",
        ]
    )
    items = list(groups.items())
    if top and top > 0:
        items = items[:top]
    for index, (key, value) in enumerate(items, start=1):
        share = (value / total * 100) if total else Decimal("0")
        lines.append(f"| {index} | {key} | {value} | {counts.get(key, 0)} | {share:.1f}% |")
    lines.extend(["", f"合计: {total}"])
    return "\\n".join(lines) + "\\n"


__all__ = [
    "DEFAULT_INPUT",
    "DEFAULT_GROUP_BY",
    "DEFAULT_SUM_FIELD",
    "load_csv",
    "to_number",
    "aggregate",
    "counts",
    "format_report",
]
'''
    return _fill(
        template,
        {
            "@@ROOT@@": _report_root_expr(blueprint),
            "@@DATA_PATH@@": json.dumps(data_path, ensure_ascii=False),
            "@@GROUP_BY@@": json.dumps(group_by, ensure_ascii=False),
            "@@SUM_FIELD@@": json.dumps(sum_field, ensure_ascii=False),
        },
    )


def _render_report_cli(blueprint: Blueprint, current_path: str = "") -> str:
    prog = str(blueprint.cli.prog or blueprint.name or "app")
    lines = [
        f'"""{blueprint.name or "app"} 报告 CLI：CSV 分组聚合 + 排序 + 格式化输出'
        '（退出码 0 成功 / 1 运行失败 / 2 用法错误）。"""',
        "",
        "from __future__ import annotations",
        "",
        "import argparse",
        "import json",
        "import sys",
        "import tempfile",
        "from pathlib import Path",
        "from typing import Any, Sequence",
        "",
        _import_for_file(
            blueprint,
            current_path,
            "report",
            "DEFAULT_GROUP_BY, DEFAULT_INPUT, DEFAULT_SUM_FIELD, aggregate, counts, format_report, load_csv",
        ),
        "",
        "EXIT_OK = 0",
        "EXIT_ERROR = 1",
        "EXIT_USAGE = 2",
        f"PROG = {json.dumps(prog, ensure_ascii=False)}",
        "",
        "",
        "def _emit_json(payload: Any) -> None:",
        '    """打印 JSON（Decimal 转字符串）。"""',
        "    print(json.dumps(payload, ensure_ascii=False, default=str))",
        "",
        "",
        "def build_parser() -> argparse.ArgumentParser:",
        '    """构建报告 CLI 解析器。"""',
        f'    parser = argparse.ArgumentParser(prog=PROG, description="CSV 分组聚合报告（纯标准库）")',
        '    parser.add_argument("--input", default=str(DEFAULT_INPUT), help="输入 CSV（默认 %(default)s）")',
        '    parser.add_argument("--group-by", default=DEFAULT_GROUP_BY, help="分组列（默认 %(default)s）")',
        '    parser.add_argument("--sum-field", default=DEFAULT_SUM_FIELD, help="汇总数值列（默认 %(default)s）")',
        '    parser.add_argument("--top", type=int, default=0, help="只显示前 N 组（0=全部）")',
        '    parser.add_argument("--format", choices=("markdown", "json"), default="markdown", help="输出格式")',
        '    parser.add_argument("--output", default="", help="输出文件路径（缺省打印到 stdout）")',
        '    parser.add_argument("--selftest", action="store_true", help="运行内置自检后退出")',
        "    return parser",
        "",
        "",
        "def main(argv: Sequence[str] | None = None) -> int:",
        '    """CLI 入口：返回退出码 0 成功 / 1 运行失败 / 2 用法错误。"""',
        "    parser = build_parser()",
        "    try:",
        "        options = parser.parse_args(list(argv) if argv is not None else None)",
        "    except SystemExit as exc:  # argparse 的 --help/用法错误统一转成返回码",
        "        return int(exc.code) if isinstance(exc.code, int) else EXIT_USAGE",
        "    if options.selftest:",
        "        return _run_selftest()",
        "    try:",
        "        rows = load_csv(options.input)",
        "        groups = aggregate(rows, options.group_by, options.sum_field)",
        "        if options.format == \"json\":",
        "            payload = {",
        '                "group_by": options.group_by,',
        '                "sum_field": options.sum_field,',
        '                "groups": {key: str(value) for key, value in groups.items()},',
        '                "counts": counts(rows, options.group_by),',
        "            }",
        "            text = json.dumps(payload, ensure_ascii=False, indent=2) + \"\\n\"",
        "        else:",
        "            text = format_report(groups, counts(rows, options.group_by), top=options.top)",
        "        if options.output:",
        "            target = Path(options.output)",
        "            target.parent.mkdir(parents=True, exist_ok=True)",
        '            target.write_text(text, encoding="utf-8")',
        '            print(f"报告已写入: {target}")',
        "        else:",
        '            print(text, end="" if text.endswith("\\n") else "\\n")',
        "    except (OSError, ValueError) as exc:",
        '        print(f"错误: {exc}", file=sys.stderr)',
        "        return EXIT_ERROR",
        "    return EXIT_OK",
        "",
        "",
        "def _run_selftest() -> int:",
        '    """内置自检：临时 CSV 聚合 + 排序 + 格式化，成功返回 0。"""',
        "    try:",
        '        with tempfile.TemporaryDirectory(prefix="report-selftest-") as tmp:',
        '            sample = Path(tmp) / "sample.csv"',
        f'            sample.write_text({json.dumps(_report_config(blueprint)[0] + "," + _report_config(blueprint)[1] + chr(10) + "A,10" + chr(10) + "B,20" + chr(10) + "A,5" + chr(10), ensure_ascii=False)}, encoding="utf-8")',
        "            rows = load_csv(sample)",
        "            groups = aggregate(rows, DEFAULT_GROUP_BY, DEFAULT_SUM_FIELD)",
        '            assert {key: str(value) for key, value in groups.items()} == {"B": "20", "A": "15"}',
        "            text = format_report(groups, counts(rows, DEFAULT_GROUP_BY))",
        '            assert "A" in text and "B" in text',
        '        print("selftest OK")',
        "    except Exception as exc:  # noqa: BLE001 - 自检失败只返回退出码，保留错误信息",
        '        print(f"selftest 失败: {type(exc).__name__}: {exc}", file=sys.stderr)',
        "        return EXIT_ERROR",
        "    return EXIT_OK",
    ]
    return "\n".join(lines) + "\n"


def _render_report_readme(blueprint: Blueprint) -> str:
    group_by, sum_field, data_path = _report_config(blueprint)
    lines = [
        f"# {blueprint.name or 'app'}",
        "",
        f"{blueprint.name or 'app'}：CSV 分组聚合报告 CLI（纯标准库、确定性生成）。",
        "",
        "## 目录结构",
        "",
        "```text",
    ]
    lines.extend(blueprint.modules)
    lines.extend(
        [
            "```",
            "",
            "## 快速开始",
            "",
            "```bat",
            "run.bat --help",
            f"python main.py --input {data_path} --group-by {group_by} --sum-field {sum_field}",
            "```",
            "",
            "## 参数",
            "",
            "| 参数 | 说明 |",
            "| --- | --- |",
            "| `--input` | 输入 CSV 路径（默认示例数据） |",
            "| `--group-by` | 分组列 |",
            "| `--sum-field` | 汇总数值列 |",
            "| `--top` | 只显示前 N 组（0=全部） |",
            "| `--format` | markdown / json |",
            "| `--output` | 写入文件（缺省打印到 stdout） |",
            "| `--selftest` | 运行内置自检 |",
            "",
            "## 示例数据",
            "",
            f"- `{data_path}`：列 `{group_by}`, `{sum_field}`",
            "",
            "## 退出码",
            "",
            "| 退出码 | 含义 |",
            "| --- | --- |",
            "| 0 | 成功 |",
            "| 1 | 运行失败（输入缺失/列不存在/数值非法） |",
            "| 2 | 用法错误 |",
            "",
            "## 测试",
            "",
            "```bat",
            "python -m pytest -q",
            "```",
            "",
        ]
    )
    return "\n".join(lines)


def _render_sample_csv(blueprint: Blueprint) -> str:
    group_by, sum_field, _data_path = _report_config(blueprint)
    header = f"{group_by},{sum_field}"
    rows = ["A,10", "B,20", "A,5"]
    return header + "\n" + "\n".join(rows) + "\n"


def _render_test_report(blueprint: Blueprint) -> str:
    group_by, sum_field, _data_path = _report_config(blueprint)
    sample = f"{group_by},{sum_field}\nA,10\nB,20\nA,5\n"
    lines = [
        f'"""{blueprint.name or "app"} 报告模块测试：加载/聚合/排序/格式化（pytest + tmp_path）。"""',
        "",
        "from __future__ import annotations",
        "",
        "import sys",
        "from decimal import Decimal",
        "from pathlib import Path",
        "",
        "PROJECT_ROOT = Path(__file__).resolve().parents[1]",
        "if str(PROJECT_ROOT) not in sys.path:",
        "    sys.path.insert(0, str(PROJECT_ROOT))",
        "",
        "import pytest",
        "",
        f"from {absolute_module(blueprint, 'report')} import aggregate, counts, format_report, load_csv",
        "",
        "",
        "def _sample_csv(path: Path) -> Path:",
        '    """写入固定示例 CSV（A=15, B=20）。"""',
        f'    path.write_text({json.dumps(sample, ensure_ascii=False)}, encoding="utf-8")',
        "    return path",
        "",
        "",
        "def test_load_csv_missing_raises(tmp_path: Path) -> None:",
        '    """输入缺失时抛 FileNotFoundError。"""',
        "    with pytest.raises(FileNotFoundError):",
        '        load_csv(tmp_path / "missing.csv")',
        "",
        "",
        "def test_aggregate_sorted_desc(tmp_path: Path) -> None:",
        '    """聚合结果按合计降序排列，数值用 Decimal 精确求和。"""',
        '    rows = load_csv(_sample_csv(tmp_path / "sample.csv"))',
        f'    groups = aggregate(rows, {group_by!r}, {sum_field!r})',
        '    assert list(groups) == ["B", "A"]',
        '    assert groups["A"] == Decimal("15")',
        '    assert groups["B"] == Decimal("20")',
        f'    assert counts(rows, {group_by!r}) == {{"A": 2, "B": 1}}',
        "",
        "",
        "def test_format_report_contains_table(tmp_path: Path) -> None:",
        '    """格式化报告包含表头、分组与合计。"""',
        '    rows = load_csv(_sample_csv(tmp_path / "sample.csv"))',
        f'    groups = aggregate(rows, {group_by!r}, {sum_field!r})',
        f'    text = format_report(groups, counts(rows, {group_by!r}))',
        '    assert "| 排名 |" in text',
        '    assert "B" in text and "A" in text',
        '    assert "合计: 35" in text',
        "",
        "",
        "def test_bad_number_raises(tmp_path: Path) -> None:",
        '    """非法数值列抛 ValueError（不静默算错）。"""',
        '    path = tmp_path / "bad.csv"',
        f'    path.write_text({json.dumps(f"{group_by},{sum_field}\nA,x\n", ensure_ascii=False)}, encoding="utf-8")',
        "    with pytest.raises(ValueError):",
        f'        aggregate(load_csv(path), {group_by!r}, {sum_field!r})',
        "",
        "",
        "def test_empty_rows_returns_empty(tmp_path: Path) -> None:",
        '    """空 CSV 返回空聚合结果。"""',
        '    path = tmp_path / "empty.csv"',
        f'    path.write_text({json.dumps(f"{group_by},{sum_field}\n", ensure_ascii=False)}, encoding="utf-8")',
        '    assert aggregate(load_csv(path), "--group--", "--sum--") == {}',
        "",
    ]
    return "\n".join(lines)


def _render_report_test_cli(blueprint: Blueprint) -> str:
    group_by, sum_field, _data_path = _report_config(blueprint)
    sample = f"{group_by},{sum_field}\nA,10\nB,20\nA,5\n"
    lines = [
        f'"""{blueprint.name or "app"} 报告 CLI 测试：main([...]) 返回码与输出（capsys + tmp_path）。"""',
        "",
        "from __future__ import annotations",
        "",
        "import json",
        "import sys",
        "from pathlib import Path",
        "",
        "PROJECT_ROOT = Path(__file__).resolve().parents[1]",
        "if str(PROJECT_ROOT) not in sys.path:",
        "    sys.path.insert(0, str(PROJECT_ROOT))",
        "",
        f"from {absolute_module(blueprint, 'cli')} import EXIT_ERROR, EXIT_OK, EXIT_USAGE, build_parser, main",
        "",
        "",
        "def _sample_csv(tmp_path: Path) -> Path:",
        '    """写入固定示例 CSV（A=15, B=20）。"""',
        '    path = tmp_path / "sample.csv"',
        f'    path.write_text({json.dumps(sample, ensure_ascii=False)}, encoding="utf-8")',
        "    return path",
        "",
        "",
        "def test_help_returns_zero(capsys) -> None:",
        '    """``--help`` 必须退出码 0。"""',
        '    assert main(["--help"]) == EXIT_OK',
        '    assert "usage" in capsys.readouterr().out.lower()',
        "    assert build_parser().prog",
        "",
        "",
        "def test_usage_error_returns_two(tmp_path: Path, capsys) -> None:",
        '    """非法 --format 属于用法错误（退出码 2）。"""',
        '    assert main(["--input", str(_sample_csv(tmp_path)), "--format", "pdf"]) == EXIT_USAGE',
        "",
        "",
        "def test_json_report(tmp_path: Path, capsys) -> None:",
        '    """json 输出包含分组汇总与记录数。"""',
        "    data = _sample_csv(tmp_path)",
        '    assert main(["--input", str(data), "--format", "json"]) == EXIT_OK',
        "    payload = json.loads(capsys.readouterr().out.strip())",
        '    assert payload["groups"] == {"A": "15", "B": "20"}',
        '    assert payload["counts"] == {"A": 2, "B": 1}',
        "",
        "",
        "def test_missing_input_returns_one(tmp_path: Path, capsys) -> None:",
        '    """输入文件缺失属于运行失败（退出码 1）。"""',
        '    assert main(["--input", str(tmp_path / "missing.csv")]) == EXIT_ERROR',
        "",
        "",
        "def test_selftest_returns_zero(capsys) -> None:",
        '    """内置自检可独立运行且返回 0。"""',
        '    assert main(["--selftest"]) == EXIT_OK',
        '    assert "selftest OK" in capsys.readouterr().out',
        "",
    ]
    return "\n".join(lines)


