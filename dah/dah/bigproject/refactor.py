"""确定性重构：``rename_symbol`` / ``move_module``（AST 改写，歧义/冲突拒做，dry_run 清单 + journal）。

安全原则（宁可不做，也不做半截）：
1. 只重命名“模块级符号”（顶层 def/class/常量）；同名局部变量/参数 → 判定歧义并拒做；
2. 同一符号在多个文件有顶层定义 → 歧义拒做；新名字已存在（定义/import 绑定）→ 冲突拒做；
3. 旧符号还被其它模块 re-export 导入 → 歧义拒做（无法确定完整引用面）；
4. 每次真实改写都写 ``.dah/refactor/journal-<id>.json``（含改写前后文件内容），可回滚；
5. 写盘后用 compileall 校验（默认开启），失败返回 ok=False 并保留 journal。

公开 API：
    rename_symbol(workspace, old, new, dry_run=False) -> dict
    move_module(workspace, src, dst, dry_run=False) -> dict
"""

from __future__ import annotations

import ast
import json
import posixpath
import re
import shutil
import time
from pathlib import Path
from typing import Any, Iterable

from .. import tools, util
from ..util import stable_hash
from . import _files

_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


# ---------------------------------------------------------------------------
# 公开 API
# ---------------------------------------------------------------------------
def rename_symbol(workspace: str | Path, old: str, new: str, dry_run: bool = False, *, verify: bool = True) -> dict[str, Any]:
    """跨文件重命名模块级符号（定义 + 同文件引用 + import from 更新）。

    返回结构化结果（ok/dry_run/changed_files/diff/total_edits/journal/compile_ok/error）。
    """

    started = time.perf_counter()
    old_name = str(old or "").strip()
    new_name = str(new or "").strip()
    base = {
        "action": "rename_symbol",
        "old": old_name,
        "new": new_name,
        "dry_run": bool(dry_run),
    }
    invalid = _validate_identifiers(old_name, new_name)
    if invalid:
        return {**base, "ok": False, "error": invalid, "elapsed_ms": _elapsed(started)}
    root = Path(workspace).resolve()
    if not root.is_dir():
        return {**base, "ok": False, "error": f"工作区不存在: {root}", "elapsed_ms": _elapsed(started)}
    files = _files.iter_python_files(root)
    if not files:
        return {**base, "ok": False, "error": "工作区没有 Python 文件", "elapsed_ms": _elapsed(started)}

    # 1) 收集定义位置 / 局部绑定 / import 绑定
    analysis = _analyze(root, files, old_name, new_name)
    if analysis["error"]:
        return {**base, "ok": False, "error": analysis["error"], "elapsed_ms": _elapsed(started)}
    defining_file = analysis["defining_file"]
    defining_module = analysis["defining_module"]

    # 2) 定位引用并生成编辑清单
    plan = _build_rename_edits(root, files, old_name, new_name, defining_file, defining_module)
    if plan["error"]:
        return {**base, "ok": False, "error": plan["error"], "elapsed_ms": _elapsed(started)}
    changed_files = plan["changed_files"]
    if not changed_files:
        return {**base, "ok": False, "error": f"符号 {old_name!r} 没有可改写的引用", "elapsed_ms": _elapsed(started)}
    total_edits = sum(len(item["edits"]) for item in changed_files)
    public_files = [{key: value for key, value in item.items() if key != "after_source"} for item in changed_files]
    base.update(
        {
            "defining_file": defining_file,
            "defining_module": defining_module,
            "changed_files": public_files,
            "total_edits": total_edits,
        }
    )
    if dry_run:
        return {**base, "ok": True, "journal": "", "compile_ok": None, "elapsed_ms": _elapsed(started)}

    # 3) 落盘（先备份原文，再写新内容）
    before_sources: dict[str, str] = {}
    for item in changed_files:
        relative = item["path"]
        target = root / relative
        before_sources[relative] = util.read_text(target)
        util.write_text(target, item["after_source"])
    # 4) 校验 + journal
    compile_ok: bool | None = None
    compile_output = ""
    if verify:
        result = tools.default_registry(root).call("compile_py", path=".")
        compile_ok = bool(result.ok)
        compile_output = util.clip(f"{result.stdout}\n{result.stderr}".strip(), 1200)
    remaining = _count_identifier(root, files, old_name)
    journal_id = "refactor_" + stable_hash("rename", old_name, new_name, *sorted(item["path"] for item in changed_files), length=10)
    journal_payload = {
        "id": journal_id,
        "action": "rename_symbol",
        "old": old_name,
        "new": new_name,
        "defining_file": defining_file,
        "changed_files": [
            {"path": item["path"], "edits": len(item["edits"]), "before": before_sources.get(item["path"], "")}
            for item in changed_files
        ],
        "total_edits": total_edits,
        "remaining_old_identifiers": remaining,
        "compile_ok": compile_ok,
        "compile_output": compile_output,
        "ts": util.now_iso(),
    }
    journal_path = root / ".dah" / "refactor" / f"journal-{journal_id}.json"
    util.write_text(journal_path, json.dumps(journal_payload, ensure_ascii=False, indent=2) + "\n")
    base.update(
        {
            "ok": bool(compile_ok is not False and remaining == 0),
            "journal": _files.rel_to(journal_path, root),
            "compile_ok": compile_ok,
            "compile_output": compile_output,
            "remaining_old_identifiers": remaining,
            "elapsed_ms": _elapsed(started),
        }
    )
    if compile_ok is False:
        base["error"] = "重命名后 compileall 未通过：可用 journal 中 before 内容回滚"
    return base


