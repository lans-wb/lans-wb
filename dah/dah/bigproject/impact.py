"""AST 影响面分析：改一个文件会波及哪些文件/符号/测试/入口（大项目改动安全网）。

能力：
- ``build_symbol_index(workspace)``：一次 AST 扫描得到模块图（文件→模块、顶层符号、
  import 关系、反向依赖、符号引用、测试/入口清单）；
- ``impact(workspace, changed)``：变更文件 → 反向依赖闭包 → ``ImpactReport``
  （受影响文件/符号/测试、入口是否在依赖闭包内、循环依赖、建议任务；
  100+ 文件项目实测 < 500ms）。

约定：
- 只依赖标准库 ``ast``；不做类型推断、不执行代码，纯静态确定性分析；
- 路径统一相对 workspace 的 posix 风格；``changed`` 支持单个路径或路径列表；
- 结果只描述“可能波及”，最终是否失效由门禁/测试验证。
"""

from __future__ import annotations

import ast
import time
from pathlib import Path
from typing import Any, Iterable

from ..schemas import ImpactReport
from ..util import stable_hash
from . import _files

#: 文件名 -> 蓝图角色提示（建议任务用；仅命名约定，不做推断）。
_ROLE_HINT: dict[str, str] = {
    "__init__.py": "init",
    "models.py": "models",
    "store.py": "store",
    "service.py": "service",
    "ops.py": "service",
    "cli.py": "cli",
    "main.py": "entry",
    "app.py": "entry",
    "report.py": "report",
    "README.md": "readme",
    "run.bat": "run_bat",
}
#: 循环检测上限（防止大型图爆炸）。
_MAX_CYCLES = 8
_MAX_CYCLE_LENGTH = 12


def build_symbol_index(workspace: str | Path) -> dict[str, Any]:
    """扫描 workspace 构建模块/符号/依赖索引（稳定、只读、可缓存复用）。"""

    root = Path(workspace).resolve()
    files = _files.iter_python_files(root)
    parsed: dict[str, dict[str, Any]] = {}
    modules: dict[str, str] = {}
    definitions: dict[str, list[dict[str, Any]]] = {}
    tests: list[str] = []
    entries: list[str] = []
    errors: list[dict[str, str]] = []

    for relative in files:
        info = _parse_file(root / relative, relative)
        parsed[relative] = info
        if info["module"]:
            modules.setdefault(info["module"], relative)
        for symbol in info["defs"]:
            definitions.setdefault(symbol["name"], []).append(
                {"file": relative, "kind": symbol["kind"], "line": symbol["lineno"]}
            )
        if info["is_test"]:
            tests.append(relative)
        if info["is_entry"]:
            entries.append(relative)
        if info["error"]:
            errors.append({"path": relative, "error": info["error"]})

    # 依赖边（导入解析）
    dependencies: dict[str, list[str]] = {}
    dependents: dict[str, list[str]] = {}
    references: dict[str, list[str]] = {}
    for relative, info in parsed.items():
        targets: set[str] = set()
        for imported in info["imports"]:
            for target in _resolve_import(imported, info, modules):
                if target and target != relative:
                    targets.add(target)
            if imported.get("kind") == "from":
                for target in _resolve_import(imported, info, modules):
                    target_defs = {item["name"] for item in parsed[target]["defs"]}
                    for name in imported.get("names") or []:
                        if name in target_defs:
                            references.setdefault(name, [])
                            if relative not in references[name]:
                                references[name].append(relative)
        # `import mod; mod.attr` 的属性级引用
        for imported in info["imports"]:
            if imported.get("kind") != "import":
                continue
            for target in _resolve_import(imported, info, modules):
                if not target:
                    continue
                for name in info["attrs"]:
                    if any(item["name"] == name for item in parsed[target]["defs"]):
                        references.setdefault(name, [])
                        if relative not in references[name]:
                            references[name].append(relative)
        dependencies[relative] = sorted(targets)
        for target in targets:
            dependents.setdefault(target, [])
            if relative not in dependents[target]:
                dependents[target].append(relative)

    for mapping in (dependents, references):
        for key in mapping:
            mapping[key] = sorted(mapping[key])

    return {
        "root": str(root),
        "files": sorted(parsed),
        "total_files": len(parsed),
        "modules": dict(sorted(modules.items())),
        "definitions": {name: items for name, items in sorted(definitions.items())},
        "dependencies": dependencies,
        "dependents": dependents,
        "references": references,
        "tests": sorted(tests),
        "entries": sorted(entries),
        "errors": errors,
        "file_info": {
            relative: {
                "module": info["module"],
                "is_test": info["is_test"],
                "is_entry": info["is_entry"],
                "defs": [symbol["name"] for symbol in info["defs"]],
            }
            for relative, info in sorted(parsed.items())
        },
    }


