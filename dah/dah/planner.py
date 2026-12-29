"""④ 计划层：把契约/蓝图确定性编译为任务 DAG（OWNED BY teammate: front-half）。

接口契约（不得改签名）：
    plan_project(spec, *, contract=None, blueprint=None) -> Plan
    plan_to_guard_tasks(plan) -> list[dict]        # guard project_plan 需要的 {task_id,title,files,depends_on}
    topo_layers(tasks) -> list[list[str]]
    validate_plan(plan, contract=None) -> list[str]
    task_for_file(path, role, blueprint) -> TaskCard

计划结构（与 guard 里程碑分层对齐，见 dah/demo.py 两份 SPEC）：
- 每个写文件任务只声明 1 个文件（契约覆盖精确），`task.detail["role"]` 记录蓝图角色；
- 角色 -> kind：init/models/store/service/cli/report/data -> write_source；
  entry/run_bat -> write_entry；test_* -> write_test；readme/requirements -> write_doc；
- 角色 -> 依赖按 kind 区分（按角色而非包名，兼容任意包名）：
  crud-cli：store<-models(L2)、service<-store(L3)、cli<-service(L4)、entry/test_store/test_cli<-service(L4)；
  data-report（与 crud-cli 同构：data≈store、report≈service）：
    data<-init(L2)、report<-data(L3)、cli/entry/test_report/test_cli<-report(L4)；
  说明：guard 的入口冒烟用 pick_entry 在项目里找 main.py/app.py/cli.py（含包内同名文件），
  若 cli.py 先于根 main.py 出现，会被当成入口直接执行 → 包内相对 import 失败。
  因此 **cli 与 entry 必须同层**（L4），report 在 L3、data 在 L2，总层数恰好 4；
  entry/test_cli 也依赖 L3 的 report（不能依赖同层 cli，否则会被推到 L5）。
  未知角色按角色名做通用映射（data/load、report、service、store、test、cli...），
  默认依赖 init（落 L2+），不再默认塞进 L1；
- 分层直接用 guard 同款 Kahn 批量算法（同一层 = 同一里程碑），保证 plan.layers 与 guard
  `compute_layers` 的分组完全一致；蓝图模式不额外加 verify 任务（guard 每层 gate 即验收），
  scaffold 模式追加一个 files=[] 的 verify 收尾任务；
- 同一输入两次生成：任务 id 由 (role, path) 稳定哈希得到，(files 集合, 依赖结构, kind 分布) 一致。
"""

from __future__ import annotations

import re
from typing import Any

from .schemas import (
    TASK_KINDS,
    Blueprint,
    CLISpec,
    EntitySpec,
    FieldSpec,
    OperationSpec,
    Plan,
    SpecDoc,
    TaskCard,
)
from .util import stable_hash

#: 蓝图角色 -> 任务 kind（未知角色按文件名兜底）
_ROLE_KIND: dict[str, str] = {
    "init": "write_source",
    "models": "write_source",
    "store": "write_source",
    "service": "write_source",
    "cli": "write_source",
    "data": "write_source",
    "report": "write_source",
    "source": "write_source",
    "entry": "write_entry",
    "run_bat": "write_entry",
    "test_store": "write_test",
    "test_cli": "write_test",
    "test_report": "write_test",
    "test": "write_test",
    "readme": "write_doc",
    "requirements": "write_doc",
}

#: crud-cli 角色 -> 依赖的角色候选链（取第一个存在任务的候选角色；依赖其全部任务）
_ROLE_CANDIDATES_CRUD: dict[str, tuple[str, ...]] = {
    "store": ("models",),
    "data": ("models",),
    "service": ("store", "models"),
    "report": ("service", "store", "models"),
    "cli": ("service", "store", "models"),
    "entry": ("service", "cli", "store", "models"),
    "test_store": ("service", "store", "models"),
    "test_cli": ("service", "cli", "store", "models"),
    "test_report": ("service", "report", "store", "models"),
}