def move_module(workspace: str | Path, src: str, dst: str, dry_run: bool = False, *, verify: bool = True) -> dict[str, Any]:
    """移动文件/目录并更新指向它的绝对 import（保守：深度变化或有相对 import 时拒做）。"""

    started = time.perf_counter()
    src_rel = _files.normalize_rel(src)
    dst_rel = _files.normalize_rel(dst)
    base = {"action": "move_module", "src": src_rel, "dst": dst_rel, "dry_run": bool(dry_run)}
    if not src_rel or not dst_rel:
        return {**base, "ok": False, "error": "src/dst 必须是 workspace 内的相对路径", "elapsed_ms": _elapsed(started)}
    root = Path(workspace).resolve()
    source = root / src_rel
    target = root / dst_rel
    if not source.exists():
        return {**base, "ok": False, "error": f"src 不存在: {src_rel}", "elapsed_ms": _elapsed(started)}
    if target.exists():
        return {**base, "ok": False, "error": f"dst 已存在: {dst_rel}", "elapsed_ms": _elapsed(started)}
    if posixpath.dirname(src_rel) == posixpath.dirname(dst_rel):
        return {**base, "ok": False, "error": "src 与 dst 目录相同，无需移动", "elapsed_ms": _elapsed(started)}
    moved_py = _moved_python_files(source, src_rel)
    if source.is_file():
        moves = [(src_rel, dst_rel)] if src_rel.endswith(".py") else []
    else:
        moves = [(old, f"{dst_rel}/{old[len(src_rel) + 1:]}") for old in moved_py]
    for old_rel, new_rel in moves:
        destination_parent = posixpath.dirname(new_rel)
        if destination_parent and not (root / destination_parent / "__init__.py").is_file():
            return {
                **base,
                "ok": False,
                "error": f"目标目录不是 Python 包（缺少 __init__.py）: {destination_parent}",
                "elapsed_ms": _elapsed(started),
            }
        if _has_relative_imports(root / old_rel):
            return {
                **base,
                "ok": False,
                "error": f"被移动文件含相对 import，跨包移动不安全: {old_rel}",
                "elapsed_ms": _elapsed(started),
            }
    old_module = _files.module_name_for(src_rel)
    new_module = _files.module_name_for(dst_rel)
    changed_files = _build_move_edits(root, _files.iter_python_files(root), old_module, new_module)
    if changed_files["error"]:
        return {**base, "ok": False, "error": changed_files["error"], "elapsed_ms": _elapsed(started)}
    edits = changed_files["changed_files"]
    total_edits = sum(len(item["edits"]) for item in edits)
    base.update(
        {
            "moved": moved_py,
            "changed_files": edits,
            "total_edits": total_edits,
        }
    )
    if dry_run:
        return {**base, "ok": True, "journal": "", "compile_ok": None, "elapsed_ms": _elapsed(started)}

    before_sources: dict[str, str] = {}
    for item in edits:
        before_sources[item["path"]] = util.read_text(root / item["path"])
        util.write_text(root / item["path"], item["after_source"])
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(source), str(target))

    compile_ok: bool | None = None
    compile_output = ""
    if verify:
        result = tools.default_registry(root).call("compile_py", path=".")
        compile_ok = bool(result.ok)
        compile_output = util.clip(f"{result.stdout}\n{result.stderr}".strip(), 1200)
    journal_id = "refactor_" + stable_hash("move", src_rel, dst_rel, length=10)
    journal_payload = {
        "id": journal_id,
        "action": "move_module",
        "src": src_rel,
        "dst": dst_rel,
        "moved": moved_py,
        "changed_files": [
            {"path": item["path"], "edits": len(item["edits"]), "before": before_sources.get(item["path"], "")}
            for item in edits
        ],
        "total_edits": total_edits,
        "compile_ok": compile_ok,
        "compile_output": compile_output,
        "ts": util.now_iso(),
    }
    journal_path = root / ".dah" / "refactor" / f"journal-{journal_id}.json"
    util.write_text(journal_path, json.dumps(journal_payload, ensure_ascii=False, indent=2) + "\n")
    base.update(
        {
            "ok": bool(compile_ok is not False),
            "journal": _files.rel_to(journal_path, root),
            "compile_ok": compile_ok,
            "compile_output": compile_output,
            "elapsed_ms": _elapsed(started),
        }
    )
    return base


