"""确定性代码生成器（纯查表 + 模板渲染，无 LLM/无随机）。

接口：
    generate_all(bp: Blueprint) -> dict[str, str]      # 生成模块全部文件
    generate(task: TaskCard, bp: Blueprint) -> dict[str, str]  # 按任务文件/角色生成
    catalog() -> list[dict]                            # 能力目录（kind/roles/storage）
    public_symbols(bp) -> list[dict]                   # 生成器声明的公开符号
    unsupported_reasons(bp) -> list[str]               # 能力边界说明（空=可生成）

硬性要求：
1. 生成内容必须真实可运行（models/store/service/cli/tests/README/run.bat 全部有实现）；
2. 文件集合严格等于蓝图 ``modules`` 键（modules 为空时使用确定性默认布局）；
3. 同一蓝图两次生成内容完全一致（模板无时间戳/随机）；
4. 无法生成时返回空 dict 并提供 ``unsupported_reasons``，绝不写 TODO 占位冒充完成。
"""

from __future__ import annotations

import copy
import re
from pathlib import PurePosixPath
from typing import Any

from ..schemas import Blueprint, TaskCard
from . import templates
from .blueprint import SUPPORTED_KINDS, SUPPORTED_STORAGE

#: crud-cli 默认布局（蓝图未声明 modules 时使用）
_CRUD_ROLES: tuple[str, ...] = (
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
)
#: data-report 默认布局
_REPORT_ROLES: tuple[str, ...] = (
    "init",
    "report",
    "cli",
    "entry",
    "test_report",
    "test_cli",
    "readme",
    "run_bat",
    "data",
)
#: http-json-api 默认布局（含 Web UI 静态资源）
_HTTP_ROLES: tuple[str, ...] = (
    "init",
    "models",
    "store",
    "service",
    "api",
    "entry",
    "test_store",
    "test_service",
    "test_api",
    "web_html",
    "web_css",
    "web_js",
    "readme",
    "run_bat",
)


def _default_package(blueprint: Blueprint) -> str:
    """把项目名转成合法包名（expense-cli -> expense_cli）。"""

    raw = re.sub(r"[^A-Za-z0-9_]+", "_", str(blueprint.name or "app")).strip("_").lower()
    if not raw:
        raw = "app"
    if raw[0].isdigit():
        raw = f"app_{raw}"
    return raw[:40]


def default_modules(blueprint: Blueprint) -> dict[str, str]:
    """蓝图未声明 modules 时的默认文件布局（确定性，与 kind 对应）。"""

    kind = (blueprint.kind or "").strip().lower()
    package = _default_package(blueprint)
    modules: dict[str, str] = {}
    if kind == "http-json-api":
        modules[f"{package}/__init__.py"] = "init"
        modules[f"{package}/models.py"] = "models"
        modules[f"{package}/store.py"] = "store"
        modules[f"{package}/service.py"] = "service"
        modules[f"{package}/api.py"] = "api"
        modules["main.py"] = "entry"
        modules["tests/test_store.py"] = "test_store"
        modules["tests/test_service.py"] = "test_service"
        modules["tests/test_api.py"] = "test_api"
        modules["web/index.html"] = "web_html"
        modules["web/styles.css"] = "web_css"
        modules["web/app.js"] = "web_js"
        modules["README.md"] = "readme"
        modules["run.bat"] = "run_bat"
        return modules
    if kind == "data-report":
        modules[f"{package}/__init__.py"] = "init"
        modules[f"{package}/report.py"] = "report"
        modules[f"{package}/cli.py"] = "cli"
        modules["main.py"] = "entry"
        modules["tests/test_report.py"] = "test_report"
        modules["tests/test_cli.py"] = "test_cli"
        modules["README.md"] = "readme"
        modules["run.bat"] = "run_bat"
        modules["data/sample.csv"] = "data"
        return modules
    modules[f"{package}/__init__.py"] = "init"
    modules[f"{package}/models.py"] = "models"
    modules[f"{package}/store.py"] = "store"
    modules[f"{package}/service.py"] = "service"
    modules[f"{package}/cli.py"] = "cli"
    modules["main.py"] = "entry"
    modules["tests/test_store.py"] = "test_store"
    modules["tests/test_cli.py"] = "test_cli"
    modules["README.md"] = "readme"
    modules["run.bat"] = "run_bat"
    return modules