#: data-report 角色 -> 依赖候选链（与 crud-cli 同构：data≈store、report≈service、L4=cli/entry/测试）
#: 关键约束（实测 guard pick_entry 行为）：包内 cli.py 必须在根 main.py 同层或之后出现，
#: 否则中间里程碑会把 sales_report/cli.py 当入口执行 → 相对 import 失败。
#: 所以 cli 与 entry 同层（L4）；report 在 L3（依赖 L2 的 data）；总层数恰好 4。
_ROLE_CANDIDATES_DATA_REPORT: dict[str, tuple[str, ...]] = {
    "data": ("init",),
    "report": ("data", "init"),
    "cli": ("report", "data", "init"),
    "entry": ("report", "data", "init"),  # 不能选同层 cli，否则会被推到 L5
    "test_report": ("report", "data", "init"),
    "test_cli": ("report", "data", "init"),  # 同理：test_cli 依赖 report（L3）→ L4
}

#: 未知角色的通用依赖推断（按角色名 token，不再默认塞 L1）
_GENERIC_ROLE_CANDIDATES: tuple[tuple[tuple[str, ...], tuple[str, ...]], ...] = (
    (("test",), ("report", "service", "store", "models", "init")),
    (("entry", "main"), ("report", "service", "cli", "store", "models", "init")),
    (("report", "aggregate", "summar"), ("data", "store", "models", "init")),
    (("cli", "command"), ("report", "service", "store", "models", "init")),
    (("data", "load", "csv", "source"), ("models", "init")),
    (("store", "repo", "persist"), ("models", "init")),
    (("service", "ops", "logic", "api"), ("store", "models", "init")),
)

#: 文件名 -> 角色（蓝图未声明角色 / 契约补充文件时兜底；与 patterns.blueprint 约定一致）
_ROLE_BY_FILENAME: dict[str, str] = {
    "__init__.py": "init",
    "models.py": "models",
    "store.py": "store",
    "service.py": "service",
    "ops.py": "service",
    "cli.py": "cli",
    "main.py": "entry",
    "app.py": "entry",
    "__main__.py": "entry",
    "run.bat": "run_bat",
    "README.md": "readme",
    "requirements.txt": "requirements",
    "report.py": "report",
}

_KIND_LABELS: dict[str, str] = {
    "write_source": "实现源码",
    "write_test": "编写测试",
    "write_doc": "编写文档",
    "write_entry": "实现入口",
    "verify": "验证与收尾",
    "fix": "修复",
    "custom": "自定义",
}

_WRITE_KINDS = ("write_source", "write_test", "write_doc", "write_entry")
_MAX_LAYERS = 4
_PATH_TOKEN_RE = re.compile(r"[A-Za-z0-9_][\w./\\-]*\.(?:py|md|txt|json|toml|csv|bat|sh|yaml|yml)")


# ---------------------------------------------------------------------------
# 公共 API
# ---------------------------------------------------------------------------
def plan_project(
    spec: SpecDoc,
    *,
    contract: dict[str, Any] | None = None,
    blueprint: Blueprint | None = None,
) -> Plan:
    """把规格/契约/蓝图确定性编译为任务 DAG（不抛异常；同输入结构可复现）。"""
    spec_doc = _coerce_spec(spec)
    contract_payload = contract if isinstance(contract, dict) else None
    bp = _as_blueprint(blueprint)
    if bp is None:
        bp = _as_blueprint(spec_doc.blueprint)

    try:
        return _compile_plan(spec_doc, contract_payload, bp)
    except Exception as exc:  # noqa: BLE001 - 计划层不允许把异常抛给驱动器
        return Plan(
            project_key=spec_doc.project_key,
            tasks=[],
            layers=[],
            contract_hash=str((contract_payload or {}).get("contract_hash") or ""),
            warnings=[f"计划生成失败（{type(exc).__name__}: {exc}），请检查契约/蓝图输入"],
            mode="scaffold",
        )