def impact(
    workspace: str | Path,
    changed: str | Iterable[str],
    *,
    index: dict[str, Any] | None = None,
) -> ImpactReport:
    """计算变更影响面：返回 ``ImpactReport``（不含写盘副作用）。"""

    started = time.perf_counter()
    root = Path(workspace).resolve()
    idx = index if index is not None else build_symbol_index(root)
    changed_list = _normalize_changed(changed)
    known = set(idx.get("files") or [])
    changed_known = [path for path in changed_list if path in known]

    # 反向依赖闭包（受影响文件 = 变更文件 + 直接/间接依赖它们的文件）
    affected_order: list[str] = []
    seen: set[str] = set()
    queue: list[str] = list(changed_known)
    while queue:
        current = queue.pop(0)
        if current in seen:
            continue
        seen.add(current)
        affected_order.append(current)
        for dependent in idx.get("dependents", {}).get(current, []):
            if dependent not in seen:
                queue.append(dependent)
    affected_files = _ordered_unique([*changed_list, *affected_order])
    affected_set = set(affected_files)

    # 受影响符号：定义在变更文件里、且被其它文件引用的符号
    affected_symbols: list[dict[str, Any]] = []
    for name, sites in (idx.get("definitions") or {}).items():
        site_files = {str(site.get("file") or "") for site in sites}
        if not site_files & affected_set:
            continue
        definition = next((site for site in sites if site.get("file") in affected_set), {})
        defining_file = str(definition.get("file") or "")
        ref_files = [
            item
            for item in (idx.get("references") or {}).get(name, [])
            if item and item not in site_files
        ]
        if not ref_files:
            continue
        affected_symbols.append(
            {
                "name": name,
                "file": defining_file,
                "kind": str(definition.get("kind") or ""),
                "referenced_by": ref_files,
            }
        )
    affected_symbols.sort(key=lambda item: (item["file"], item["name"]))

    test_set = set(idx.get("tests") or [])
    affected_tests = [path for path in affected_files if path in test_set]

    # 入口可达（入口的依赖闭包是否覆盖了受影响文件 = 变更可能影响入口）
    entries = list(idx.get("entries") or [])
    entry_reachable = False
    entry_hit = ""
    for entry in entries:
        closure = _forward_closure(entry, idx.get("dependencies") or {})
        hit = sorted(closure & affected_set)
        if hit:
            entry_reachable = True
            entry_hit = entry
            break

    cycles = _find_cycles(affected_set, idx.get("dependencies") or {})
    suggested_tasks = _suggest_tasks(affected_files, affected_tests, entry_reachable, entry_hit, idx)

    detail_parts = [
        f"变更 {len(changed_list)} 个文件（命中索引 {len(changed_known)} 个）",
        f"波及 {len(affected_files)} 个文件",
    ]
    if affected_tests:
        detail_parts.append(f"受影响测试 {len(affected_tests)} 个：{', '.join(affected_tests[:5])}")
    else:
        detail_parts.append("未发现受影响测试（改动缺少测试覆盖，建议补测试）")
    detail_parts.append(f"入口依赖受影响: {'是 ' + entry_hit if entry_reachable else '否'}")
    if cycles:
        detail_parts.append(f"受影响子图存在 {len(cycles)} 个循环依赖")
    unknown = [path for path in changed_list if path not in known]
    if unknown:
        detail_parts.append(f"未在索引中的文件: {', '.join(unknown[:5])}")
    elapsed_ms = int((time.perf_counter() - started) * 1000)

    return ImpactReport(
        changed=changed_list,
        affected_files=affected_files,
        affected_symbols=affected_symbols,
        affected_tests=affected_tests,
        entry_reachable=entry_reachable,
        cycles=cycles,
        suggested_tasks=suggested_tasks,
        detail="；".join(detail_parts),
        elapsed_ms=elapsed_ms,
    )


