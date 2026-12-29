"""合成大型项目压测：确定性生成合法 SPEC.md + Blueprint，快速跑「解析→计划→规模校验→生成→编译」。

用途（对应“大项目能力”验收）：
- ``synthetic_spec(module_count, kind)``：生成 N 个业务模块的合成项目（默认 crud-cli：
  每模块 models/store/service/cli + 测试，另有入口/README/run.bat/总测试）；
  返回 SPEC.md 文本、SpecDoc、Blueprint，可直接喂 ``dah.planner`` / ``dah.patterns``；
- ``stress_plan(module_count, kind, ...)``：快速模式（不跑 guard 门禁）——
  parse_blueprint → planner.plan_project → validate_plan/validate_scale →
  patterns.generate_all → 写临时目录 → compileall，输出任务数/层数/耗时；
- ``stress_large(module_count=12)``：12 模块 40+ 任务 DAG 压测（层数/并行宽度/关键路径/耗时）；
- ``main(argv)``：CLI 友好入口：``python -m dah.bigproject.stress --modules 12 --json``。

全部确定性：同一 module_count/kind 生成的 SPEC 文本与蓝图完全一致（无时间戳/随机）。
"""

from __future__ import annotations

import argparse
import compileall
import contextlib
import io
import json
import tempfile
import time
from pathlib import Path
from typing import Any

from .. import planner, patterns, spec as spec_module, util
from ..schemas import (
    Blueprint,
    CLISpec,
    EntitySpec,
    FieldSpec,
    OperationSpec,
    SpecDoc,
)
from .scale import module_graph, plan_milestones, validate_scale

#: 支持的合成项目类型。
SYNTH_KINDS: tuple[str, ...] = ("crud-cli", "data-report")
#: 版本标记（写进 SPEC 便于人工区分）。
SYNTH_VERSION = "v0.2"


class SyntheticSpec(str):
    """合成 SPEC 文本（str 子类，可直接喂 ``spec.from_markdown`` / ``parse_blueprint``）。

    同时挂载结构化信息（``.spec`` / ``.blueprint`` / ``.module_count`` 等），并支持
    Mapping 风格的 ``bundle["blueprint"]`` 访问，兼容“要 SPEC.md 文本”与“要蓝图对象”两种用法。
    """

    def __new__(cls, markdown: str, **attributes: Any) -> "SyntheticSpec":
        obj = super().__new__(cls, markdown)
        obj.spec_markdown = markdown
        for key, value in attributes.items():
            setattr(obj, key, value)
        return obj

    def __getitem__(self, key: Any) -> Any:
        if isinstance(key, str):
            return getattr(self, key)
        return super().__getitem__(key)

    def get(self, key: str, default: Any = None) -> Any:
        return getattr(self, key, default)

    def keys(self) -> list[str]:
        return list(self._mapping_keys())

    def to_dict(self) -> dict[str, Any]:
        return {key: getattr(self, key) for key in self._mapping_keys()}

    @staticmethod
    def _mapping_keys() -> tuple[str, ...]:
        return (
            "project_key",
            "name",
            "kind",
            "module_count",
            "spec_markdown",
            "spec",
            "blueprint",
            "files",
            "module_paths",
            "version",
            "warnings",
        )


def synthetic_spec(module_count: int = 8, kind: str = "crud-cli") -> SyntheticSpec:
    """生成 N 个业务模块的合成项目（返回 SPEC.md 文本 + 结构化蓝图，全部确定性）。

    返回 ``SyntheticSpec``（str 子类）：``str(result)`` 就是合法 SPEC.md，可直接喂
    ``spec.from_markdown`` / ``patterns.parse_blueprint``；同时 ``result.blueprint`` /
    ``result.spec`` / ``result["blueprint"]`` 可直接拿结构化对象。
    """

    count = _coerce_count(module_count)
    normalized_kind = str(kind or "crud-cli").strip().lower()
    if normalized_kind not in SYNTH_KINDS:
        raise ValueError(f"不支持的合成项目类型: {kind!r}（支持: {', '.join(SYNTH_KINDS)}）")
    if normalized_kind == "data-report":
        blueprint = _build_report_blueprint(count)
        project_key = f"synth-report-{count:02d}"
        goal = f"合成 data-report 项目：{count} 个模块的 CSV 分组聚合报告"
        success = ["pytest 全绿", "python main.py --help 退出码 0", "report 模块可聚合示例 CSV"]
    else:
        blueprint = _build_crud_blueprint(count)
        project_key = f"synth-crud-{count:02d}"
        goal = f"合成 crud-cli 项目：{count} 个模块的增删改查/搜索/汇总 CLI"
        success = ["pytest 全绿", "python main.py --help 退出码 0", "add/list/search/sum 子命令可用"]
    spec_markdown = _render_spec_markdown(project_key, goal, success, blueprint)
    spec_doc = _load_spec_doc(spec_markdown, project_key)
    return SyntheticSpec(
        spec_markdown,
        project_key=project_key,
        name=project_key,
        kind=normalized_kind,
        module_count=count,
        spec=spec_doc,
        blueprint=blueprint,
        files=len(blueprint.modules),
        module_paths=list(blueprint.modules),
        version=SYNTH_VERSION,
        warnings=[],
    )