def plan_to_guard_tasks(plan: Plan) -> list[dict[str, Any]]:
    """输出 guard `project_plan` 兼容的任务数组：[{task_id,title,files,depends_on}]。"""
    plan_obj = _coerce_plan(plan)
    tasks: list[dict[str, Any]] = []
    for task in plan_obj.tasks:
        tasks.append(
            {
                "task_id": task.task_id,
                "title": task.title,
                "files": list(task.files),
                "depends_on": list(task.depends_on),
            }
        )
    return tasks


def topo_layers(tasks: list[TaskCard]) -> list[list[str]]:
    """Kahn 批量拓扑分层：第 N 层 = 全部依赖都在更前层的任务（与 guard compute_layers 同口径）。"""
    task_list = [task for task in (tasks or []) if isinstance(task, TaskCard)]
    if not task_list:
        return []
    order = {task.task_id: index for index, task in enumerate(task_list)}
    depends = {task.task_id: [dep for dep in task.depends_on] for task in task_list}
    remaining = set(order)
    layers: list[list[str]] = []
    while remaining:
        ready = sorted(
            (task_id for task_id in remaining if all(dep not in remaining for dep in depends[task_id])),
            key=lambda task_id: order[task_id],
        )
        if not ready:
            # 存在环：把剩余任务放进最后一层（非法 DAG 由 validate_plan 报错，不静默死循环）
            layers.append(sorted(remaining, key=lambda task_id: order[task_id]))
            break
        layers.append(ready)
        remaining -= set(ready)
    return layers


def validate_plan(plan: Plan, contract: dict[str, Any] | None = None) -> list[str]:
    """校验计划：契约 100% 覆盖 / 无环 / 依赖存在 / 单文件任务 / 层数 <= 4。空列表=通过。"""
    plan_obj = _coerce_plan(plan)
    issues: list[str] = []
    tasks = plan_obj.tasks
    if not tasks:
        return ["计划为空：没有任何任务（检查契约/蓝图/目录结构是否为空）"]
    if plan_obj.mode not in ("blueprint", "scaffold"):
        issues.append(f"plan.mode 非法：{plan_obj.mode}（应为 blueprint | scaffold）")

    seen_ids: set[str] = set()
    files_seen: dict[str, str] = {}
    ids = {task.task_id for task in tasks}
    for task in tasks:
        if task.task_id in seen_ids:
            issues.append(f"任务 ID 重复：{task.task_id}")
        seen_ids.add(task.task_id)
        if task.kind not in TASK_KINDS:
            issues.append(f"任务 {task.task_id} 的 kind 非法：{task.kind}")
        if task.kind in _WRITE_KINDS:
            if len(task.files) != 1:
                issues.append(f"任务 {task.task_id} 应恰好声明 1 个文件（实际 {len(task.files)} 个）")
        elif task.kind == "verify":
            if task.files:
                issues.append(f"verify 任务 {task.task_id} 不应声明写入文件")
        for path in task.files:
            normalized = _safe_rel_path(path)
            if not normalized:
                issues.append(f"任务 {task.task_id} 的文件路径非法：{path!r}")
                continue
            if path != normalized:
                issues.append(f"任务 {task.task_id} 的文件路径不规范：{path!r}（应为 {normalized!r}）")
            owner = files_seen.get(path)
            if owner and owner != task.task_id:
                issues.append(f"文件 {path} 被多个任务认领：{owner} / {task.task_id}")
            files_seen[path] = task.task_id
        if task.task_id in task.depends_on:
            issues.append(f"任务 {task.task_id} 依赖自身")
        for dep in task.depends_on:
            if dep not in ids:
                issues.append(f"任务 {task.task_id} 依赖不存在的任务：{dep}")

    # 环检测 + 层数 + 层序
    layers = topo_layers(tasks)
    covered_by_layers = {task_id for layer in layers for task_id in layer}
    if covered_by_layers != ids:
        issues.append("计划存在循环依赖或分层缺任务")
    layer_of: dict[str, int] = {}
    for index, layer in enumerate(layers, start=1):
        for task_id in layer:
            layer_of[task_id] = index
    for task in tasks:
        for dep in task.depends_on:
            if dep in layer_of and task.task_id in layer_of:
                if layer_of[dep] >= layer_of[task.task_id]:
                    issues.append(
                        f"任务 {task.task_id} 的依赖 {dep} 不在更早层（循环依赖或分层错误）"
                    )
    if len(layers) > _MAX_LAYERS:
        issues.append(f"计划深度 {len(layers)} 层 > {_MAX_LAYERS} 层（里程碑过多，需合并任务）")
    if plan_obj.layers:
        if {task_id for layer in plan_obj.layers for task_id in layer} != ids:
            issues.append("plan.layers 与任务集合不一致（缺任务或含未知 id）")
        elif [sorted(layer) for layer in plan_obj.layers] != [sorted(layer) for layer in layers]:
            issues.append("plan.layers 与拓扑重算结果不一致（分层不可复现）")

    # verify 收尾任务
    verify_tasks = [task for task in tasks if task.kind == "verify"]
    if plan_obj.mode == "scaffold" and not verify_tasks:
        issues.append("scaffold 计划缺少 verify 收尾任务")
    if verify_tasks:
        others = ids - {task.task_id for task in verify_tasks}
        for task in verify_tasks:
            missing = sorted(others - set(task.depends_on))
            if missing:
                issues.append(f"verify 任务 {task.task_id} 未依赖全部其它任务（缺 {len(missing)} 个）")

    # 契约覆盖率 100%
    contract_files = _contract_files(contract)
    if contract_files:
        uncovered = [path for path in contract_files if path not in files_seen]
        if uncovered:
            issues.append(f"计划未覆盖契约文件：{', '.join(uncovered[:10])}")
    return list(dict.fromkeys(issues))