# ---------------------------------------------------------------------------
# 符号分析
# ---------------------------------------------------------------------------
def _validate_identifiers(old: str, new: str) -> str:
    for name, label in ((old, "old"), (new, "new")):
        if not name:
            return f"{label} 不能为空"
        if not _IDENT_RE.match(name):
            return f"{label} 不是合法 Python 标识符: {name!r}"
        if name in _KEYWORDS:
            return f"{label} 是 Python 关键字: {name!r}"
    if old == new:
        return "old 与 new 相同，无需重命名"
    return ""


_KEYWORDS = frozenset(
    "False None True and as assert async await break class continue def del elif else except finally for from global if import in is lambda nonlocal not or pass raise return try while with yield".split()
)


def _analyze(root: Path, files: Iterable[str], old: str, new: str) -> dict[str, Any]:
    """收集旧符号定义/绑定并做歧义、冲突检查。"""

    definitions: list[dict[str, Any]] = []
    local_bindings: list[str] = []
    other_imports: list[str] = []
    new_conflicts: list[str] = []
    for relative in files:
        target = root / relative
        try:
            source = target.read_text(encoding="utf-8", errors="replace")
            tree = ast.parse(source)
        except (OSError, SyntaxError):
            continue
        definitions.extend(_top_level_definitions(tree, relative, old))
        local_bindings.extend(f"{relative}: {item}" for item in _local_bindings(tree, old))
        bound_names = _bound_names(tree)
        if new in bound_names:
            new_conflicts.append(relative)
        for node in tree.body:
            if isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    if alias.name != old:
                        continue
                    resolved = _resolve_import_module(node.module or "", int(node.level or 0), relative)
                    if resolved:
                        other_imports.append(f"{relative} -> {resolved}")
    if local_bindings:
        return {
            "error": "歧义拒做：旧符号还被用作局部变量/参数，无法安全重命名：" + "; ".join(local_bindings[:5]),
            "defining_file": "",
            "defining_module": "",
        }
    if len(definitions) > 1:
        locations = [f"{item['file']}:{item['line']}" for item in definitions[:5]]
        return {
            "error": "歧义拒做：旧符号在多个文件/位置有顶层定义：" + ", ".join(locations),
            "defining_file": "",
            "defining_module": "",
        }
    if not definitions:
        return {
            "error": f"未找到模块级符号定义: {old!r}（只支持顶层 def/class/常量）",
            "defining_file": "",
            "defining_module": "",
        }
    if new_conflicts:
        return {
            "error": "冲突拒做：新名字已存在绑定：" + ", ".join(sorted(set(new_conflicts))[:5]),
            "defining_file": "",
            "defining_module": "",
        }
    defining_file = str(definitions[0]["file"])
    defining_module = _files.module_name_for(defining_file)
    if other_imports:
        unexpected = [item for item in other_imports if not item.endswith(f"-> {defining_module}")]
        if unexpected:
            return {
                "error": "歧义拒做：旧符号还从其它模块被导入（疑似 re-export）：" + ", ".join(unexpected[:5]),
                "defining_file": "",
                "defining_module": "",
            }
    return {"error": "", "defining_file": defining_file, "defining_module": defining_module, "definitions": definitions}