# ---------------------------------------------------------------------------
# 单文件解析
# ---------------------------------------------------------------------------
def _parse_file(path: Path, relative: str) -> dict[str, Any]:
    """解析单个 Python 文件：顶层符号 + import + 名字/属性使用。"""

    info: dict[str, Any] = {
        "path": relative,
        "module": _files.module_name_for(relative),
        "module_of": _files.module_of_file(relative),
        "is_test": _files.is_test_path(relative),
        "is_entry": _files.is_entry_path(relative),
        "defs": [],
        "imports": [],
        "names": set(),
        "attrs": set(),
        "error": "",
    }
    try:
        source = path.read_text(encoding="utf-8", errors="replace")
        tree = ast.parse(source)
    except (OSError, SyntaxError) as exc:
        info["error"] = f"{type(exc).__name__}: {exc}"
        return info
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            info["defs"].append({"name": node.name, "kind": "function", "lineno": node.lineno})
        elif isinstance(node, ast.ClassDef):
            info["defs"].append({"name": node.name, "kind": "class", "lineno": node.lineno})
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    info["defs"].append({"name": target.id, "kind": "constant", "lineno": node.lineno})
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            info["defs"].append({"name": node.target.id, "kind": "constant", "lineno": node.lineno})
        elif isinstance(node, ast.Import):
            for alias in node.names:
                info["imports"].append(
                    {"kind": "import", "module": alias.name, "level": 0, "names": [], "lineno": node.lineno}
                )
        elif isinstance(node, ast.ImportFrom):
            info["imports"].append(
                {
                    "kind": "from",
                    "module": node.module or "",
                    "level": int(node.level or 0),
                    "names": [alias.name for alias in node.names if alias.name != "*"],
                    "lineno": node.lineno,
                }
            )
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            info["names"].add(node.id)
        elif isinstance(node, ast.Attribute):
            info["attrs"].add(node.attr)
        elif isinstance(node, ast.If):
            # `if __name__ == "__main__":` 也视为入口
            if _is_main_guard(node):
                info["is_entry"] = True
    return info


def _is_main_guard(node: ast.If) -> bool:
    test = node.test
    if not isinstance(test, ast.Compare):
        return False
    left = test.left
    if not isinstance(left, ast.Name) or left.id != "__name__":
        return False
    if len(test.comparators) != 1:
        return False
    right = test.comparators[0]
    return isinstance(right, ast.Constant) and right.value == "__main__"


def _resolve_import(imported: dict[str, Any], info: dict[str, Any], modules: dict[str, str]) -> list[str]:
    """把一个 import 解析为目标文件列表（相对 import 按文件所属包计算）。"""

    module = str(imported.get("module") or "")
    level = int(imported.get("level") or 0)
    names = [str(item) for item in (imported.get("names") or [])]
    candidates: list[str] = []
    if level > 0:
        package = str(info.get("module_of") or "")
        package_parts = package.split(".") if package else []
        base_parts = package_parts[: max(0, len(package_parts) - (level - 1))]
        if module:
            candidates.append(".".join(base_parts + module.split(".")))
        else:
            for name in names:
                candidates.append(".".join(base_parts + [name]))
    else:
        if module:
            candidates.append(module)
            for name in names:
                candidates.append(f"{module}.{name}")
    targets: list[str] = []
    for candidate in candidates:
        target = modules.get(candidate)
        if target and target not in targets:
            targets.append(target)
    return targets


# ---------------------------------------------------------------------------
# 图算法 / 建议任务
# ---------------------------------------------------------------------------
def _forward_closure(start: str, dependencies: dict[str, list[str]]) -> set[str]:
    seen: set[str] = set()
    queue = list(dependencies.get(start, []))
    while queue:
        current = queue.pop(0)
        if current in seen:
            continue
        seen.add(current)
        queue.extend(dependencies.get(current, []))
    return seen