def task_for_file(path: str, role: str, blueprint: Blueprint | None) -> TaskCard:
    """为单个文件生成任务卡（kind 由角色/文件名推断，含验收条件与生成参数）。"""
    bp = _as_blueprint(blueprint)
    normalized = _safe_rel_path(path) or str(path or "").strip().replace("\\", "/")
    resolved_role = str(role or "").strip() or _infer_role(normalized, bp)
    kind = _kind_for(normalized, resolved_role, bp)
    task = TaskCard(
        task_id=_task_id(resolved_role, normalized),
        title=f"{_KIND_LABELS.get(kind, kind)}：{normalized}",
        kind=kind,
        files=[normalized] if normalized else [],
        depends_on=[],
        acceptance=_acceptance_for(kind, [normalized], resolved_role, bp),
        detail={"role": resolved_role, "files": [normalized] if normalized else [], "blueprint_kind": (bp.kind if bp else "")},
        layer=0,
        status="pending",
    )
    return task


# ---------------------------------------------------------------------------
# 编译主流程
# ---------------------------------------------------------------------------
def _compile_plan(spec: SpecDoc, contract: dict[str, Any] | None, blueprint: Blueprint | None) -> Plan:
    warnings: list[str] = []
    modules: dict[str, str] = {}
    if blueprint is not None and blueprint.modules:
        modules = {_safe_rel_path(str(path)): str(role) for path, role in blueprint.modules.items() if _safe_rel_path(str(path))}
    contract_files = _contract_files(contract)
    mode = "blueprint" if (modules and (blueprint is None or blueprint.kind != "scaffold")) else "scaffold"

    if mode == "blueprint":
        file_roles: list[tuple[str, str]] = [(path, role) for path, role in modules.items()]
        known = set(modules)
        for path in contract_files:
            if path in known:
                continue
            role = _infer_role(path, blueprint)
            file_roles.append((path, role))
            known.add(path)
            warnings.append(f"契约文件 {path} 不在蓝图 modules 中，已按契约补充任务（角色={role}）")
        if contract is None:
            warnings.append("未提供契约：文件清单来自蓝图；契约覆盖需在冻结后复核。")
    else:
        fallback_files = contract_files or _files_from_spec(spec)
        file_roles = [(path, _infer_role(path, blueprint)) for path in fallback_files]
        warnings.append(
            "scaffold 模式：缺少可用蓝图（modules 为空），仅按文件清单生成骨架任务 + verify，"
            "不承诺完整可交付实现。"
        )
        if not file_roles:
            warnings.append("没有可执行文件任务：未解析到契约文件或目录结构。")

    tasks: list[TaskCard] = []
    for path, role in file_roles:
        kind = _kind_for(path, role, blueprint)
        task = TaskCard(
            task_id=_task_id(role, path),
            title=f"{_KIND_LABELS.get(kind, kind)}：{path}",
            kind=kind,
            files=[path],
            depends_on=[],
            acceptance=_acceptance_for(kind, [path], role, blueprint),
            detail={
                "role": role,
                "files": [path],
                "blueprint_kind": (blueprint.kind if blueprint else ""),
            },
            layer=0,
        )
        symbols = _symbols_for_file(contract, path)
        if symbols:
            task.detail["symbols"] = symbols
            task.acceptance.append(f"公开符号存在：{', '.join(symbols[:8])}")
        tasks.append(task)

    plan_kind = (blueprint.kind if blueprint is not None else "crud-cli") or "crud-cli"
    _assign_dependencies(tasks, role_edges=(mode == "blueprint"), kind=plan_kind)
    if mode == "scaffold" and tasks:
        tasks.append(_verify_task(spec, tasks))
        _assign_dependencies(tasks, role_edges=False, kind=plan_kind)

    layers = topo_layers(tasks)
    layer_of = {task_id: index + 1 for index, layer in enumerate(layers) for task_id in layer}
    for task in tasks:
        task.layer = layer_of.get(task.task_id, 0)

    if len(layers) > _MAX_LAYERS:
        warnings.append(f"计划深度 {len(layers)} 层 > {_MAX_LAYERS}，已按依赖原样保留，建议合并任务。")
    if not any(task.kind == "verify" for task in tasks) and tasks:
        warnings.append("蓝图模式不设独立 verify 任务：由 guard 每层 milestone 门禁统一验收。")

    return Plan(
        project_key=spec.project_key or (blueprint.name if blueprint else ""),
        tasks=tasks,
        layers=layers,
        contract_hash=str((contract or {}).get("contract_hash") or ""),
        warnings=warnings,
        mode=mode,
    )