def _top_level_definitions(tree: ast.Module, relative: str, name: str) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            results.append({"file": relative, "kind": "function", "line": node.lineno})
        elif isinstance(node, ast.ClassDef) and node.name == name:
            results.append({"file": relative, "kind": "class", "line": node.lineno})
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == name:
                    results.append({"file": relative, "kind": "constant", "line": node.lineno})
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.target.id == name:
            results.append({"file": relative, "kind": "constant", "line": node.lineno})
    return results


def _local_bindings(tree: ast.Module, name: str) -> list[str]:
    """找出 name 作为局部变量/参数/for 目标/except 名/global 声明的位置（用于歧义拒做）。"""

    parents: dict[ast.AST, ast.AST] = {}
    for node in ast.walk(tree):
        for child in ast.iter_child_nodes(node):
            parents[child] = node
    issues: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.arg) and node.arg == name:
            issues.append(f"函数参数 {name}")
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store) and node.id == name:
            parent = parents.get(node)
            module_assign = isinstance(parent, (ast.Assign, ast.AnnAssign)) and parents.get(parent) is tree
            in_tuple = isinstance(parent, ast.Tuple) and isinstance(parents.get(parent), ast.Assign) and parents.get(parents.get(parent)) is tree
            if not (module_assign or in_tuple):
                issues.append(f"局部赋值（第 {node.lineno} 行）")
        elif isinstance(node, ast.ExceptHandler) and node.name == name:
            issues.append(f"except 绑定（第 {node.lineno} 行）")
        elif isinstance(node, (ast.Global, ast.Nonlocal)) and name in node.names:
            issues.append(f"{type(node).__name__} 声明（第 {node.lineno} 行）")
    return issues


def _bound_names(tree: ast.Module) -> set[str]:
    """一个模块里所有顶层/import/局部绑定名（冲突检测用，保守集合）。"""

    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, ast.arg):
            names.add(node.arg)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            names.add(node.id)
        elif isinstance(node, ast.alias):
            names.add(node.asname or node.name.split(".")[0])
    return names