def _find_cycles(affected: set[str], dependencies: dict[str, list[str]]) -> list[list[str]]:
    """在受影响子图里找简单环（有界：最多 8 个、长度 ≤ 12）。"""

    cycles: list[list[str]] = []
    signatures: set[tuple[str, ...]] = set()
    for start in sorted(affected):
        stack: list[tuple[str, list[str]]] = [(start, [start])]
        while stack:
            current, path = stack.pop()
            for nxt in dependencies.get(current, []):
                if nxt not in affected:
                    continue
                if nxt == start and len(path) > 1:
                    cycle = path[:]
                    key = _cycle_signature(cycle)
                    if key not in signatures:
                        signatures.add(key)
                        cycles.append(cycle)
                        if len(cycles) >= _MAX_CYCLES:
                            return cycles
                elif nxt not in path and len(path) < _MAX_CYCLE_LENGTH:
                    stack.append((nxt, [*path, nxt]))
    return cycles


def _cycle_signature(cycle: list[str]) -> tuple[str, ...]:
    if not cycle:
        return ()
    smallest = min(range(len(cycle)), key=lambda index: cycle[index])
    rotated = cycle[smallest:] + cycle[:smallest]
    return tuple(rotated)


def _suggest_tasks(
    affected_files: list[str],
    affected_tests: list[str],
    entry_reachable: bool,
    entry_hit: str,
    idx: dict[str, Any],
) -> list[dict[str, Any]]:
    """把影响面翻译成 runner 可直接执行的任务 dict（确定性顺序）。"""

    tasks: list[dict[str, Any]] = []
    files_info = idx.get("file_info") or {}
    sources = [
        path
        for path in affected_files
        if not files_info.get(path, {}).get("is_test") and not files_info.get(path, {}).get("is_entry")
    ]
    if sources:
        tasks.append(
            {
                "task_id": "sugg_" + stable_hash("impact", "compile", *sources, length=8),
                "title": f"编译检查：{len(sources)} 个受影响源文件",
                "kind": "verify",
                "files": [],
                "detail": {"checks": [{"type": "compile"}]},
                "reason": "变更文件的上游依赖可能因接口/符号变化而失效",
            }
        )
    if affected_tests:
        tasks.append(
            {
                "task_id": "sugg_" + stable_hash("impact", "pytest", *affected_tests, length=8),
                "title": f"回归测试：运行 {len(affected_tests)} 个受影响测试",
                "kind": "verify",
                "files": [],
                "detail": {"checks": [{"type": "pytest", "path": path} for path in affected_tests[:8]]},
                "reason": "受影响测试直接覆盖变更模块，必须回归",
            }
        )
    if entry_reachable and entry_hit:
        tasks.append(
            {
                "task_id": "sugg_" + stable_hash("impact", "entry", entry_hit, length=8),
                "title": f"入口冒烟：{entry_hit}",
                "kind": "verify",
                "files": [],
                "detail": {"checks": [{"type": "entry", "entry": entry_hit, "args": ["--help"]}]},
                "reason": "变更位于入口依赖闭包内，入口可能启动失败",
            }
        )
    for path in affected_files[:3]:
        info = files_info.get(path, {})
        if info.get("is_test"):
            continue
        tasks.append(
            {
                "task_id": "sugg_" + stable_hash("impact", "recheck", path, length=8),
                "title": f"复核/重生成：{path}",
                "kind": "write_source",
                "files": [path],
                "detail": {"role": _ROLE_HINT.get(path.rsplit("/", 1)[-1], "source")},
                "reason": "受变更影响，需复核实现或按蓝图重生成",
            }
        )
    return tasks


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------
def _normalize_changed(changed: str | Iterable[str] | None) -> list[str]:
    if changed is None:
        return []
    raw = [changed] if isinstance(changed, str) else list(changed)
    normalized: list[str] = []
    for item in raw:
        path = _files.normalize_rel(str(item or ""))
        if path and path not in normalized:
            normalized.append(path)
    return normalized


def _ordered_unique(items: Iterable[str]) -> list[str]:
    return list(dict.fromkeys(item for item in items if item))


__all__ = ["build_symbol_index", "impact"]