def _assign_dependencies(
    tasks: list[TaskCard], *, role_edges: bool = True, kind: str = "crud-cli"
) -> None:
    """按角色依赖链分配 depends_on（role_edges=False 时写文件任务互相独立，仅 verify 依赖全部）。

    scaffold 模式没有可靠蓝图语义，文件任务保持独立（同一里程碑生成），避免无意义的层级膨胀。
    """
    by_role: dict[str, list[str]] = {}
    for task in tasks:
        role = str(task.detail.get("role") or "")
        by_role.setdefault(role, []).append(task.task_id)
    verify_ids = {task.task_id for task in tasks if task.kind == "verify"}
    all_ids = [task.task_id for task in tasks]

    for task in tasks:
        role = str(task.detail.get("role") or "")
        if task.kind == "verify":
            task.depends_on = [task_id for task_id in all_ids if task_id not in verify_ids and task_id != task.task_id]
            continue
        if not role_edges:
            task.depends_on = []
            continue
        depends: list[str] = []
        for candidate in _role_candidates(role, kind):
            candidate_ids = by_role.get(candidate) or []
            if candidate_ids:
                depends = [task_id for task_id in candidate_ids if task_id != task.task_id]
                break
        task.depends_on = _unique(depends)


def _role_candidates(role: str, kind: str) -> tuple[str, ...]:
    """角色 -> 依赖候选链（kind 感知；未知角色按角色名通用推断，避免默认落 L1）。"""
    if role in ("init", "readme", "run_bat", "requirements", "models", "docs"):
        return ()
    normalized_kind = str(kind or "").strip().lower()
    table = (
        _ROLE_CANDIDATES_DATA_REPORT
        if normalized_kind == "data-report"
        else _ROLE_CANDIDATES_CRUD
    )
    if role in table:
        return table[role]
    lowered = role.lower()
    for tokens, candidates in _GENERIC_ROLE_CANDIDATES:
        if any(token in lowered for token in tokens):
            return candidates
    return ("init",)


