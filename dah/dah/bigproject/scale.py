"""规模化规划：模块依赖图 / 里程碑拆分 / 工作量估算 / 规模校验 / 任务拆分。

对应“大项目交给确定性系统”之规模化问题：
- ``module_graph(blueprint)``：文件级依赖图（按蓝图角色约定的依赖边），给出层数、
  关键路径、并行宽度、风险热点（fan-in/fan-out）与环形依赖节点；
- ``plan_milestones(plan, max_tasks_per_milestone=6)``：把拓扑层切成可分批执行/验收的
  里程碑批次（每批 ≤ N 个任务）；
- ``estimate_project(plan)``：文件数 / LOC 区间 / 任务数 / 层数 / 规模等级；
- ``validate_scale(plan)``：每文件单一 owner、源码模块有测试、入口可达、无孤儿任务；
- ``split_tasks(tasks, max_files_per_task=1)``：把多文件任务拆成单文件任务（planner 要求）。

全部纯 stdlib、确定性输出，不写盘。
"""

from __future__ import annotations

import posixpath
from pathlib import PurePosixPath
from typing import Any, Iterable, Mapping

from ..planner import topo_layers
from ..schemas import TASK_KINDS, Blueprint, Plan, TaskCard

#: 角色 -> 依赖候选链（与 planner 同语义：取第一个有文件的候选角色）。
ROLE_DEPENDS_CRUD: dict[str, tuple[str, ...]] = {
    "data": ("models",),
    "store": ("models",),
    "service": ("store", "models"),
    "report": ("service", "store", "models"),
    "cli": ("service", "store", "models"),
    "entry": ("service", "cli", "store", "models"),
    "test_store": ("service", "store", "models"),
    "test_cli": ("service", "cli", "store", "models"),
    "test_report": ("service", "report", "store", "models"),
}
ROLE_DEPENDS_REPORT: dict[str, tuple[str, ...]] = {
    "data": ("init",),
    "report": ("data", "init"),
    "cli": ("report", "data", "init"),
    "entry": ("report", "data", "init"),
    "test_report": ("report", "data", "init"),
    "test_cli": ("report", "data", "init"),
}
#: 输出层/根任务角色（可以没有依赖，不算孤儿）。
ROOT_ROLES: frozenset[str] = frozenset({"init", "models", "readme", "run_bat", "requirements", "doc", "docs"})
#: 已知模块角色（未知角色视为不可生成，直接报问题）。
KNOWN_ROLES: frozenset[str] = frozenset(
    {
        "init",
        "models",
        "store",
        "service",
        "ops",
        "cli",
        "entry",
        "run_bat",
        "test_store",
        "test_cli",
        "test_report",
        "test",
        "readme",
        "requirements",
        "data",
        "report",
        "source",
        "doc",
        "docs",
    }
)
#: 源码角色（需要“模块有测试”的校验对象）。
SOURCE_ROLES: frozenset[str] = frozenset({"models", "store", "service", "ops", "cli", "data", "report", "source"})
#: 写文件类任务 kind。
_WRITE_KINDS: frozenset[str] = frozenset({"write_source", "write_test", "write_doc", "write_entry"})
#: 每类任务的代码行数估算区间 (low, expected, high)。
_LOC_RANGES: dict[str, tuple[int, int, int]] = {
    "write_source": (60, 140, 260),
    "write_test": (40, 100, 220),
    "write_doc": (25, 60, 140),
    "write_entry": (10, 25, 60),
    "fix": (10, 40, 120),
    "custom": (10, 40, 120),
    "verify": (0, 0, 0),
}