# ---------------------------------------------------------------------------
# 编辑清单
# ---------------------------------------------------------------------------
def _build_rename_edits(
    root: Path,
    files: Iterable[str],
    old: str,
    new: str,
    defining_file: str,
    defining_module: str,
) -> dict[str, Any]:
    """生成每个文件的行内编辑（含 dry_run diff 与改写后的完整源码）。"""

    changed: list[dict[str, Any]] = []
    errors: list[str] = []
    for relative in files:
        target = root / relative
        try:
            source = target.read_text(encoding="utf-8", errors="replace")
            tree = ast.parse(source)
        except (OSError, SyntaxError):
            continue
        edits: list[tuple[int, int, int, str]] = []
        imports_symbol = False
        imports_with_alias = False
        imports_module = False
        module_alias_names: set[str] = set()
        for node in tree.body:
            if isinstance(node, ast.ImportFrom):
                resolved = _resolve_import_module(node.module or "", int(node.level or 0), relative)
                for alias in node.names:
                    if alias.name != old:
                        continue
                    if resolved and resolved != defining_module:
                        errors.append(f"{relative} 从其它模块 {resolved} 导入 {old}（疑似 re-export）")
                        continue
                    imports_symbol = True
                    if alias.asname:
                        imports_with_alias = True
                    edits.append(_alias_name_edit(alias, new))
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == defining_module:
                        imports_module = True
                        module_alias_names.add(alias.asname or alias.name.split(".")[0])
        if relative == defining_file:
            imports_symbol = True
            imports_module = True
        if not imports_symbol and not imports_module:
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Name) and node.id == old and isinstance(node.ctx, (ast.Load, ast.Store, ast.Del)):
                if relative == defining_file or (imports_symbol and not imports_with_alias):
                    edits.append(_name_edit(node, new))
            elif (
                isinstance(node, ast.Attribute)
                and node.attr == old
                and isinstance(node.value, ast.Name)
                and node.value.id in module_alias_names
            ):
                edits.append(_attribute_edit(node, old, new))
            elif isinstance(node, ast.keyword) and node.arg == old:
                errors.append(f"{relative} 第 {getattr(node, 'lineno', 0)} 行有同名关键字参数，歧义拒做")
        if relative == defining_file:
            source_lines = source.splitlines()
            for node in tree.body:
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.name == old:
                    edits.append(_def_name_edit(node, old, new, source_lines))
        if edits:
            after_source, diff = _apply_edits(source, edits)
            changed.append(
                {
                    "path": relative,
                    "edits": [{"line": line, "col": col} for line, col, _end, _text in edits],
                    "diff": diff,
                    "after_source": after_source,
                }
            )
    if errors:
        return {"error": "；".join(errors[:5]), "changed_files": []}
    return {"error": "", "changed_files": changed}


def _build_move_edits(
    root: Path, files: Iterable[str], old_module: str, new_module: str
) -> dict[str, Any]:
    """更新所有指向旧模块的绝对 import（Import/ImportFrom）。"""

    changed: list[dict[str, Any]] = []
    errors: list[str] = []
    for relative in files:
        target = root / relative
        try:
            source = target.read_text(encoding="utf-8", errors="replace")
            tree = ast.parse(source)
        except (OSError, SyntaxError):
            continue
        edits: list[tuple[int, int, int, str]] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == old_module or alias.name.startswith(f"{old_module}."):
                        new_name = new_module + alias.name[len(old_module) :]
                        edits.append(_alias_name_edit(alias, new_name))
            elif isinstance(node, ast.ImportFrom) and int(node.level or 0) == 0:
                module = node.module or ""
                if module == old_module or module.startswith(f"{old_module}."):
                    new_name = new_module + module[len(old_module) :]
                    edits.append((node.lineno, node.col_offset + 5, node.col_offset + 5 + len(module), new_name))
        if edits:
            after_source, diff = _apply_edits(source, edits)
            changed.append(
                {
                    "path": relative,
                    "edits": [{"line": line, "col": col} for line, col, _end, _text in edits],
                    "diff": diff,
                    "after_source": after_source,
                }
            )
    if errors:
        return {"error": "；".join(errors[:5]), "changed_files": []}
    return {"error": "", "changed_files": changed}


# ---------------------------------------------------------------------------
# 位置编辑（ast 的 col_offset 是 UTF-8 字节偏移，按字节替换）
# ---------------------------------------------------------------------------
def _alias_name_edit(alias: ast.alias, new: str) -> tuple[int, int, int, str]:
    start = int(alias.col_offset or 0)
    return (int(alias.lineno or 0), start, start + len(alias.name), new)


def _name_edit(node: ast.Name, new: str) -> tuple[int, int, int, str]:
    start = int(node.col_offset or 0)
    return (int(node.lineno or 0), start, start + len(node.id), new)


def _node_name_edit(node: Any, old: str, new: str) -> tuple[int, int, int, str]:
    """旧接口：按 col_offset 替换（仅用于已知紧邻位置；定义名用 ``_def_name_edit``）。"""

    start = int(node.col_offset or 0)
    return (int(node.lineno or 0), start, start + len(old), new)