def module_map(blueprint: Blueprint) -> dict[str, str]:
    """返回实际使用的 ``path -> role`` 映射（声明优先，缺省默认布局）。"""

    declared = {_normalize_path(path): str(role) for path, role in blueprint.modules.items()}
    return declared or default_modules(blueprint)


def _normalize_path(path: str) -> str:
    text = str(path or "").strip().replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    return text


def _with_modules(blueprint: Blueprint) -> Blueprint:
    """返回带实际 modules 的蓝图副本（渲染时需要从路径推断包名/导入）。"""

    modules = module_map(blueprint)
    if dict(blueprint.modules) == modules:
        return blueprint
    clone = copy.deepcopy(blueprint)
    clone.modules = dict(modules)
    return clone


def unsupported_reasons(blueprint: Blueprint) -> list[str]:
    """能力边界说明：无法确定性生成的原因列表（空=可生成）。"""

    if blueprint is None:
        return ["蓝图为空"]
    reasons = list(templates.unsupported_reasons(blueprint))
    if not reasons and not module_map(blueprint):
        reasons.append("modules 为空且无法推断默认布局")
    return reasons


def generate_all(blueprint: Blueprint) -> dict[str, str]:
    """按蓝图生成全部文件内容（``path -> content``，顺序稳定）。

    无法生成（kind/storage/角色不支持、字段不足等）时返回空 dict；调用方应使用
    ``unsupported_reasons`` 给出明确的能力边界说明，禁止把空结果当成完成。
    """

    if blueprint is None:
        return {}
    try:
        reasons = unsupported_reasons(blueprint)
        if reasons:
            return {}
        prepared = _with_modules(blueprint)
        files: dict[str, str] = {}
        for path, role in prepared.modules.items():
            files[path] = templates.render_role(prepared, role, current_path=path)
        return files
    except templates.TemplateError:
        return {}


def generate(task: TaskCard, blueprint: Blueprint | None) -> dict[str, str]:
    """按任务生成文件：

    - ``task.files`` 非空：只生成这些路径（单文件任务，路径必须属于蓝图 modules）；
    - ``task.files`` 为空：按 ``task.detail["role"]`` 生成该角色的全部文件；
    - 其它情况返回空 dict（由 runner 报能力边界，不猜内容）。
    """

    if blueprint is None or task is None:
        return {}
    full = generate_all(blueprint)
    if not full:
        return {}
    if task.files:
        wanted = [_normalize_path(path) for path in task.files]
        return {path: full[path] for path in wanted if path in full}
    role = str((task.detail or {}).get("role") or "").strip()
    if role:
        modules = module_map(blueprint)
        selected = {path: content for path, content in full.items() if modules.get(path) == role}
        if selected:
            return selected
    return {}


def public_symbols(blueprint: Blueprint) -> list[dict[str, str]]:
    """生成器声明的公开符号（文件/名称/种类），供 AST 契约自检。"""

    if blueprint is None:
        return []
    prepared = _with_modules(blueprint)
    return templates.public_symbols(prepared)