# ---------------------------------------------------------------------------
# 模块依赖图
# ---------------------------------------------------------------------------
def module_graph(blueprint: Blueprint) -> dict[str, Any]:
    """把蓝图 modules 编译成文件级依赖图，并给出规模指标。"""

    if blueprint is None or not isinstance(blueprint, Blueprint):
        return _empty_graph("蓝图为空")
    modules = {str(path).replace("\\", "/"): str(role) for path, role in (blueprint.modules or {}).items()}
    if not modules:
        return _empty_graph("蓝图 modules 为空")
    role_files: dict[str, list[str]] = {}
    for path, role in modules.items():
        role_files.setdefault(role, []).append(path)
    for role in role_files:
        role_files[role].sort()
    table = _role_dep_table(str(blueprint.kind or "crud-cli"))

    edges: list[dict[str, str]] = []
    edge_keys: set[tuple[str, str]] = set()
    for role, files in sorted(role_files.items()):
        candidates = table.get(role, ())
        for candidate in candidates:
            targets = role_files.get(candidate) or []
            if not targets:
                continue
            for source in files:
                for target in targets:
                    if source == target:
                        continue
                    key = (source, target)
                    if key in edge_keys:
                        continue
                    edge_keys.add(key)
                    edges.append({"from": source, "to": target, "role_from": role, "role_to": candidate})
            break
    edges.sort(key=lambda item: (item["from"], item["to"]))

    dependencies: dict[str, list[str]] = {path: [] for path in modules}
    dependents: dict[str, list[str]] = {path: [] for path in modules}
    for edge in edges:
        dependencies[edge["from"]].append(edge["to"])
        dependents[edge["to"]].append(edge["from"])

    layers, cycle_nodes = _file_layers(modules, dependencies)
    del layers  # 分层结果用最长路径 level_map 表达（见下），这里只用环检测结果
    level_map = _levels_map(modules, dependencies, cycle_nodes)
    max_level = max(level_map.values(), default=0)
    levels = [sorted(path for path, value in level_map.items() if value == level) for level in range(1, max_level + 1)]
    critical_path = _critical_path(modules, dependencies, level_map)
    parallel_width = max((len(group) for group in levels), default=0)

    node_payload: list[dict[str, Any]] = []
    for path in sorted(modules):
        fan_in = len(dependents[path])
        fan_out = len(dependencies[path])
        node_payload.append(
            {
                "file": path,
                "role": modules[path],
                "fan_in": fan_in,
                "fan_out": fan_out,
                "level": level_map.get(path, 0),
            }
        )
    hotspots = sorted(
        node_payload,
        key=lambda item: (-(item["fan_in"] * 2 + item["fan_out"]), -item["fan_in"], item["file"]),
    )[:5]
    roles_summary = {role: len(files) for role, files in sorted(role_files.items())}
    return {
        "nodes": node_payload,
        "edges": edges,
        "levels": levels,
        "levels_total": len(levels),
        "critical_path": critical_path,
        "critical_path_length": len(critical_path),
        "parallel_width": parallel_width,
        "risk_hotspots": hotspots,
        "cycles": cycle_nodes,
        "cycle_nodes": cycle_nodes,
        "nodes_total": len(modules),
        "edges_total": len(edges),
        "roles": roles_summary,
        "kind": str(blueprint.kind or "crud-cli"),
        "detail": (
            f"{len(modules)} 个文件 / {len(edges)} 条依赖边 / {len(levels)} 层；"
            f"并行宽度 {parallel_width}；关键路径 {len(critical_path)} 个文件"
            + (f"；检测到环形依赖 {len(cycle_nodes)} 个文件" if cycle_nodes else "")
        ),
    }


def _empty_graph(reason: str) -> dict[str, Any]:
    return {
        "nodes": [],
        "edges": [],
        "levels": [],
        "levels_total": 0,
        "critical_path": [],
        "critical_path_length": 0,
        "parallel_width": 0,
        "risk_hotspots": [],
        "cycles": [],
        "cycle_nodes": [],
        "nodes_total": 0,
        "edges_total": 0,
        "roles": {},
        "kind": "",
        "detail": reason,
    }


def _role_dep_table(kind: str) -> dict[str, tuple[str, ...]]:
    return ROLE_DEPENDS_REPORT if kind.strip().lower() == "data-report" else ROLE_DEPENDS_CRUD


def _file_layers(modules: Mapping[str, str], dependencies: Mapping[str, list[str]]) -> tuple[list[list[str]], list[str]]:
    """Kahn 分层；检测环形依赖（返回分层与剩余环节点）。"""

    remaining = set(modules)
    layers: list[list[str]] = []
    while remaining:
        ready = sorted(path for path in remaining if all(dep not in remaining for dep in dependencies.get(path, [])))
        if not ready:
            return layers, sorted(remaining)
        layers.append(ready)
        remaining -= set(ready)
    return layers, []