def _verify_task(spec: SpecDoc, tasks: list[TaskCard]) -> TaskCard:
    """scaffold 收尾任务：files=[]（guard 允许空 files，仅给 warning）；依赖全部任务。"""
    acceptance = [
        "所有契约文件存在且可通过编译",
        "pytest（若存在测试）全部通过",
        "入口 --help（若存在入口）退出码为 0",
    ]
    acceptance.extend(str(item) for item in spec.acceptance if str(item).strip())
    return TaskCard(
        task_id=_task_id("verify", "verify"),
        title="验证与收尾：编译 / 测试 / 入口冒烟",
        kind="verify",
        files=[],
        depends_on=[],
        acceptance=_unique(acceptance)[:10],
        detail={"role": "verify", "files": [], "checks": ["contract_files", "compile", "pytest", "entry_help"]},
        layer=0,
    )


# ---------------------------------------------------------------------------
# 角色/文件推断
# ---------------------------------------------------------------------------
def _kind_for(path: str, role: str, blueprint: Blueprint | None) -> str:
    resolved_role = str(role or "").strip()
    if resolved_role in _ROLE_KIND:
        return _ROLE_KIND[resolved_role]
    if blueprint is not None and path and path == _safe_rel_path(blueprint.cli.entry):
        return "write_entry"
    return _kind_from_path(path)


def _kind_from_path(path: str) -> str:
    lowered = (path or "").lower()
    name = lowered.rsplit("/", 1)[-1]
    if name.startswith("test_") and name.endswith(".py") or lowered.startswith("tests/"):
        return "write_test"
    if name in ("run.bat", "run.sh", "main.py", "app.py", "__main__.py") or lowered.endswith(".bat"):
        return "write_entry"
    if lowered.endswith((".md", ".rst")) or name in ("requirements.txt",):
        return "write_doc"
    return "write_source"


def _infer_role(path: str, blueprint: Blueprint | None) -> str:
    """文件名 -> 角色（蓝图未声明 role 的契约补充文件用；不做包名硬编码）。"""
    normalized = _safe_rel_path(path)
    name = normalized.rsplit("/", 1)[-1]
    if blueprint is not None and name == _safe_rel_path(blueprint.cli.entry).rsplit("/", 1)[-1]:
        return "entry"
    if name in _ROLE_BY_FILENAME:
        return _ROLE_BY_FILENAME[name]
    lowered = name.lower()
    if lowered.startswith("test_") and lowered.endswith(".py"):
        if "cli" in lowered:
            return "test_cli"
        if "report" in lowered:
            return "test_report"
        return "test_store"
    if lowered.endswith((".md", ".rst")):
        return "readme"
    if lowered.endswith(".bat"):
        return "run_bat"
    return "source"