def stress_plan(
    module_count: int = 8,
    kind: str = "crud-cli",
    *,
    workspace: str | Path | None = None,
    compile_generated: bool = True,
    keep: bool = False,
) -> dict[str, Any]:
    """快速压测（不跑 guard 门禁）：parse → plan → validate → generate_all → compileall。"""

    started = time.perf_counter()
    bundle = synthetic_spec(module_count, kind)
    phases: dict[str, int] = {}

    mark = time.perf_counter()
    spec_text = bundle["spec_markdown"]
    parsed = patterns.parse_blueprint(spec_text)
    blueprint = bundle["blueprint"]
    parse_problems = patterns.validate_blueprint(parsed)
    same_modules = list(parsed.modules) == list(blueprint.modules)
    phases["parse_ms"] = int((time.perf_counter() - mark) * 1000)

    effective = parsed if parsed.modules else blueprint
    files_expected = len(effective.modules)
    mark = time.perf_counter()
    plan = planner.plan_project(bundle["spec"], blueprint=effective)
    plan_problems = planner.validate_plan(plan)
    scale_problems = validate_scale(plan)
    phases["plan_ms"] = int((time.perf_counter() - mark) * 1000)

    mark = time.perf_counter()
    generated = patterns.generate_all(effective)
    phases["generate_ms"] = int((time.perf_counter() - mark) * 1000)

    temp_dir: tempfile.TemporaryDirectory[str] | None = None
    if workspace is None:
        temp_dir = tempfile.TemporaryDirectory(prefix=f"dah-stress-{bundle['kind']}-")
        target = Path(temp_dir.name) / bundle["project_key"]
    else:
        target = Path(workspace)
    target.mkdir(parents=True, exist_ok=True)
    # 压测输出是临时目录，用普通写（不强制原子写，避免 Windows 实时防护把 77 个文件的
    # tempfile+replace 放大成数秒）；真实项目中仍由 runner 的原子写落盘。
    for relative, content in generated.items():
        path = target / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    compile_ok = False
    compile_output = ""
    phases["compile_ms"] = 0
    if compile_generated and generated:
        mark = time.perf_counter()
        buffer = io.StringIO()
        try:
            with contextlib.redirect_stdout(buffer), contextlib.redirect_stderr(buffer):
                # 单进程 compileall：确定性最好（workers>1 在 Windows 会走 multiprocessing，
                # 从不同入口（pytest/脚本）调用时行为不一致，可能误报失败）。
                compile_ok = bool(compileall.compile_dir(str(target), quiet=1, force=True))
        except Exception as exc:  # noqa: BLE001 - 编译异常也要结构化返回
            compile_ok = False
            compile_output = f"{type(exc).__name__}: {exc}"
        compile_output = compile_output or util.clip(buffer.getvalue().strip(), 800)
        phases["compile_ms"] = int((time.perf_counter() - mark) * 1000)

    graph = module_graph(effective)
    milestones = plan_milestones(plan, max_tasks_per_milestone=6)
    layer_sizes = [len(layer) for layer in plan.layers]
    elapsed_ms = int((time.perf_counter() - started) * 1000)
    phases["total_ms"] = elapsed_ms
    files_match = set(generated) == set(effective.modules) if generated else False

    workspace_path = str(target)
    if temp_dir is not None and not keep:
        temp_dir.cleanup()
        workspace_path = ""

    ok = bool(
        generated
        and files_match
        and not parse_problems
        and not plan_problems
        and not scale_problems
        and compile_ok
    )
    return {
        "project_key": bundle["project_key"],
        "kind": bundle["kind"],
        "module_count": bundle["module_count"],
        "files_expected": files_expected,
        "files_generated": len(generated),
        "files_match": files_match,
        "parse_modules_match": same_modules,
        "parse_problems": parse_problems,
        "plan_problems": plan_problems,
        "scale_problems": scale_problems,
        "tasks": len(plan.tasks),
        "layers": len(plan.layers),
        "layer_sizes": layer_sizes,
        "parallel_width": max(layer_sizes, default=0),
        "milestones": len(milestones),
        "graph_levels": graph["levels_total"],
        "graph_parallel_width": graph["parallel_width"],
        "critical_path": graph["critical_path"],
        "critical_path_length": graph["critical_path_length"],
        "compile_ok": compile_ok,
        "compile_output": compile_output,
        "elapsed_ms": elapsed_ms,
        "phases_ms": phases,
        "workspace": workspace_path,
        "ok": ok,
    }