def _levels_map(
    modules: Mapping[str, str], dependencies: Mapping[str, list[str]], cycle_nodes: list[str]
) -> dict[str, int]:
    """最长路径层级：根=1，依赖越深越大（有环时环上节点按已算部分兜底）。"""

    levels: dict[str, int] = {path: 1 for path in modules}
    cycle_set = set(cycle_nodes)
    remaining = set(modules)
    guard = 0
    while remaining and guard < len(modules) + 5:
        guard += 1
        progressed = False
        for path in sorted(remaining):
            if path in cycle_set:
                continue
            deps = dependencies.get(path, [])
            if all(dep in levels and dep not in remaining for dep in deps):
                levels[path] = max((levels[dep] for dep in deps), default=0) + 1
                remaining.discard(path)
                progressed = True
        if not progressed:
            break
    for path in remaining:
        levels[path] = max(levels.get(dep, 0) for dep in dependencies.get(path, [])) + 1
    return levels


def _critical_path(
    modules: Mapping[str, str], dependencies: Mapping[str, list[str]], level_map: Mapping[str, int]
) -> list[str]:
    """最长依赖链（关键路径）：返回文件路径列表。"""

    best: dict[str, list[str]] = {}
    for path in sorted(modules, key=lambda item: level_map.get(item, 0)):
        candidates = [best.get(dep, []) for dep in dependencies.get(path, []) if dep in best]
        prefix = max(candidates, key=len) if candidates else []
        best[path] = [*prefix, path]
    return max(best.values(), key=len) if best else []


# ---------------------------------------------------------------------------
# 里程碑拆分
# ---------------------------------------------------------------------------
def plan_milestones(plan: Plan | dict[str, Any] | None, max_tasks_per_milestone: int = 6) -> list[dict[str, Any]]:
    """把拓扑层切成里程碑批次（每批 ≤ max_tasks_per_milestone 个任务，seq 从 1 连续编号）。"""

    plan_obj = _as_plan(plan)
    if plan_obj is None or not plan_obj.tasks:
        return []
    limit = max(1, int(max_tasks_per_milestone or 1))
    tasks = {task.task_id: task for task in plan_obj.tasks}
    layers = [list(layer) for layer in plan_obj.layers] if plan_obj.layers else topo_layers(plan_obj.tasks)
    milestones: list[dict[str, Any]] = []
    seq = 0
    for layer_index, layer in enumerate(layers, start=1):
        task_ids = [task_id for task_id in layer if task_id in tasks]
        for start in range(0, len(task_ids), limit):
            seq += 1
            chunk = task_ids[start : start + limit]
            files: list[str] = []
            for task_id in chunk:
                for path in tasks[task_id].files:
                    if path not in files:
                        files.append(path)
            milestones.append(
                {
                    "seq": seq,
                    "layer": layer_index,
                    "task_ids": chunk,
                    "files": files,
                    "size": len(chunk),
                }
            )
    return milestones


# ---------------------------------------------------------------------------
# 工作量估算
# ---------------------------------------------------------------------------
def estimate_project(plan: Plan | dict[str, Any] | None) -> dict[str, Any]:
    """估算项目规模：文件数 / LOC 区间 / 任务数 / 层数 / 规模等级（确定性）。"""

    plan_obj = _as_plan(plan)
    if plan_obj is None or not plan_obj.tasks:
        return {
            "files": 0,
            "tasks": 0,
            "layers": 0,
            "loc": {"low": 0, "expected": 0, "high": 0},
            "estimated_minutes": {"low": 0, "expected": 0, "high": 0},
            "effort_class": "empty",
            "assumptions": ["空计划"],
        }
    files: list[str] = []
    low = expected = high = 0
    for task in plan_obj.tasks:
        for path in task.files:
            if path not in files:
                files.append(path)
        task_low, task_expected, task_high = _LOC_RANGES.get(task.kind, (30, 80, 160))
        low += task_low
        expected += task_expected
        high += task_high
    layers = len(plan_obj.layers) if plan_obj.layers else len(topo_layers(plan_obj.tasks))
    tasks_total = len(plan_obj.tasks)
    modules = sorted({posixpath.dirname(path) or "." for path in files})
    minutes = {
        "low": max(1, round(low / 60)),
        "expected": max(1, round(expected / 60)),
        "high": max(1, round(high / 60)),
    }
    effort_class = "small" if tasks_total < 10 else "medium" if tasks_total < 30 else "large"
    return {
        "files": len(files),
        "tasks": tasks_total,
        "layers": layers,
        "modules": len(modules),
        "module_names": modules[:50],
        "loc": {"low": low, "expected": expected, "high": high},
        "estimated_minutes": minutes,
        "effort_class": effort_class,
        "assumptions": [
            "按任务 kind 的经验区间估算（源码 60-260 行/测试 40-220 行/文档 25-140 行）",
            "分钟数按 60 行/小时折算，仅用于排期相对比较，不作为承诺",
        ],
    }