def _acceptance_for(kind: str, files: list[str], role: str, blueprint: Blueprint | None) -> list[str]:
    path = files[0] if files else ""
    name = path.rsplit("/", 1)[-1]
    if kind == "write_source":
        checks = ["python -m py_compile 通过（语法/导入正确）", "文件非空且无 TODO 占位（真实实现）"]
        if role in ("models", "store", "service", "cli", "report"):
            checks.append("对外函数/类签名与蓝图/公开接口一致")
        return checks
    if kind == "write_test":
        return ["python -m pytest 通过", "覆盖对应模块的正常与异常路径"]
    if kind == "write_doc":
        return ["包含运行方式（一键命令）与验收标准", "与实际生成的命令/文件一致"]
    if kind == "write_entry":
        if name.endswith(".bat"):
            return ["run.bat 可一键启动项目（启动后能打印帮助或执行命令）"]
        return [f"python {name} --help 退出码为 0", "入口能调用生成的核心模块"]
    return ["完成对应检查"]


# ---------------------------------------------------------------------------
# 输入归一化 / 小工具
# ---------------------------------------------------------------------------
def _coerce_spec(value: Any) -> SpecDoc:
    if isinstance(value, SpecDoc):
        return value
    if isinstance(value, dict):
        try:
            return SpecDoc.from_dict(value)
        except (TypeError, ValueError):
            return SpecDoc()
    return SpecDoc()


def _coerce_plan(value: Any) -> Plan:
    if isinstance(value, Plan):
        return value
    if isinstance(value, dict):
        try:
            plan = Plan.from_dict(value)
        except (TypeError, ValueError):
            return Plan()
        raw_tasks = value.get("tasks") or []
        plan.tasks = [_task_from_dict(item) for item in raw_tasks if isinstance(item, dict)]
        raw_layers = value.get("layers") or []
        plan.layers = [
            [str(task_id) for task_id in layer] for layer in raw_layers if isinstance(layer, list)
        ]
        return plan
    return Plan()


def _task_from_dict(value: dict[str, Any]) -> TaskCard:
    try:
        task = TaskCard.from_dict(value)
    except (TypeError, ValueError):
        return TaskCard()
    task.files = [str(item) for item in value.get("files") or []]
    task.depends_on = [str(item) for item in value.get("depends_on") or []]
    task.acceptance = [str(item) for item in value.get("acceptance") or []]
    task.detail = value.get("detail") if isinstance(value.get("detail"), dict) else {}
    return task


def _as_blueprint(value: Any) -> Blueprint | None:
    if value is None:
        return None
    if isinstance(value, Blueprint):
        return value
    if not isinstance(value, dict):
        return None
    modules = value.get("modules")
    if not isinstance(modules, dict) or not modules:
        return None
    entity_payload = value.get("entity") if isinstance(value.get("entity"), dict) else {}
    fields_payload = entity_payload.get("fields") if isinstance(entity_payload.get("fields"), list) else []
    entity = EntitySpec(
        name=str(entity_payload.get("name") or "Item"),
        table=str(entity_payload.get("table") or "items"),
        id_field=str(entity_payload.get("id_field") or "id"),
        fields=[_field_from_dict(item) for item in fields_payload if isinstance(item, dict)],
    )
    cli_payload = value.get("cli") if isinstance(value.get("cli"), dict) else {}
    operations = [
        _operation_from_dict(item) for item in (value.get("operations") or []) if isinstance(item, dict)
    ]
    return Blueprint(
        name=str(value.get("name") or "app"),
        kind=str(value.get("kind") or "crud-cli"),
        storage=str(value.get("storage") or "json"),
        entity=entity,
        operations=operations,
        cli=CLISpec(
            prog=str(cli_payload.get("prog") or value.get("name") or "app"),
            entry=_safe_rel_path(str(cli_payload.get("entry") or "main.py")) or "main.py",
            commands=[str(item) for item in (cli_payload.get("commands") or []) if str(item).strip()],
            selftest=bool(cli_payload.get("selftest", True)),
        ),
        modules={_safe_rel_path(str(path)): str(role) for path, role in modules.items() if _safe_rel_path(str(path))},
        interfaces=[str(item) for item in (value.get("interfaces") or []) if str(item).strip()],
        dependencies=[str(item) for item in (value.get("dependencies") or []) if str(item).strip()],
        quality=[str(item) for item in (value.get("quality") or []) if str(item).strip()],
        acceptance=[str(item) for item in (value.get("acceptance") or []) if str(item).strip()],
        data_files=[str(item) for item in (value.get("data_files") or []) if str(item).strip()],
        warnings=[str(item) for item in (value.get("warnings") or []) if str(item).strip()],
    )