def stress_large(module_count: int = 12, kind: str = "crud-cli", **kwargs: Any) -> dict[str, Any]:
    """12 模块大项目压测：要求任务数 ≥40、层数 ≥4（默认 crud-cli）。"""

    report = stress_plan(module_count, kind, **kwargs)
    report["tasks_ge_40"] = int(report["tasks"]) >= 40
    report["layers_ge_4"] = int(report["layers"]) >= 4
    report["large_ok"] = bool(report["ok"] and report["tasks_ge_40"] and report["layers_ge_4"])
    return report


# ---------------------------------------------------------------------------
# 蓝图构造
# ---------------------------------------------------------------------------
def _build_crud_blueprint(count: int) -> Blueprint:
    """N 模块 crud-cli 蓝图：每模块 5 个源文件 + 1 个测试；根入口/README/run.bat/总测试。"""

    package = f"synth{count:02d}"
    modules: dict[str, str] = {f"{package}/__init__.py": "init"}
    for index in range(1, count + 1):
        module = f"{package}/mod_{index:02d}"
        modules[f"{module}/__init__.py"] = "init"
        modules[f"{module}/models.py"] = "models"
        modules[f"{module}/store.py"] = "store"
        modules[f"{module}/service.py"] = "service"
        modules[f"{module}/cli.py"] = "cli"
        modules[f"tests/test_mod_{index:02d}_store.py"] = "test_store"
    modules["main.py"] = "entry"
    modules["tests/test_cli.py"] = "test_cli"
    modules["README.md"] = "readme"
    modules["run.bat"] = "run_bat"
    service_path = f"{package}/mod_01/service.py"
    return Blueprint(
        name=f"synth-crud-{count:02d}",
        kind="crud-cli",
        storage="json",
        entity=EntitySpec(
            name="Item",
            table="items",
            id_field="id",
            fields=[
                FieldSpec(name="id", type="int", description="主键"),
                FieldSpec(name="name", type="str", description="名称"),
                FieldSpec(name="amount", type="int", description="数量/金额"),
                FieldSpec(name="note", type="str", required=False, default="", description="备注"),
            ],
        ),
        operations=[
            OperationSpec(name="add", command="add", args=["name", "amount", "note"], description="新增记录"),
            OperationSpec(name="list", command="list", description="列出全部记录"),
            OperationSpec(name="search", command="search", opts=["keyword"], description="按关键字查询"),
            OperationSpec(
                name="sum",
                command="sum",
                field="amount",
                group_by="name",
                description="按名称汇总金额",
            ),
        ],
        cli=CLISpec(
            prog=f"synth{count:02d}",
            entry="main.py",
            commands=["add", "list", "search", "sum"],
            selftest=True,
        ),
        modules=modules,
        interfaces=[
            f"# {service_path}",
            'def add_item(store, name, amount, note="") -> dict',
            "def list_items(store) -> list[dict]",
            "def search_items(store, keyword) -> list[dict]",
            'def summarize(store, field="amount", group_by="name") -> dict',
        ],
        dependencies=[],
        quality=["stdlib-only", "atomic-write", "deterministic"],
        acceptance=[f"{count} 个模块、pytest 全绿", "python main.py --help 退出码 0"],
    )