# ---------------------------------------------------------------------------
# 规模校验
# ---------------------------------------------------------------------------
def validate_scale(plan: Plan | dict[str, Any] | None) -> list[str]:
    """规模/结构校验：单一 owner、模块有测试、入口可达、无孤儿任务。空列表=通过。"""

    plan_obj = _as_plan(plan)
    if plan_obj is None or not plan_obj.tasks:
        return ["规模校验失败：计划为空"]
    tasks = [task for task in plan_obj.tasks if isinstance(task, TaskCard)]
    issues: list[str] = []

    # 1) 任务 ID / kind / 文件路径 / 单一 owner
    ids: set[str] = set()
    owners: dict[str, str] = {}
    for task in tasks:
        if task.task_id in ids:
            issues.append(f"任务 ID 重复：{task.task_id}")
        ids.add(task.task_id)
        if task.kind not in TASK_KINDS:
            issues.append(f"任务 {task.task_id} 的 kind 非法：{task.kind}")
        role = str(task.detail.get("role") or "") if isinstance(task.detail, dict) else ""
        if role and role not in KNOWN_ROLES:
            issues.append(f"任务 {task.task_id} 使用未知角色：{role}")
        for path in task.files:
            normalized = _safe_rel(path)
            if not normalized:
                issues.append(f"任务 {task.task_id} 的文件路径非法：{path!r}")
                continue
            if path != normalized:
                issues.append(f"任务 {task.task_id} 的文件路径不规范：{path!r}（应为 {normalized!r}）")
            owner = owners.get(normalized)
            if owner and owner != task.task_id:
                issues.append(f"文件 {normalized} 有多个 owner：{owner} / {task.task_id}")
            owners[normalized] = task.task_id
    if not owners:
        issues.append("没有任务声明可写文件（write_* 任务为空）")

    # 2) 分层覆盖（可复现）
    layers = [list(layer) for layer in plan_obj.layers] if plan_obj.layers else topo_layers(tasks)
    covered = {task_id for layer in layers for task_id in layer}
    if covered != ids:
        issues.append("计划分层未覆盖全部任务（可能含环/缺层）")
    by_id = {task.task_id: task for task in tasks}

    # 3) 入口可达：入口任务存在，且全部源码任务在入口依赖闭包（或直接消费者）内
    entry_tasks = [task for task in tasks if str(task.detail.get("role") or "") == "entry" or _is_entry_file(task)]
    if not entry_tasks:
        issues.append("缺少入口任务（main.py/app.py 等）：大项目必须有可启动入口")
        reachable: set[str] = set()
    else:
        entry_closure: set[str] = set()
        queue = [task.task_id for task in entry_tasks]
        while queue:
            current = queue.pop(0)
            if current in entry_closure:
                continue
            entry_closure.add(current)
            task = by_id.get(current)
            if task is None:
                continue
            for dep in task.depends_on:
                if dep not in entry_closure:
                    queue.append(dep)
        # 入口的直接消费者（如 cli 被入口调用、但计划按 service 依赖建模）也算可达
        reachable = set(entry_closure)
        reachable.update(
            task.task_id for task in tasks if any(dep in entry_closure for dep in task.depends_on)
        )
    for task in tasks:
        role = str(task.detail.get("role") or "")
        if task.kind == "verify" or role in ROOT_ROLES or role.startswith("test"):
            continue
        if entry_tasks and task.task_id not in reachable:
            file_hint = task.files[0] if task.files else task.task_id
            issues.append(f"任务 {file_hint}（role={role}）不在入口依赖闭包内（入口不可达）")

    # 4) 无孤儿任务：非根、非测试任务必须有依赖；测试任务必须依赖源码任务
    for task in tasks:
        if task.kind == "verify":
            continue
        role = str(task.detail.get("role") or "")
        if not task.files and task.kind in _WRITE_KINDS:
            issues.append(f"任务 {task.task_id} 没有文件（write_* 任务必须声明文件）")
        if role in ROOT_ROLES or role.startswith("test"):
            if role.startswith("test") and not task.depends_on:
                issues.append(f"测试任务 {task.task_id} 没有依赖任何源码任务（孤儿测试）")
            continue
        if not task.depends_on:
            issues.append(f"任务 {task.task_id}（role={role}）没有依赖且非根任务（孤儿任务）")

    # 5) 每个源码模块有测试
    test_files = [
        path for task in tasks for path in task.files if _is_test_file(path)
    ]
    source_by_dir: dict[str, set[str]] = {}
    for task in tasks:
        role = str(task.detail.get("role") or "")
        if role not in SOURCE_ROLES:
            continue
        for path in task.files:
            directory = posixpath.dirname(path)
            source_by_dir.setdefault(directory, set()).add(role)
    for directory, roles in sorted(source_by_dir.items()):
        if not _module_has_test(directory, roles, test_files):
            label = directory or "项目根目录"
            issues.append(f"源码模块 {label} 没有对应测试（tests/ 下需要有覆盖该模块的 test_*.py）")
    return list(dict.fromkeys(issues))