def _field_from_dict(value: dict[str, Any]) -> FieldSpec:
    return FieldSpec(
        name=str(value.get("name") or "id"),
        type=str(value.get("type") or "str"),
        required=bool(value.get("required", True)),
        default=None if value.get("default") is None else str(value.get("default")),
        description=str(value.get("description") or ""),
    )


def _operation_from_dict(value: dict[str, Any]) -> OperationSpec:
    return OperationSpec(
        name=str(value.get("name") or ""),
        command=str(value.get("command") or value.get("name") or ""),
        args=[str(item) for item in (value.get("args") or [])],
        opts=[str(item) for item in (value.get("opts") or [])],
        field=str(value.get("field") or ""),
        group_by=str(value.get("group_by") or ""),
        description=str(value.get("description") or ""),
    )


def _contract_files(contract: dict[str, Any] | None) -> list[str]:
    if not isinstance(contract, dict):
        return []
    files: list[str] = []
    for item in contract.get("files") or []:
        path = item.get("path") if isinstance(item, dict) else item
        normalized = _safe_rel_path(str(path or ""))
        if normalized and normalized not in files:
            files.append(normalized)
    return files


def _symbols_for_file(contract: dict[str, Any] | None, path: str) -> list[str]:
    symbols: list[str] = []
    for item in (contract or {}).get("symbols") or []:
        if not isinstance(item, dict):
            continue
        symbol_file = _safe_rel_path(str(item.get("file") or ""))
        name = str(item.get("name") or "").strip()
        if name and symbol_file == path and name not in symbols:
            symbols.append(name)
    return symbols


def _files_from_spec(spec: SpecDoc) -> list[str]:
    files: list[str] = []
    dynamic = getattr(spec, "files", None)
    if isinstance(dynamic, (list, tuple)):
        files.extend(_safe_rel_path(str(path)) for path in dynamic)
    blueprint = spec.blueprint if isinstance(spec.blueprint, dict) else {}
    modules = blueprint.get("modules") if isinstance(blueprint.get("modules"), dict) else {}
    files.extend(_safe_rel_path(str(path)) for path in modules)
    if not any(files):
        text = " ".join(
            [
                spec.goal,
                spec.expected_result,
                " ".join(spec.scope_in),
                " ".join(spec.acceptance),
                " ".join(spec.assumptions),
            ]
        )
        files.extend(_safe_rel_path(match.group(0)) for match in _PATH_TOKEN_RE.finditer(text))
    result: list[str] = []
    for path in files:
        if path and path not in result:
            result.append(path)
    return result


def _safe_rel_path(path: str) -> str:
    value = str(path or "").strip().strip("`'\"")
    value = value.replace("\\", "/")
    while value.startswith("./"):
        value = value[2:]
    if not value or value.startswith("/") or re.match(r"^[A-Za-z]:/", value) or ".." in value.split("/"):
        return ""
    parts = [part for part in value.split("/") if part and part != "."]
    return "/".join(parts)


def _task_id(role: str, path: str) -> str:
    """稳定任务 id：由 (角色, 文件) 哈希得到，保证同输入两次生成结构一致。"""
    token = stable_hash("dah-plan", role or "source", path or "", length=10)
    return f"t_{token}"


def _unique(items: list[str]) -> list[str]:
    return list(dict.fromkeys(item for item in items if item))


__all__ = [
    "plan_project",
    "plan_to_guard_tasks",
    "task_for_file",
    "topo_layers",
    "validate_plan",
]