def catalog() -> list[dict[str, Any]]:
    """能力目录：kind / storage / 模块角色 / 支持的操作与公开符号约定。"""

    return [
        {
            "kind": "crud-cli",
            "supported": True,
            "storages": ["json", "csv"],
            "roles": list(_CRUD_ROLES),
            "operations": ["add", "list", "get", "update", "delete", "search", "sum", "report"],
            "generates": ["models.py", "store.py", "service.py", "cli.py", "main.py", "tests/", "README.md", "run.bat"],
            "service_naming": {
                "add": "add_<singular>(store, <字段...>)",
                "list": "list_<plural>(store)",
                "get": "get_<singular>(store, item_id)",
                "update": "update_<singular>(store, item_id, **fields)",
                "delete": "delete_<singular>(store, item_id)",
                "search": "search_<plural>(store, keyword)",
                "sum": "summarize(store, field=..., group_by=...)",
            },
            "store_class": {"json": "JsonStore", "csv": "CsvStore"},
            "notes": [
                "interfaces 声明优先（签名原文照抄），缺失时按命名约定生成；",
                "id 一律 max(已有 id)+1；JSON 原子写 temp+os.replace；CSV 用 DictReader/utf-8-sig；",
                "CLI 退出码 0 成功 / 1 运行失败 / 2 用法错误，--help 退出码 0。",
            ],
        },
        {
            "kind": "data-report",
            "supported": True,
            "storages": ["csv"],
            "roles": list(_REPORT_ROLES),
            "operations": ["report", "sum"],
            "generates": ["report.py", "cli.py", "main.py", "data/sample.csv", "tests/", "README.md", "run.bat"],
            "service_naming": {
                "report": "load_csv / aggregate / counts / format_report",
            },
            "notes": ["CSV 分组聚合、按合计降序排序、markdown/json 两种输出。"],
        },
        {
            "kind": "http-json-api",
            "supported": True,
            "storages": ["sqlite"],
            "roles": list(_HTTP_ROLES),
            "operations": ["create/add", "list", "get", "update", "delete", "search", "summary/sum"],
            "generates": [
                "models.py",
                "store.py(SqliteStore)",
                "service.py",
                "api.py(BaseHTTPRequestHandler)",
                "main.py(--selftest)",
                "web/index.html",
                "web/styles.css",
                "web/app.js",
                "tests/",
                "README.md",
                "run.bat",
            ],
            "service_naming": {
                "add": "add_<singular>(store, <字段...>)",
                "list": "list_<plural>(store)",
                "get": "get_<singular>(store, item_id)",
                "update": "update_<singular>(store, item_id, **fields)",
                "delete": "delete_<singular>(store, item_id)",
                "search": "search_<plural>(store, keyword)",
                "sum": "summarize(store, field=..., group_by=...)",
            },
            "store_class": {"sqlite": "SqliteStore"},
            "http": {
                "framework": "标准库 http.server.BaseHTTPRequestHandler + ThreadingHTTPServer",
                "routes": {
                    "GET /health": "健康检查",
                    "POST /<resource>": "创建（201；400/409）",
                    "GET /<resource>": "列表 / ?keyword= 搜索",
                    "GET /<resource>/{id}": "单条（404 不存在）",
                    "PUT|PATCH /<resource>/{id}": "更新",
                    "DELETE /<resource>/{id}": "删除",
                    "GET /stats/sum": "分组汇总",
                },
                "errors": "400 校验失败 / 404 路由或记录不存在 / 405 方法不允许 / 409 唯一冲突 / 500 内部错误",
            },
            "notes": [
                "storage 固定 sqlite（其余 storage 严格校验报错，不静默降级）；",
                "`python main.py --selftest` 用临时 db + 随机端口 + urllib 真实请求做端到端自检；",
                "生成的 tests/ 覆盖 store/service 单测 + 真实端口 API 集成测试（均纯标准库）；",
                "web/ 为可选 Web UI（index.html/styles.css/app.js）：设计 tokens 优先取 dah.bridge.design，缺失时内置 fallback；"
                "api.py 增加 GET / 与 /static/* 静态路由，app.js 以 fetch + textContent 渲染（防 XSS）。",
            ],
        },
        {
            "kind": "scaffold",
            "supported": False,
            "reason": "scaffold 只提供结构/验收，不生成业务代码（不写 TODO 占位冒充完成）",
        },
    ]


__all__ = [
    "generate_all",
    "generate",
    "catalog",
    "public_symbols",
    "unsupported_reasons",
    "default_modules",
    "module_map",
]