# ---------------------------------------------------------------------------
# 任务拆分
# ---------------------------------------------------------------------------
def split_tasks(tasks: Iterable[TaskCard], max_files_per_task: int = 1) -> list[TaskCard]:
    """把多文件任务拆成单文件任务（保留 kind/依赖/验收；新 id 稳定可复现）。"""

    limit = max(1, int(max_files_per_task or 1))
    result: list[TaskCard] = []
    for task in tasks or []:
        files = [str(path) for path in task.files]
        if len(files) <= limit:
            result.append(task)
            continue
        chunks = [files[index : index + limit] for index in range(0, len(files), limit)]
        for index, chunk in enumerate(chunks, start=1):
            detail = dict(task.detail) if isinstance(task.detail, dict) else {}
            detail["files"] = list(chunk)
            detail["split_from"] = task.task_id
            result.append(
                TaskCard(
                    task_id=f"{task.task_id}_s{index}",
                    title=f"{task.title}（拆分 {index}/{len(chunks)}）",
                    kind=task.kind,
                    files=list(chunk),
                    depends_on=list(task.depends_on),
                    acceptance=list(task.acceptance),
                    detail=detail,
                    layer=task.layer,
                    status=task.status,
                )
            )
    return result


# ---------------------------------------------------------------------------
# 内部
# ---------------------------------------------------------------------------
def _as_plan(plan: Any) -> Plan | None:
    if isinstance(plan, Plan):
        return plan
    if isinstance(plan, dict):
        try:
            plan_obj = Plan.from_dict(plan)
        except (TypeError, ValueError):
            return None
        tasks = [TaskCard.from_dict(item) for item in (plan.get("tasks") or []) if isinstance(item, dict)]
        for task, raw in zip(tasks, [item for item in (plan.get("tasks") or []) if isinstance(item, dict)]):
            task.files = [str(path) for path in raw.get("files") or []]
            task.depends_on = [str(dep) for dep in raw.get("depends_on") or []]
            task.detail = raw.get("detail") if isinstance(raw.get("detail"), dict) else {}
        plan_obj.tasks = tasks
        layers = plan.get("layers") or []
        plan_obj.layers = [[str(item) for item in layer] for layer in layers if isinstance(layer, list)]
        return plan_obj
    return None


def _safe_rel(path: str) -> str:
    text = str(path or "").strip().replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    if not text or text.startswith("/") or ".." in text.split("/"):
        return ""
    return str(PurePosixPath(text))


def _is_entry_file(task: TaskCard) -> bool:
    for path in task.files:
        name = path.rsplit("/", 1)[-1]
        if name in ("main.py", "app.py") or path == "__main__.py":
            return True
    return False


def _is_test_file(path: str) -> bool:
    name = path.rsplit("/", 1)[-1]
    return "tests/" in path or name.startswith("test_") or name.endswith("_test.py")


def _module_has_test(directory: str, roles: set[str], test_files: list[str]) -> bool:
    """模块有测试：测试文件名包含模块目录名或任一源码角色名（demo 与 synthetic 都满足）。"""

    if not test_files:
        return False
    tokens = {token for token in directory.replace("\\", "/").split("/") if token}
    tokens.update(roles)
    tokens.discard("")
    if not tokens:
        return True
    for path in test_files:
        stem = path.rsplit("/", 1)[-1].lower()
        if any(token.lower() in stem for token in tokens if token):
            return True
    return False


__all__ = [
    "module_graph",
    "plan_milestones",
    "estimate_project",
    "validate_scale",
    "split_tasks",
    "ROOT_ROLES",
    "KNOWN_ROLES",
    "SOURCE_ROLES",
]