def _build_report_blueprint(count: int) -> Blueprint:
    """N 模块 data-report 蓝图：每模块 report.py + 测试；根 report CLI/入口/示例 CSV。"""

    package = f"synthrep{count:02d}"
    modules: dict[str, str] = {f"{package}/__init__.py": "init"}
    for index in range(1, count + 1):
        module = f"{package}/mod_{index:02d}"
        modules[f"{module}/__init__.py"] = "init"
        modules[f"{module}/report.py"] = "report"
        modules[f"tests/test_mod_{index:02d}_report.py"] = "test_report"
    modules[f"{package}/cli.py"] = "cli"
    modules["main.py"] = "entry"
    modules["tests/test_cli.py"] = "test_cli"
    modules["README.md"] = "readme"
    modules["run.bat"] = "run_bat"
    return Blueprint(
        name=f"synth-report-{count:02d}",
        kind="data-report",
        storage="csv",
        operations=[
            OperationSpec(
                name="report",
                command="report",
                field="amount",
                group_by="category",
                description="按分类汇总金额",
            )
        ],
        cli=CLISpec(
            prog=f"synthrep{count:02d}",
            entry="main.py",
            commands=["report"],
            selftest=True,
        ),
        modules=modules,
        dependencies=[],
        quality=["stdlib-only", "deterministic"],
        acceptance=[f"{count} 个报告模块、pytest 全绿", "python main.py --help 退出码 0"],
    )


# ---------------------------------------------------------------------------
# SPEC.md 渲染
# ---------------------------------------------------------------------------
def _render_spec_markdown(project_key: str, goal: str, success: list[str], blueprint: Blueprint) -> str:
    lines: list[str] = [
        f"# {project_key} 合成大项目（{SYNTH_VERSION}）",
        "",
        "## 目标",
        "",
        goal + "；纯标准库、确定性生成、按里程碑分层验收。",
        "",
        "## 目录结构",
        "",
        "```text",
        *list(blueprint.modules),
        "```",
        "",
    ]
    if blueprint.entity.fields:
        lines.extend(["## 实体字段", "", "| 字段 | 类型 | 必填 | 说明 |", "| --- | --- | --- | --- |"])
        for field in blueprint.entity.fields:
            required = "是" if field.required else "否"
            default = "" if field.default is None else f"默认值: {field.default}"
            lines.append(f"| {field.name} | {field.type} | {required} | {field.description or default} |")
        lines.append("")
    lines.extend(["## 公开接口", "", "```python", *list(blueprint.interfaces), "```", ""])
    lines.extend(["## 操作", ""])
    for operation in blueprint.operations:
        lines.append(f"- {operation.name}")
    lines.extend(["", "## 命令行", "", "```text"])
    for operation in blueprint.operations:
        lines.append(_operation_example(blueprint, operation))
    lines.extend(["```", "", "## 存储", "", "JSON 文件（原子写入；缺失按空集合）" if blueprint.storage == "json" else "CSV 文件（utf-8-sig；缺失按空集合）"])
    lines.extend(["", "## 依赖", "", "仅使用标准库（无第三方依赖）。", "", "## 硬约束", ""])
    lines.extend(
        [
            "- 仅标准库",
            "- 公开接口签名不可改",
            "- 生成内容确定性（无时间戳/随机）",
            f"- 模块数固定为 {blueprint.modules and _count_modules(blueprint)} 个业务模块",
        ]
    )
    lines.extend(["", "## 成功标准", ""])
    lines.extend(f"- {item}" for item in success)
    lines.extend(
        [
            "",
            "## 蓝图说明",
            "",
            "本 SPEC 的结构化章节（目录结构/实体字段/公开接口/操作/命令行/存储）即确定性蓝图输入，",
            "`dah.patterns.parse_blueprint` 可直接解析；同一 module_count 生成结果完全一致。",
            "",
        ]
    )
    return "\n".join(lines)


def _operation_example(blueprint: Blueprint, operation: OperationSpec) -> str:
    command = operation.command or operation.name
    if operation.name == "add":
        parts = []
        for field_name in operation.args:
            spec = next((field for field in blueprint.entity.fields if field.name == field_name), None)
            value = "1" if spec is not None and spec.type == "int" else f"<{field_name}>"
            parts.append(f"--{field_name} {value}")
        return f"python main.py {command} " + " ".join(parts)
    if operation.name == "search":
        return f"python main.py {command} --keyword <keyword>"
    if operation.name == "sum":
        return f"python main.py {command} --group-by {operation.group_by or 'category'}"
    if operation.name == "report":
        return "python main.py --format markdown"
    return f"python main.py {command}"


def _count_modules(blueprint: Blueprint) -> int:
    modules = [path for path in blueprint.modules if "/mod_" in path]
    return len({path.split("/mod_")[1].split("/")[0] for path in modules})