def _def_name_edit(node: Any, old: str, new: str, source_lines: list[str]) -> tuple[int, int, int, str]:
    """def/class 的 col_offset 指向关键字，需要按行搜索旧名字的字节位置。"""

    lineno = int(getattr(node, "lineno", 0) or 0)
    line = source_lines[lineno - 1] if 0 < lineno <= len(source_lines) else ""
    encoded = line.encode("utf-8")
    start = encoded.find(old.encode("utf-8"), int(getattr(node, "col_offset", 0) or 0))
    if start < 0:
        start = int(getattr(node, "col_offset", 0) or 0)
    return (lineno, start, start + len(old), new)


def _attribute_edit(node: ast.Attribute, old: str, new: str) -> tuple[int, int, int, str]:
    end = int(node.end_col_offset or 0)
    start = end - len(old)
    return (int(node.end_lineno or node.lineno or 0), max(0, start), end, new)


def _apply_edits(source: str, edits: list[tuple[int, int, int, str]]) -> tuple[str, list[dict[str, Any]]]:
    """应用行内编辑（同一行按列倒序；返回改写后源码与变更行 diff）。"""

    lines = source.splitlines(keepends=True)
    by_line: dict[int, list[tuple[int, int, str]]] = {}
    for lineno, start, end, text in edits:
        if lineno <= 0 or lineno > len(lines):
            continue
        by_line.setdefault(lineno, []).append((start, end, text))
    diff: list[dict[str, Any]] = []
    for lineno in sorted(by_line):
        original = lines[lineno - 1]
        ending = ""
        body = original
        if body.endswith("\r\n"):
            body, ending = body[:-2], "\r\n"
        elif body.endswith("\n"):
            body, ending = body[:-1], "\n"
        encoded = body.encode("utf-8")
        for start, end, text in sorted(by_line[lineno], key=lambda item: item[0], reverse=True):
            if start < 0 or end < start or end > len(encoded):
                continue
            encoded = encoded[:start] + text.encode("utf-8") + encoded[end:]
        after_body = encoded.decode("utf-8")
        lines[lineno - 1] = after_body + ending
        if after_body != body:
            diff.append({"line": lineno, "before": body, "after": after_body})
    return "".join(lines), diff


# ---------------------------------------------------------------------------
# 辅助
# ---------------------------------------------------------------------------
def _resolve_import_module(module: str, level: int, importer_relative: str) -> str:
    """把 (module, level) 解析成绝对点分模块名（相对 importer 的包）。"""

    if level <= 0:
        return module
    package = _files.module_of_file(importer_relative)
    parts = package.split(".") if package else []
    base = parts[: max(0, len(parts) - (level - 1))]
    if module:
        base += module.split(".")
    return ".".join(base)


def _count_identifier(root: Path, files: Iterable[str], name: str) -> int:
    """统计所有文件里作为 Python 标识符出现的次数（AST Name/定义/import/属性）。"""

    count = 0
    for relative in files:
        try:
            tree = ast.parse((root / relative).read_text(encoding="utf-8", errors="replace"))
        except (OSError, SyntaxError):
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Name) and node.id == name:
                count += 1
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.name == name:
                count += 1
            elif isinstance(node, ast.alias) and node.name == name:
                count += 1
            elif isinstance(node, ast.Attribute) and node.attr == name:
                count += 1
    return count


def _moved_python_files(source: Path, source_rel: str) -> list[str]:
    if source.is_file():
        return [source_rel] if source.suffix == ".py" else []
    results: list[str] = []
    for path in sorted(source.rglob("*.py")):
        results.append(f"{source_rel}/{path.relative_to(source).as_posix()}")
    return results


def _has_relative_imports(path: Path) -> bool:
    try:
        tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, SyntaxError):
        return True
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and int(node.level or 0) > 0:
            return True
    return False


def _elapsed(started: float) -> int:
    return int((time.perf_counter() - started) * 1000)


__all__ = ["rename_symbol", "move_module"]