def blueprint_to_mapping(blueprint: Blueprint) -> dict[str, Any]:
    """Blueprint -> 可 JSON 序列化 dict（写进 SPEC 的「## 蓝图」块；与 schemas 字段对齐）。"""

    return {
        "name": blueprint.name,
        "kind": blueprint.kind,
        "storage": blueprint.storage,
        "entity": {
            "name": blueprint.entity.name,
            "table": blueprint.entity.table,
            "id_field": blueprint.entity.id_field,
            "fields": [
                {
                    "name": field.name,
                    "type": field.type,
                    "required": field.required,
                    "default": field.default,
                    "description": field.description,
                }
                for field in blueprint.entity.fields
            ],
        },
        "operations": [
            {
                "name": operation.name,
                "command": operation.command,
                "args": list(operation.args),
                "opts": list(operation.opts),
                "field": operation.field,
                "group_by": operation.group_by,
                "description": operation.description,
            }
            for operation in blueprint.operations
        ],
        "cli": {
            "prog": blueprint.cli.prog,
            "entry": blueprint.cli.entry,
            "commands": list(blueprint.cli.commands),
            "selftest": bool(blueprint.cli.selftest),
        },
        "modules": dict(blueprint.modules),
        "interfaces": list(blueprint.interfaces),
        "dependencies": list(blueprint.dependencies),
        "quality": list(blueprint.quality),
        "acceptance": list(blueprint.acceptance),
        "data_files": list(blueprint.data_files),
        "warnings": list(blueprint.warnings),
    }


def _load_spec_doc(spec_markdown: str, project_key: str) -> SpecDoc:
    """优先用 spec.from_markdown 解析（与 CLI/驱动一致），失败降级为最小 SpecDoc。"""

    try:
        spec_doc = spec_module.from_markdown(spec_markdown)
    except Exception:  # noqa: BLE001 - 压测不因 spec 解析器异常中断
        spec_doc = SpecDoc()
    spec_doc.project_key = project_key
    if not spec_doc.goal:
        spec_doc.goal = f"合成大项目 {project_key}"
    return spec_doc


def _coerce_count(module_count: int) -> int:
    try:
        count = int(module_count)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"module_count 必须是整数: {module_count!r}") from exc
    if count < 1 or count > 64:
        raise ValueError(f"module_count 超出范围 1..64: {count}")
    return count


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def main(argv: list[str] | None = None) -> int:
    """CLI 入口：``python -m dah.bigproject.stress --modules 12 --kind crud-cli --json``。"""

    parser = argparse.ArgumentParser(prog="dah-bigproject-stress", description="合成大项目压测（不跑 guard 门禁）")
    parser.add_argument("-n", "--modules", type=int, default=12, help="业务模块数（默认 12）")
    parser.add_argument("--kind", choices=SYNTH_KINDS, default="crud-cli", help="项目类型")
    parser.add_argument("--workspace", default="", help="生成到指定目录（缺省=临时目录并在结束后清理）")
    parser.add_argument("--keep", action="store_true", help="保留临时生成目录")
    parser.add_argument("--no-compile", action="store_true", help="跳过 compileall")
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    args = parser.parse_args(list(argv) if argv is not None else None)
    report = stress_plan(
        args.modules,
        args.kind,
        workspace=args.workspace or None,
        compile_generated=not args.no_compile,
        keep=args.keep,
    )
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(
            f"合成项目 {report['project_key']}：{report['module_count']} 模块 / "
            f"{report['files_generated']}/{report['files_expected']} 文件 / "
            f"{report['tasks']} 任务 / {report['layers']} 层 / 并行宽度 {report['parallel_width']}"
        )
        print(f"  compileall: {'通过' if report['compile_ok'] else '失败'}  耗时: {report['elapsed_ms']}ms")
        print(f"  phases: {report['phases_ms']}")
        if report["parse_problems"]:
            print(f"  解析问题: {report['parse_problems'][:3]}")
        if report["plan_problems"]:
            print(f"  计划问题: {report['plan_problems'][:3]}")
        if report["scale_problems"]:
            print(f"  规模问题: {report['scale_problems'][:3]}")
    return 0 if report["ok"] else 1


__all__ = [
    "SYNTH_KINDS",
    "SyntheticSpec",
    "synthetic_spec",
    "stress_plan",
    "stress_large",
    "blueprint_to_mapping",
    "main",
]


if __name__ == "__main__":  # pragma: no cover - `python -m dah.bigproject.stress`
    raise SystemExit(main())
