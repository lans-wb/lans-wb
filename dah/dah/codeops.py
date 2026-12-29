"""确定性代码操作：工作区地图 / 片段读取 / AST 结构解读 / 检索 / 写入 / 补丁 / 测试 / 运行。

设计铁律（见 data/toolgroup_v2_contract.md 第 1 节）：

- 纯标准库（ast / subprocess / pathlib / json / re / os / time），零第三方依赖；
- 所有路径先经 :func:`resolve_in_root` 校验，拒绝逃逸工作区；
- 公开函数一律返回 dict，失败降级成 ``{"ok": False, ...}``，不向调用方抛异常
  （唯一例外是 :func:`resolve_in_root` 按契约抛 ``ValueError``，由本模块内部与上层捕获）；
- **绝不写 stdout**：MCP 走 stdio 传输，``print`` 会污染协议，需要日志用 ``sys.stderr``；
- 所有子进程 ``shell=False``，带超时，输出各留最后 2000 字符。

``explain`` 是 AST 静态结构解读，**不是语义理解**：它不会推断业务含义，也不会执行代码。
"""

from __future__ import annotations

import ast
import builtins
import difflib
import fnmatch
import json
import os
import py_compile
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path, PurePosixPath
from typing import Any, Sequence

from . import paths

__all__ = [
    "map_workspace",
    "read_target",
    "explain",
    "search_code",
    "write_file",
    "patch_file",
    "run_tests",
    "run_script",
    "resolve_in_root",
]

# ---------------------------------------------------------------------------
# 常量（契约冻结，不要随意改）
# ---------------------------------------------------------------------------

MAX_READ_LINES = 400          # 单次最多返回行数（超出给 truncated + 首尾策略）
MAX_MATCHES = 200             # search_code 单次扫描命中上限
DEFAULT_TIMEOUT = 120         # run_tests 默认超时（秒）
MAX_FILE_BYTES = 400_000      # 超过只读头部并标 truncated
IGNORE_DIRS = {
    ".git", "__pycache__", ".pytest_cache", ".venv", "venv", "node_modules",
    ".dah_backups", ".dah", "dist", "build", ".mypy_cache", ".ruff_cache",
}

#: 子进程输出保留字符数（stdout / stderr 各自）。
_TAIL_CHARS = 2000

#: 只在这些文件上数行（更大的文件 lines 记 None，避免为了统计吃掉整个工作区）。
_LINE_COUNT_MAX_BYTES = 2_000_000

_CODE_SUFFIXES = {
    ".py", ".pyi", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx", ".java", ".go",
    ".rs", ".c", ".h", ".hpp", ".cpp", ".cc", ".cs", ".rb", ".php", ".sh",
    ".ps1", ".bat", ".cmd", ".lua", ".kt", ".swift", ".sql",
}
_CONFIG_SUFFIXES = {".toml", ".yml", ".yaml", ".json", ".ini", ".cfg", ".conf"}
_DOC_SUFFIXES = {".md", ".rst", ".txt"}
_ENTRY_NAMES = {"main.py", "app.py", "__main__.py", "run.bat", "run.ps1", "run.sh"}

_LANG = {
    "py": "python", "pyi": "python", "js": "javascript", "mjs": "javascript",
    "cjs": "javascript", "ts": "typescript", "tsx": "tsx", "jsx": "jsx",
    "json": "json", "md": "markdown", "rst": "rst", "txt": "text", "toml": "toml",
    "yml": "yaml", "yaml": "yaml", "ini": "ini", "cfg": "ini", "bat": "batch",
    "cmd": "batch", "ps1": "powershell", "sh": "shell", "c": "c", "h": "c",
    "hpp": "cpp", "cpp": "cpp", "cc": "cpp", "java": "java", "go": "go",
    "rs": "rust", "sql": "sql", "html": "html", "htm": "html", "css": "css",
    "scss": "scss", "xml": "xml", "csv": "csv",
}

#: explain 的诚实边界说明（必须出现在 notes 里）。
_AST_BOUNDARY = "结构解读（AST 静态分析），不是语义理解"

_KIND_RANK = {"entry": 0, "source": 1, "test": 2, "config": 3, "doc": 4}


# ---------------------------------------------------------------------------
# 路径安全
# ---------------------------------------------------------------------------


def _norm(path: Path) -> str:
    """用于比较的规范化字符串（Windows 大小写不敏感）。"""
    return os.path.normcase(str(path))


def resolve_in_root(root: str | Path, target: str | Path, *, must_exist: bool = True) -> Path:
    """把 target 解析成 root 内的绝对路径；逃逸或不存在 → ``ValueError``。

    - ``root`` 解析为绝对路径（不需预先存在）；
    - ``target`` 为相对路径时拼到 root 下，为绝对路径时必须在 root 内；
    - ``..`` 上跳和指向 root 外的符号链接都算逃逸；
    - ``must_exist=True`` 时目标不存在也抛 ``ValueError("not-found: ...")``。

    这是本模块唯一会抛异常的公开函数（契约要求），其余公开函数都把异常兜成 ``ok=False``。
    """
    base = Path(root).expanduser().resolve()
    raw = Path(target).expanduser()
    candidate = raw if raw.is_absolute() else (base / raw)
    resolved = candidate.resolve()
    if _norm(resolved) != _norm(base) and not _norm(resolved).startswith(_norm(base) + os.sep):
        raise ValueError(f"escapes-root: {target!r} 不在工作区 {str(base)!r} 内")
    if must_exist and not resolved.exists():
        raise ValueError(f"not-found: {target!r}（解析为 {str(resolved)!r}）")
    return resolved


def _rel(base: Path, path: Path) -> str:
    """绝对路径 → root 相对的 posix 路径（统一用 ``/``，跨平台稳定）。"""
    try:
        rel = os.path.relpath(str(path), str(base))
    except ValueError:  # 不同盘符
        return str(path).replace(os.sep, "/")
    return rel.replace(os.sep, "/")


def _abs_of(base: Path, rel: str) -> Path:
    """posix 相对路径 → 绝对路径。"""
    return Path(base, *rel.split("/"))


# ---------------------------------------------------------------------------
# 通用小工具
# ---------------------------------------------------------------------------


def _fail(exc: BaseException, **extra: Any) -> dict[str, Any]:
    """统一失败返回：不抛异常，只给 ok/error。"""
    payload: dict[str, Any] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    payload.update(extra)
    return payload


def _lang_of(name: str) -> str:
    suffix = PurePosixPath(name).suffix.lower().lstrip(".")
    return _LANG.get(suffix, suffix or "unknown")


def _count_lines(path: Path, size: int) -> int | None:
    """数行数（按字节块数 ``\\n``，不把整文件读进内存）；过大返回 None。"""
    if size > _LINE_COUNT_MAX_BYTES:
        return None
    total = 0
    last = b""
    try:
        with path.open("rb") as fh:
            while True:
                chunk = fh.read(1 << 16)
                if not chunk:
                    break
                total += chunk.count(b"\n")
                last = chunk
    except OSError:
        return None
    if last and not last.endswith(b"\n"):
        total += 1
    return total


def _read_text_capped(path: Path) -> tuple[str, bool, str]:
    """读文本文件，超过 MAX_FILE_BYTES 只读头部。返回 (text, truncated, note)。"""
    try:
        size = path.stat().st_size
    except OSError:
        size = 0
    if size > MAX_FILE_BYTES:
        with path.open("rb") as fh:
            head = fh.read(MAX_FILE_BYTES)
        return head.decode("utf-8", errors="replace"), True, f"head-only（文件 {size} 字节 > {MAX_FILE_BYTES}）"
    with path.open("rb") as fh:
        return fh.read().decode("utf-8", errors="replace"), False, ""


def _looks_binary(path: Path) -> bool:
    """前 8KB 有 NUL 就当二进制跳过。"""
    try:
        with path.open("rb") as fh:
            head = fh.read(8192)
    except OSError:
        return True
    return b"\x00" in head


def _pattern_ok(rel: str, patterns: Sequence[str] | None) -> bool:
    if not patterns:
        return True
    name = PurePosixPath(rel).name
    return any(fnmatch.fnmatch(rel, pat) or fnmatch.fnmatch(name, pat) for pat in patterns)


def _scan_tree(
    base: Path,
    *,
    max_depth: int,
    patterns: Sequence[str] | None = None,
) -> tuple[list[tuple[str, int]], list[str]]:
    """遍历工作区（剪枝 IGNORE_DIRS）。返回 ([(rel, size)], [rel dirs])，均按字典序。

    ``max_depth`` 指文件层级：root 下直接的文件是第 1 层。
    """
    files: list[tuple[str, int]] = []
    dirs: list[str] = []
    stack: list[tuple[Path, int]] = [(base, 0)]  # (目录, 目录所在层级；root=0)
    while stack:
        cur, depth = stack.pop()
        try:
            with os.scandir(cur) as it:
                entries = list(it)
        except OSError:
            continue
        for entry in entries:
            try:
                if entry.is_dir(follow_symlinks=False):
                    if entry.name in IGNORE_DIRS:
                        continue
                    dirs.append(_rel(base, Path(entry.path)))
                    if depth + 1 < max_depth:
                        stack.append((Path(entry.path), depth + 1))
                elif entry.is_file(follow_symlinks=False):
                    rel = _rel(base, Path(entry.path))
                    if not _pattern_ok(rel, patterns):
                        continue
                    try:
                        size = entry.stat().st_size
                    except OSError:
                        size = 0
                    files.append((rel, size))
            except OSError:
                continue
    files.sort(key=lambda item: item[0])
    dirs.sort()
    return files, dirs


# ---------------------------------------------------------------------------
# map_workspace
# ---------------------------------------------------------------------------


def _kind_of(rel: str) -> str:
    """分类：entry / test / config / doc / source（顺序即优先级）。"""
    pure = PurePosixPath(rel)
    name = pure.name.lower()
    suffix = pure.suffix.lower()
    if name in _ENTRY_NAMES:
        return "entry"
    parents = {part.lower() for part in pure.parts[:-1]}
    if suffix in _CODE_SUFFIXES and ("tests" in parents or "test" in parents):
        return "test"
    if suffix in _CODE_SUFFIXES and (name.startswith("test_") or name.endswith("_test.py")):
        return "test"
    if suffix in _CONFIG_SUFFIXES:
        return "config"
    if suffix in _DOC_SUFFIXES:
        return "doc"
    return "source"


def _map_sort_key(item: tuple[str, int, str]) -> tuple[int, int, str]:
    rel, _size, kind = item
    rank = _KIND_RANK.get(kind, 1)
    depth = rel.count("/") + 1
    # 只有 source 组按「浅→深」，其余组同组按 path 字典序（确定性）。
    return (rank, depth if kind == "source" else 0, rel)


def map_workspace(
    root: str | Path,
    *,
    limit: int = 80,
    max_depth: int = 5,
    patterns: Sequence[str] | None = None,
) -> dict[str, Any]:
    """工作区结构化地图（不读全文，只统计）。

    返回 ``{"ok","root","dirs","dirs_truncated","files":[{"path","lines","bytes","lang","kind"}],
    "entrypoints":[rel...],"tests":[rel...],"counts":{"py":3,...},"truncated","note"}``。

    - ``kind``：entry（main.py/app.py/__main__.py/run.bat 等）/ test（tests/ 或 test_*.py）/
      config（toml/yml/json/ini）/ doc（md/rst/txt）/ source；
    - 排序：entry → source（浅→深）→ test → config → doc，同组按 path 字典序；
    - ``dirs`` 是相对目录列表（最多 200 条，超出置 ``dirs_truncated``）；
    - 只为返回的（≤ limit 个）文件数行，保证大工作区也快。
    """
    try:
        base = resolve_in_root(root, ".", must_exist=True)
        if not base.is_dir():
            return {"ok": False, "error": f"not-a-directory: {str(base)!r}"}
        cap = max(0, int(limit))
        scanned, dirs = _scan_tree(base, max_depth=max(1, int(max_depth)), patterns=patterns)
        rows = [(rel, size, _kind_of(rel)) for rel, size in scanned]
        rows.sort(key=_map_sort_key)

        counts: dict[str, int] = {}
        for rel, _size, _kind in rows:
            suffix = PurePosixPath(rel).suffix.lower().lstrip(".") or "none"
            counts[suffix] = counts.get(suffix, 0) + 1
        counts["total_files"] = len(rows)

        selected = rows[:cap]
        files: list[dict[str, Any]] = []
        for rel, size, kind in selected:
            lines = _count_lines(_abs_of(base, rel), size)
            files.append({
                "path": rel,
                "lines": lines,
                "bytes": size,
                "lang": _lang_of(rel),
                "kind": kind,
            })

        entrypoints = [rel for rel, _size, kind in rows if kind == "entry"]
        tests = [rel for rel, _size, kind in rows if kind == "test"]
        truncated = len(rows) > len(selected)
        note = f"仅返回前 {len(selected)} 个文件（共 {len(rows)} 个）" if truncated else ""
        return {
            "ok": True,
            "root": str(base),
            "dirs": dirs[:200],
            "dirs_truncated": len(dirs) > 200,
            "files": files,
            "entrypoints": entrypoints,
            "tests": tests,
            "counts": counts,
            "truncated": truncated,
            "note": note,
        }
    except Exception as exc:  # noqa: BLE001 - 公开层兜底，绝不抛给调用方
        return _fail(exc)


# ---------------------------------------------------------------------------
# 符号定位（read_target / explain 共用）
# ---------------------------------------------------------------------------


def _parse_python(text: str) -> ast.Module | None:
    try:
        return ast.parse(text)
    except (SyntaxError, ValueError):
        return None


def _symbol_nodes(tree: ast.Module) -> dict[str, ast.AST]:
    """模块内所有函数/类/模块级赋值名 → 节点（同名取第一个）。"""
    found: dict[str, ast.AST] = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            found.setdefault(node.name, node)
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    found.setdefault(target.id, node)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            found.setdefault(node.target.id, node)
    return found


def _symbol_span(node: ast.AST) -> tuple[int, int]:
    """符号定义行区间（含 decorator 行）。"""
    start = int(getattr(node, "lineno", 1) or 1)
    for deco in getattr(node, "decorator_list", []) or []:
        start = min(start, int(getattr(deco, "lineno", start) or start))
    end = int(getattr(node, "end_lineno", start) or start)
    return max(1, start), max(start, end)


def _parent_map(tree: ast.Module) -> dict[int, ast.AST]:
    parents: dict[int, ast.AST] = {}
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            parents[id(child)] = parent
    return parents


def _call_name(call: ast.Call) -> str:
    """ast.Call → 被调用的名字（``a.b()`` 取 ``b``）。"""
    func = call.func
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return ""


def _format_arg(arg: ast.arg, default: ast.AST | None) -> tuple[str, dict[str, str]]:
    """格式化成 ``name: T = d`` 片段，同时产出 params 结构。"""
    annotation = ast.unparse(arg.annotation) if arg.annotation is not None else ""
    default_text = ast.unparse(default) if default is not None else ""
    piece = arg.arg
    if annotation:
        piece += f": {annotation}"
    if default_text:
        piece += f" = {default_text}"
    return piece, {"name": arg.arg, "annotation": annotation, "default": default_text}


def _format_arguments(args: ast.arguments) -> tuple[str, list[dict[str, str]]]:
    """把 ast.arguments 渲染成参数串与 params 列表。"""
    pieces: list[str] = []
    params: list[dict[str, str]] = []
    positional = list(getattr(args, "posonlyargs", []) or []) + list(args.args)
    defaults = list(args.defaults or [])
    pad = len(positional) - len(defaults)
    posonly_count = len(getattr(args, "posonlyargs", []) or [])
    for index, arg in enumerate(positional):
        default = defaults[index - pad] if index >= pad else None
        piece, row = _format_arg(arg, default)
        pieces.append(piece)
        params.append(row)
        if posonly_count and index == posonly_count - 1:
            pieces.append("/")
    if args.vararg is not None:
        piece, row = _format_arg(args.vararg, None)
        pieces.append("*" + piece)
        params.append(row)
    elif args.kwonlyargs:
        pieces.append("*")
    for index, arg in enumerate(args.kwonlyargs):
        default = (args.kw_defaults or [None] * len(args.kwonlyargs))[index]
        piece, row = _format_arg(arg, default)
        pieces.append(piece)
        params.append(row)
    if args.kwarg is not None:
        piece, row = _format_arg(args.kwarg, None)
        pieces.append("**" + piece)
        params.append(row)
    return ", ".join(pieces), params


def _signature(node: ast.AST) -> str:
    """函数/类的单行签名（含注解、默认值、返回类型）。"""
    if isinstance(node, ast.ClassDef):
        bases = [ast.unparse(base) for base in node.bases]
        bases.extend(f"{ast.unparse(kw)}" for kw in node.keywords)
        head = f"class {node.name}"
        return f"{head}({', '.join(bases)})" if bases else head
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        prefix = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
        joined, _params = _format_arguments(node.args)
        tail = f" -> {ast.unparse(node.returns)}" if node.returns is not None else ""
        return f"{prefix} {node.name}({joined}){tail}"
    if isinstance(node, (ast.Assign, ast.AnnAssign)):
        return ast.unparse(node)[:160]
    return type(node).__name__


def _complexity(nodes: Sequence[ast.AST]) -> dict[str, int]:
    """控制流复杂度：分支/循环/异常处理/最大嵌套/总分（确定性整数）。"""
    branches = loops = handlers = max_nesting = 0

    def visit(node: ast.AST, depth: int = 0) -> None:
        nonlocal branches, loops, handlers, max_nesting
        if depth > max_nesting:
            max_nesting = depth
        for child in ast.iter_child_nodes(node):
            inner = depth
            if isinstance(child, (ast.For, ast.AsyncFor, ast.While)):
                loops += 1
                inner = depth + 1
            elif isinstance(child, ast.If):
                branches += 1
                inner = depth + 1
            elif isinstance(child, ast.ExceptHandler):
                handlers += 1
                inner = depth + 1
            elif isinstance(child, (ast.Try, ast.With, ast.AsyncWith)):
                inner = depth + 1
            visit(child, inner)

    for node in nodes:
        visit(node)
    return {
        "branches": branches,
        "loops": loops,
        "handlers": handlers,
        "max_nesting": max_nesting,
        "score": branches + loops + handlers,
    }


# ---------------------------------------------------------------------------
# read_target
# ---------------------------------------------------------------------------


def read_target(
    root: str | Path,
    path: Any,
    *,
    symbol: str = "",
    start: int | None = None,
    end: int | None = None,
    limit: int = MAX_READ_LINES,
) -> dict[str, Any]:
    """读文件片段；给 ``symbol`` 时只返回该符号定义块（含 decorator 行）。

    返回 ``{"ok","path","lang","total_lines","span":[a,b],"text","symbols":[...],"truncated","note"}``，
    ``span`` 为 1-based 闭区间。超过 ``limit`` 行或 ``start`` 不在开头都会置 ``truncated``。
    """
    try:
        base_root = resolve_in_root(root, ".", must_exist=True)
        base = resolve_in_root(base_root, path, must_exist=True)
        if base.is_dir():
            return {"ok": False, "error": f"not-a-file: {_rel(base_root, base)}"}
        text, truncated, note = _read_text_capped(base)
        lines = text.splitlines()
        total = len(lines)
        cap = max(1, int(limit))

        symbols: list[dict[str, Any]] = []
        tree = _parse_python(text) if base.suffix.lower() == ".py" else None
        if tree is not None:
            for node in tree.body:
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    symbols.append({
                        "name": node.name,
                        "kind": "class" if isinstance(node, ast.ClassDef) else "function",
                        "line": int(getattr(node, "lineno", 1) or 1),
                    })

        if symbol:
            if tree is None:
                return {"ok": False, "error": f"symbol-unsupported: {base.name} 不是可解析的 Python 文件"}
            node = _symbol_nodes(tree).get(symbol)
            if node is None:
                return {"ok": False, "error": f"symbol-not-found: {symbol!r}"}
            first, last = _symbol_span(node)
            last = min(last, max(first, first + cap - 1))
            span = [first, last]
            body = "\n".join(lines[first - 1:last])
            return {
                "ok": True,
                "path": _rel(base_root, base),
                "lang": _lang_of(base.name),
                "total_lines": total,
                "span": span,
                "text": body,
                "symbols": symbols,
                "truncated": last < _symbol_span(node)[1],
                "note": note,
            }

        first = 1 if start is None else max(1, int(start))
        if first > total:
            return {
                "ok": False,
                "error": f"out-of-range: start={first} 超过总行数 {total}",
                "total_lines": total,
            }
        if end is not None and int(end) < first:
            return {
                "ok": False,
                "error": f"bad-range: end={int(end)} < start={first}",
                "total_lines": total,
            }
        wanted_end = total if end is None else int(end)
        last = min(total, wanted_end, first + cap - 1)
        span = [first, last]
        body = "\n".join(lines[first - 1:last])
        is_truncated = truncated or first > 1 or last < total
        return {
            "ok": True,
            "path": _rel(base_root, base),
            "lang": _lang_of(base.name),
            "total_lines": total,
            "span": span,
            "text": body,
            "symbols": symbols,
            "truncated": is_truncated,
            "note": note,
        }
    except Exception as exc:  # noqa: BLE001
        return _fail(exc)


# ---------------------------------------------------------------------------
# explain
# ---------------------------------------------------------------------------


def _iter_python_files(base: Path, *, max_depth: int = 6, cap: int = 600) -> list[tuple[str, Path]]:
    """遍历 python 文件（剪枝 IGNORE_DIRS，有上限），返回 [(rel, abs)]。"""
    found: list[tuple[str, Path]] = []
    stack: list[tuple[Path, int]] = [(base, 0)]
    while stack and len(found) < cap:
        cur, depth = stack.pop()
        try:
            with os.scandir(cur) as it:
                entries = list(it)
        except OSError:
            continue
        for entry in entries:
            if len(found) >= cap:
                break
            try:
                if entry.is_dir(follow_symlinks=False):
                    if entry.name in IGNORE_DIRS or depth + 1 > max_depth:
                        continue
                    stack.append((Path(entry.path), depth + 1))
                elif entry.is_file(follow_symlinks=False) and entry.name.endswith(".py"):
                    found.append((_rel(base, Path(entry.path)), Path(entry.path)))
            except OSError:
                continue
    found.sort(key=lambda item: item[0])
    return found


def _find_tests_mentioning(base: Path, symbol: str, *, limit: int) -> list[str]:
    """在 tests 目录 / test_*.py 里找文本提到该符号的文件（best-effort，确定性）。"""
    pattern = re.compile(rf"\b{re.escape(symbol)}\b")
    hits: list[str] = []
    for rel, abs_path in _iter_python_files(base):
        pure = PurePosixPath(rel)
        name = pure.name
        in_tests = "tests" in {part.lower() for part in pure.parts[:-1]}
        if not (in_tests or name.startswith("test_") or name.endswith("_test.py")):
            continue
        try:
            if abs_path.stat().st_size > MAX_FILE_BYTES:
                continue
            text = abs_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if pattern.search(text):
            hits.append(rel)
        if len(hits) >= limit:
            break
    return sorted(hits)[:limit]


def _explain_symbol(tree: ast.Module, node: ast.AST, node_name: str,
                    *, limit: int) -> dict[str, Any]:
    """函数/类级结构解读（path 字段由 :func:`explain` 回填）。"""
    first, last = _symbol_span(node)
    if isinstance(node, ast.Assign) or isinstance(node, ast.AnnAssign):
        kind = "assignment"
    elif isinstance(node, ast.ClassDef):
        kind = "class"
    elif isinstance(node, ast.AsyncFunctionDef):
        kind = "async function"
    else:
        kind = "function"
        parents = _parent_map(tree)
        parent = parents.get(id(node))
        while parent is not None:
            if isinstance(parent, ast.ClassDef):
                kind = "method"
                break
            parent = parents.get(id(parent))

    doc = (ast.get_docstring(node) or "") if getattr(node, "body", None) else ""
    params: list[dict[str, str]] = []
    returns = ""
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        _joined, params = _format_arguments(node.args)
        returns = ast.unparse(node.returns) if node.returns is not None else ""

    calls: list[str] = []
    for child in ast.walk(node):
        if isinstance(child, ast.Call):
            name = _call_name(child)
            if name and name not in calls:
                calls.append(name)
    calls.sort()
    calls = calls[:limit]

    called_by: list[str] = []
    for other in ast.walk(tree):
        if not isinstance(other, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        if other is node or other.name == node_name:
            continue
        for child in ast.walk(other):
            if isinstance(child, ast.Call) and _call_name(child) == node_name:
                if other.name not in called_by:
                    called_by.append(other.name)
                break
    called_by.sort()

    notes = [
        _AST_BOUNDARY,
        f"定义块：第 {first}-{last} 行（含 decorator）",
        "calls / called_by 只按名字匹配，不做跨模块解析与类型推断",
    ]
    return {
        "ok": True,
        "kind": kind,
        "path": "",
        "symbol": node_name,
        "line": first,
        "signature": _signature(node),
        "doc": doc.strip(),
        "params": params,
        "returns": returns,
        "complexity": _complexity([node]),
        "calls": calls,
        "called_by_sample": called_by[:limit],
        "tests": [],
        "notes": notes,
    }


def explain(
    root: str | Path,
    path: str = "",
    *,
    symbol: str = "",
    limit: int = 40,
) -> dict[str, Any]:
    """结构解读（AST 静态分析，**不是语义理解**）。

    - 给 ``path``：文件级（``summary`` / ``imports`` / ``symbols`` / ``complexity`` / ``todos`` / ``notes``）；
    - 给 ``symbol``（可带 ``path``）：函数/类级（``signature`` / ``params`` / ``returns`` /
      ``complexity`` / ``calls`` / ``called_by_sample`` / ``tests`` / ``notes``）；
    - 只给 ``symbol`` 不给 ``path`` 时，在工作区里按路径字典序找第一个定义它的 .py 文件。

    ``notes`` 一定包含「结构解读（AST 静态分析），不是语义理解」。
    """
    try:
        base_root = resolve_in_root(root, ".", must_exist=True)
        cap = max(1, int(limit))
        notes: list[str] = [_AST_BOUNDARY]

        if not path and symbol:
            located = ""
            needle = re.compile(rf"^\s*(?:async\s+)?(?:def|class)\s+{re.escape(symbol)}\b", re.MULTILINE)
            for rel, abs_path in _iter_python_files(base_root):
                try:
                    if abs_path.stat().st_size > MAX_FILE_BYTES:
                        continue
                    if needle.search(abs_path.read_text(encoding="utf-8", errors="replace")):
                        located = rel
                        break
                except OSError:
                    continue
            if not located:
                return {"ok": False, "error": f"symbol-not-found: {symbol!r}"}
            path = located

        if not path:
            return {"ok": False, "error": "missing-path-or-symbol"}

        target = resolve_in_root(base_root, path, must_exist=True)
        if target.is_dir():
            return {"ok": False, "error": f"not-a-file: {_rel(base_root, target)}"}
        text, _truncated, note = _read_text_capped(target)
        rel = _rel(base_root, target)
        if note:
            notes.append(note)
        tree = _parse_python(text) if target.suffix.lower() == ".py" else None

        if symbol:
            if tree is None:
                return {"ok": False, "error": f"symbol-unsupported: {target.name} 不是可解析的 Python 文件"}
            node = _symbol_nodes(tree).get(symbol)
            if node is None:
                return {"ok": False, "error": f"symbol-not-found: {symbol!r}"}
            payload = _explain_symbol(tree, node, node_name=symbol, limit=cap)
            payload["path"] = rel
            payload["tests"] = _find_tests_mentioning(base_root, symbol, limit=5)
            payload["notes"] = notes + [item for item in payload["notes"] if item != _AST_BOUNDARY]
            return payload

        if tree is None:
            return {
                "ok": True,
                "path": rel,
                "lang": _lang_of(target.name),
                "summary": f"非 Python 文件（{len(text.splitlines())} 行），未做结构化解读",
                "imports": [],
                "symbols": [],
                "complexity": _complexity([]),
                "todos": [],
                "notes": notes,
            }

        imports: list[str] = []
        for node in tree.body:
            if isinstance(node, ast.Import):
                imports.extend(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                prefix = "." * int(node.level or 0) + (node.module or "")
                for alias in node.names:
                    # 相对导入：``from . import util`` -> ".util"；``from .models import User``
                    # -> ".models.User"；绝对导入 -> "pkg.module.Name"。不要产生 "..util"。
                    if node.module:
                        imports.append(f"{prefix}.{alias.name}")
                    else:
                        imports.append(f"{prefix}{alias.name}")

        symbols: list[dict[str, Any]] = []
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                kind = "class" if isinstance(node, ast.ClassDef) else "function"
                symbols.append({
                    "name": node.name,
                    "kind": kind,
                    "line": int(getattr(node, "lineno", 1) or 1),
                    "signature": _signature(node),
                })
        symbols = symbols[:cap]

        todos: list[dict[str, Any]] = []
        for index, line in enumerate(text.splitlines(), start=1):
            if re.search(r"\b(TODO|FIXME|XXX|HACK)\b", line):
                todos.append({"line": index, "text": line.strip()[:160]})
                if len(todos) >= cap:
                    break

        doc = ast.get_docstring(tree) or ""
        first_line = doc.strip().splitlines()[0][:100] if doc.strip() else "无模块 docstring"
        definition_count = len([n for n in tree.body
                                if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))])
        total_lines = len(text.splitlines())
        complexity = _complexity(list(tree.body))
        complexity["functions"] = definition_count
        complexity["lines"] = total_lines
        notes.append(f"统计口径：模块级 {definition_count} 个定义，{total_lines} 行")
        return {
            "ok": True,
            "path": rel,
            "lang": _lang_of(target.name),
            "summary": f"{first_line}（{definition_count} 个定义 / {total_lines} 行）",
            "imports": imports,
            "symbols": symbols,
            "complexity": complexity,
            "todos": todos,
            "notes": notes,
        }
    except Exception as exc:  # noqa: BLE001
        return _fail(exc)


# ---------------------------------------------------------------------------
# search_code
# ---------------------------------------------------------------------------


#: 定义行特征（多语言，尽量保守）：行首是 def/class/func/fn/function/struct 等关键字
_DEF_LINE = re.compile(
    r"^\s*(?:export\s+|pub\s+|public\s+|private\s+|protected\s+|internal\s+|static\s+|final\s+|"
    r"async\s+|unsafe\s+|extern\s+)*(?:def|class|func|fn|function|interface|struct|enum|type|"
    r"impl|trait|object|record|module|namespace)\s+", re.IGNORECASE)


def _is_definition_line(line: str, needle: str, *, regex: bool = False) -> bool:
    """这行是不是「定义」而不是「使用」（廉价启发式，够用来排序）。

    ``regex`` 模式下不能拿正则串去做 ``\\b`` 名字匹配（``^def\\s+\\w+`` 永远匹配不上），
    此时退化为「行首是定义关键字就算定义」——这行已经命中用户的 pattern，所以够了。
    """
    stripped = line.lstrip()
    if not _DEF_LINE.match(stripped):
        return False
    if regex:
        return True
    return re.search(rf"\b{re.escape(needle)}\b", line) is not None


def search_code(
    root: str | Path,
    query: str,
    *,
    regex: bool = False,
    glob: str = "",
    limit: int = 40,
    ignore_case: bool = True,
    context: int = 0,
    word: bool = False,
    lang: str = "",
    count_only: bool = False,
) -> dict[str, Any]:
    """文本 / 正则检索（不依赖外部 grep），**带上下文行、整词匹配、语言过滤与相关性排序**。

    返回 ``{"ok","query","matches":[{"path","line","text","before"?,"after"?,
    "is_definition"}],"files":[{"path","count"}],"total","files_hit","truncated","note"}``。

    为什么不是简单的逐行 grep：
    - **排序按相关性**——定义行 > 源码 > 测试/文档，同分按命中次数与路径；
      按字母序排会让 `dah/` 永远压住 `tests/`，模型得自己翻；
    - **上下文行**（``context=N``）让模型少发一次 `read`（省一次往返就是省 token）；
    - ``count_only=True`` 只回每文件命中数（"有多少处"这类问题最省）；
    - ``word=True`` 整词匹配（``helper`` 不命中 ``helper_x``），``lang="py,js"`` 按后缀过滤。
    二进制与超 400KB 的文件跳过/只搜头部；命中总数有 ``MAX_MATCHES`` 上限并如实标注。
    """
    try:
        base = resolve_in_root(root, ".", must_exist=True)
        needle = str(query or "")
        if not needle.strip():
            return {"ok": False, "error": "empty-query"}
        cap = max(1, int(limit))
        flags = re.IGNORECASE if ignore_case else 0
        body = needle if regex else re.escape(needle)
        if word:
            body = rf"\b(?:{body})\b"
        pattern = re.compile(body, flags)
        want_context = max(0, min(5, int(context)))
        lang_set = {
            ("." + item.strip().lstrip(".").lower())
            for item in str(lang or "").replace("，", ",").split(",")
            if item.strip()
        }

        # 逐文件收集：文件 → [(行号, 文本, 是否定义)]
        per_file: dict[str, list[tuple[int, str, bool]]] = {}
        total = 0
        capped = False
        scanned, _dirs = _scan_tree(base, max_depth=12)
        for rel, _size in scanned:
            if glob and not _pattern_ok(rel, (glob,)):
                continue
            if lang_set and PurePosixPath(rel).suffix.lower() not in lang_set:
                continue
            abs_path = _abs_of(base, rel)
            if _looks_binary(abs_path):
                continue
            text, _trunc, _note = _read_text_capped(abs_path)
            hits: list[tuple[int, str, bool]] = []
            for line_no, line in enumerate(text.splitlines(), start=1):
                if not pattern.search(line):
                    continue
                total += 1
                hits.append((line_no, line.strip()[:200],
                             _is_definition_line(line, needle, regex=regex)))
                if total >= MAX_MATCHES:
                    capped = True
                    break
            if hits:
                per_file[rel] = hits
            if capped:
                break

        # 相关性排序：定义多、非测试、命中多的文件优先；同分按路径稳定排序
        def rank(rel: str) -> tuple[int, int, int, str]:
            hits = per_file[rel]
            defs = sum(1 for _line, _text, is_def in hits if is_def)
            pure = PurePosixPath(rel)
            is_test = ("tests" in {part.lower() for part in pure.parts[:-1]}
                       or pure.name.startswith("test_") or pure.name.endswith("_test.py"))
            is_doc = pure.suffix.lower() in {".md", ".rst", ".txt"}
            tier = 0 if not (is_test or is_doc) else 1
            return (-defs, tier, -len(hits), rel)

        ordered = sorted(per_file, key=rank)
        files = [{"path": rel, "count": len(per_file[rel])} for rel in ordered]
        matches: list[dict[str, Any]] = []
        if not count_only:
            for rel in ordered:
                if len(matches) >= cap:
                    break
                rows = per_file[rel]
                text_lines = _read_text_capped(_abs_of(base, rel))[0].splitlines()
                # 同文件内定义行排前面：`resolve_in_root` 这类查询里，docstring 引用往往先命中，
                # 把真正的 `def` 挤到第 4 条之后——模型还得自己扫。
                for line_no, line_text, is_def in sorted(rows, key=lambda row: (not row[2], row[0])):
                    if len(matches) >= cap:
                        break
                    item: dict[str, Any] = {"path": rel, "line": line_no,
                                            "text": line_text, "is_definition": is_def}
                    if want_context:
                        # 目标：取最近的 N 条**非空**邻行。空行没信息量，但也不能因此就交白卷，
                        # 所以按 want_context*3 的窗口向后/前探，凑够 N 条就停。
                        span = max(want_context * 3, want_context + 2)
                        before: list[str] = []
                        for row in reversed(text_lines[max(0, line_no - 1 - span):line_no - 1]):
                            if row.strip():
                                before.append(row.strip()[:160])
                                if len(before) >= want_context:
                                    break
                        after: list[str] = []
                        for row in text_lines[line_no: line_no + span]:
                            if row.strip():
                                after.append(row.strip()[:160])
                                if len(after) >= want_context:
                                    break
                        item["before"] = list(reversed(before))
                        item["after"] = after
                    matches.append(item)

        truncated = bool(capped) or (not count_only and total > len(matches))
        notes: list[str] = []
        if capped:
            notes.append(f"命中数达到上限 {MAX_MATCHES}，结果可能不完整")
        if count_only:
            notes.append("count_only=true：只回每文件命中数")
        return {
            "ok": True,
            "query": needle,
            "matches": matches,
            "files": files,
            "total": total,
            "files_hit": len(per_file),
            "truncated": truncated,
            "note": "；".join(notes),
        }
    except Exception as exc:  # noqa: BLE001
        return _fail(exc)


# ---------------------------------------------------------------------------
# 写入 / 补丁
# ---------------------------------------------------------------------------


def _verify_kind(name: str) -> str:
    suffix = PurePosixPath(name).suffix.lower()
    if suffix == ".py":
        return "py_compile"
    if suffix == ".json":
        return "json"
    if suffix == ".toml":
        return "toml"
    return "text"


def _verify_content(name: str, content: str) -> dict[str, Any]:
    """按扩展名校验内容；失败不写盘。返回 {"kind","ok","error"}。"""
    kind = _verify_kind(name)
    try:
        if kind == "py_compile":
            with tempfile.TemporaryDirectory(prefix="dah-verify-") as tmp:
                source = Path(tmp) / "check.py"
                source.write_bytes(content.encode("utf-8"))
                py_compile.compile(str(source), cfile=str(Path(tmp) / "check.pyc"), doraise=True)
        elif kind == "json":
            json.loads(content)
        elif kind == "toml":
            pass  # 契约要求：toml 不校验
        else:
            if not content.strip():
                return {"kind": kind, "ok": False, "error": "empty-content"}
        return {"kind": kind, "ok": True, "error": ""}
    except Exception as exc:  # noqa: BLE001
        return {"kind": kind, "ok": False, "error": f"{type(exc).__name__}: {exc}"}


def _backup_path(base_root: Path, target: Path) -> Path:
    """备份到 <root>/.dah_backups/<YYYYMMDD-HHMMSS>-<name>（同秒冲突加序号）。"""
    folder = base_root / ".dah_backups"
    folder.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    candidate = folder / f"{stamp}-{target.name}"
    counter = 1
    while candidate.exists():
        candidate = folder / f"{stamp}-{target.name}.{counter}"
        counter += 1
    return candidate


def _atomic_write(target: Path, content: str) -> None:
    """同目录 .tmp + os.replace 原子写（二进制写，避免 Windows 换行改写）。"""
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    try:
        tmp.write_bytes(content.encode("utf-8"))
        os.replace(tmp, target)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def write_file(
    root: str | Path,
    path: Any,
    content: str,
    *,
    overwrite: bool = False,
    verify: bool = True,
) -> dict[str, Any]:
    """原子写文件（.tmp + os.replace）；已存在且 ``overwrite=False`` → ``ok=False``。

    ``verify``：.py → py_compile（临时文件，失败不落盘）；.json → json.loads；.toml 不校验；
    其他非空即通过。覆盖写先备份到 ``<root>/.dah_backups/<YYYYMMDD-HHMMSS>-<name>``。
    """
    verification = {"kind": "", "ok": False, "error": "not-run"}
    backup = ""
    try:
        base_root = resolve_in_root(root, ".", must_exist=True)
        target = resolve_in_root(base_root, path, must_exist=False)
        if target.is_dir():
            return {"ok": False, "path": _rel(base_root, target), "bytes": 0, "created": False,
                    "backup": "", "verification": verification, "error": "is-a-directory",
                    "note": ""}
        existed = target.exists()
        if existed and not overwrite:
            return {"ok": False, "path": _rel(base_root, target), "bytes": 0, "created": False,
                    "backup": "", "verification": verification, "error": f"exists: {target.name}",
                    "note": "已存在且 overwrite=False"}
        payload = content if isinstance(content, str) else str(content)
        if verify:
            verification = _verify_content(target.name, payload)
            if not verification["ok"]:
                return {"ok": False, "path": _rel(base_root, target), "bytes": 0, "created": False,
                        "backup": "", "verification": verification,
                        "error": f"verify-failed: {verification['error']}", "note": "未写盘"}
        if existed:
            backup_path = _backup_path(base_root, target)
            backup_path.write_bytes(target.read_bytes())
            backup = _rel(base_root, backup_path)
        _atomic_write(target, payload)
        return {
            "ok": True,
            "path": _rel(base_root, target),
            "bytes": len(payload.encode("utf-8")),
            "created": not existed,
            "backup": backup,
            "verification": verification,
            "error": "",
            "note": "",
        }
    except Exception as exc:  # noqa: BLE001
        return _fail(exc, verification=verification, backup=backup)


def _diff_preview(old_text: str, new_text: str, *, max_lines: int = 3) -> list[str]:
    """真实变化的行（difflib 对齐），最多 max_lines 条，单行 ≤160 字符。"""
    old_lines = old_text.splitlines()
    new_lines = new_text.splitlines()
    matcher = difflib.SequenceMatcher(a=old_lines, b=new_lines, autojunk=False)
    preview: list[str] = []
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            continue
        for line in old_lines[i1:i2]:
            if len(preview) >= max_lines:
                return preview
            preview.append("-" + line[:159])  # 契约：单行 ≤160 字符（含 +/- 前缀）
        for line in new_lines[j1:j2]:
            if len(preview) >= max_lines:
                return preview
            preview.append("+" + line[:159])
    return preview


def _normalize_newlines(text: str) -> str:
    """把任意换行统一成 CRLF（用于 CRLF 文件里的锚点二次匹配）。"""
    return text.replace("\r\n", "\n").replace("\n", "\r\n")


def patch_file(
    root: str | Path,
    path: Any,
    anchor: str,
    replacement: str,
    *,
    occurrence: int = 0,
    verify: bool = True,
) -> dict[str, Any]:
    """精确锚点替换：anchor 必须唯一命中，否则 ``ok=False``。

    - 0 次命中 → ``note="not-found"``；>1 次且 ``occurrence=0`` → ``note="ambiguous"``（**不改文件**）；
    - ``occurrence`` 为 1-based，指定第几处命中；
    - 改完先 verify（.py 走 py_compile），失败**不落盘**并保持原文件不变；
    - CRLF 文件里 anchor 若用 ``\\n`` 写，会自动按 CRLF 再匹配一次；
    - 覆盖前备份到 ``<root>/.dah_backups/<YYYYMMDD-HHMMSS>-<name>``。
    """
    verification = {"kind": "", "ok": False, "error": "not-run"}
    try:
        if not anchor:
            return {"ok": False, "error": "empty-anchor", "occurrences": 0, "applied": 0,
                    "diff_preview": [], "backup": "", "verification": verification}
        base_root = resolve_in_root(root, ".", must_exist=True)
        target = resolve_in_root(base_root, path, must_exist=True)
        if target.is_dir():
            return {"ok": False, "error": "is-a-directory", "path": _rel(base_root, target),
                    "occurrences": 0, "applied": 0, "diff_preview": [], "backup": "",
                    "verification": verification}
        original = target.read_bytes().decode("utf-8")
        rel = _rel(base_root, target)

        effective_anchor = anchor
        effective_replacement = replacement
        occurrences = original.count(anchor)
        if occurrences == 0 and "\r\n" in original and "\r\n" not in anchor:
            crlf_anchor = _normalize_newlines(anchor)
            crlf_count = original.count(crlf_anchor)
            if crlf_count:
                effective_anchor = crlf_anchor
                effective_replacement = _normalize_newlines(replacement)
                occurrences = crlf_count

        if occurrences == 0:
            return {"ok": False, "error": "anchor-not-found", "path": rel, "occurrences": 0,
                    "applied": 0, "diff_preview": [], "backup": "", "verification": verification,
                    "note": "not-found"}
        index = int(occurrence)
        if index < 0:
            return {"ok": False, "error": "bad-occurrence", "path": rel, "occurrences": occurrences,
                    "applied": 0, "diff_preview": [], "backup": "", "verification": verification}
        if occurrences > 1 and index == 0:
            return {"ok": False, "error": "anchor-ambiguous", "path": rel, "occurrences": occurrences,
                    "applied": 0, "diff_preview": [], "backup": "", "verification": verification,
                    "note": "ambiguous"}
        if index == 0:
            index = 1
        if index > occurrences:
            return {"ok": False, "error": f"occurrence-out-of-range: {index}/{occurrences}", "path": rel,
                    "occurrences": occurrences, "applied": 0, "diff_preview": [], "backup": "",
                    "verification": verification}

        position = -1
        cursor = 0
        for _ in range(index):
            position = original.find(effective_anchor, cursor)
            if position < 0:
                break
            cursor = position + len(effective_anchor)
        if position < 0:
            return {"ok": False, "error": "anchor-not-found", "path": rel, "occurrences": occurrences,
                    "applied": 0, "diff_preview": [], "backup": "", "verification": verification}

        candidate = original[:position] + effective_replacement + original[position + len(effective_anchor):]
        if verify:
            verification = _verify_content(target.name, candidate)
            if not verification["ok"]:
                return {"ok": False, "error": f"verify-failed: {verification['error']}", "path": rel,
                        "occurrences": occurrences, "applied": 0, "diff_preview": [],
                        "backup": "", "verification": verification, "note": "未写盘，原文件未改"}

        backup_path = _backup_path(base_root, target)
        backup_path.write_bytes(target.read_bytes())
        _atomic_write(target, candidate)
        return {
            "ok": True,
            "path": rel,
            "occurrences": occurrences,
            "applied": 1,
            "diff_preview": _diff_preview(original, candidate),
            "backup": _rel(base_root, backup_path),
            "verification": verification,
            "error": "",
            "note": "",
        }
    except Exception as exc:  # noqa: BLE001
        return _fail(exc, occurrences=0, applied=0, diff_preview=[], backup="", verification=verification)


# ---------------------------------------------------------------------------
# 子进程
# ---------------------------------------------------------------------------


def _decode(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


def _parse_junit_counts(path: Path) -> dict[str, Any]:
    """从 pytest 的 ``--junit-xml`` 产物里读计数（与 verbosity 无关，最可靠）。

    为什么需要（真实踩坑，第 20 轮）：`run_tests` 自己加了 ``-q``，而**项目 pyproject 里
    往往也有 ``addopts = "-q"``** → 实际是 ``-qq``，pytest **不打印摘要行**，于是文本解析
    拿到 ``passed=None``。后果是"测试明明全过，工具却说不出过了几个"，而且 exit=0 时还会
    在结论里写"跑测试通过（passed=None）"——既没数又像成功。

    XML 是 pytest 自己写的结构化结果，不受 ``-q``/``-qq``/``-v`` 影响。
    """
    try:
        import xml.etree.ElementTree as ET

        root = ET.parse(path).getroot()
    except Exception:  # noqa: BLE001 - XML 缺失/损坏就退回文本解析
        return {"passed": None, "failed": None, "errors": None, "skipped": None, "note": ""}
    if root.tag != "testsuite":
        find = root.find("testsuite")
        if find is None:
            return {"passed": None, "failed": None, "errors": None, "skipped": None, "note": ""}
        root = find
    try:
        tests = int(root.get("tests") or 0)
        failures = int(root.get("failures") or 0)
        errors = int(root.get("errors") or 0)
        skipped = int(root.get("skipped") or 0)
    except (TypeError, ValueError):
        return {"passed": None, "failed": None, "errors": None, "skipped": None, "note": ""}
    passed = max(0, tests - failures - errors - skipped)
    return {"passed": passed, "failed": failures, "errors": errors, "skipped": skipped, "note": ""}


def _parse_pytest_counts(output: str) -> dict[str, Any]:
    """解析 pytest 尾部摘要（``1 passed`` / ``2 failed, 1 passed`` / ``3 errors``）。"""
    found: dict[str, int] = {}
    for match in re.finditer(r"(\d+)\s+(passed|failed|failures|error|errors|skipped)", output):
        key = match.group(2).lower()
        if key == "failures":
            key = "failed"
        if key == "errors":
            key = "error"
        found[key] = int(match.group(1))
    if "no tests ran" in output or "no test ran" in output:
        return {"passed": 0, "failed": 0, "errors": 0, "note": "no-tests-collected"}
    if not found:
        return {"passed": None, "failed": None, "errors": None, "note": "pytest 摘要解析不到（输出格式异常）"}
    return {
        "passed": found.get("passed", 0),
        "failed": found.get("failed", 0),
        "errors": found.get("error", 0),
        "note": "",
    }


#: pytest 短摘要里的失败行：``FAILED tests/test_x.py::test_y - AssertionError: ...``
_PYTEST_FAILED = re.compile(r"^(?P<kind>FAILED|ERROR)\s+(?P<nodeid>\S+)(?:\s+-\s+(?P<msg>.*))?$", re.M)
#: ``--tb=line`` 的位置行：``<local-path>\tests\test_x.py:12: AssertionError: assert 1 == 2``
_PYTEST_AT_LINE = re.compile(r"^(?P<file>[A-Za-z]:[\\/][^:\n]+?|[^:\n]+?\.[A-Za-z0-9]+):(?P<line>\d+):\s*(?P<msg>.*)$", re.M)


def _parse_pytest_failures(output: str) -> list[dict[str, Any]]:
    """从 pytest 输出里抽**结构化失败**：nodeid / 错误类型 / 消息 / 文件 / 行号。

    为什么要这么干：只给 "3 failed" 等于让人瞎猜。模型需要的是
    「哪个测试挂了 → 挂在哪个文件第几行 → 断言差多少」这三件事，
    有了它们才能直接去 ``code(patch)`` 改对地方。
    """
    if not output:
        return []
    # 先建"文件 → [(行号, 消息)]"，再按 nodeid 的文件部分匹配
    by_file: dict[str, list[tuple[int, str]]] = {}
    for match in _PYTEST_AT_LINE.finditer(output):
        raw = match.group("file").replace("\\", "/").strip()
        name = raw.rsplit("/", 1)[-1]
        by_file.setdefault(name, []).append((int(match.group("line")), match.group("msg").strip()))
    failures: list[dict[str, Any]] = []
    for match in _PYTEST_FAILED.finditer(output):
        nodeid = match.group("nodeid").strip()
        message = (match.group("msg") or "").strip()
        file_part = nodeid.split("::", 1)[0].replace("\\", "/")
        name = file_part.rsplit("/", 1)[-1]
        line = 0
        extra = ""
        for candidate_line, candidate_msg in by_file.get(name, []):
            line = candidate_line
            extra = candidate_msg
            break
        if not message:
            message = extra
        error_type = ""
        head = message.split(":", 1)[0].strip()
        if head and re.fullmatch(r"[A-Za-z_][\w.]*", head):
            error_type = head
        failures.append({
            "kind": match.group("kind").lower(),
            "nodeid": nodeid,
            "file": file_part,
            "line": line,
            "error_type": error_type,
            "message": message[:300],
        })
    return failures


def run_tests(
    root: str | Path,
    *,
    target: str | Sequence[str] = "tests",
    timeout: int = DEFAULT_TIMEOUT,
    extra_args: Sequence[str] | None = None,
    tb: str = "short",
) -> dict[str, Any]:
    """用 ``paths.find_python() -m pytest <target...> -q --no-header -p no:cacheprovider`` 真跑测试。

    `target` 可以是**单个**路径/节点（`"tests/test_a.py::test_x"`），也可以是**列表**
    （`["tests/test_a.py", "tests/test_b.py"]` → 每个都是独立的 pytest 位置参数）。
    列表存在的理由：模型经常只想跑「刚才改过的那几个文件」，传列表比全量快一个数量级
    （本仓全量 ≈4 分钟，两个文件 ≈3 秒）。

    返回 ``{"ok","cmd","exit_code","passed","failed","errors","duration_ms","tail","failures","traces","note"}``；
    ``failures`` 是**结构化失败列表**（nodeid/错误类型/消息/文件/行号），``traces`` 是**紧凑帧**
    （出错文件:行 + 函数 + 源码行）——修 bug 时这才是能用的东西，只给计数等于让人瞎猜。
    ``tb`` 默认 ``short``：实测同一失败 ``tb=line`` 128 tokens、``tb=short`` 157 tokens
    （**只多 29 tokens**），却多出「出错行 + 源码」，这笔非常划算。
    超时 kill 并 ``ok=False, note="timeout"``；解析不到计数时 ``passed=None``。
    """
    cmd: list[str] = []
    started = time.monotonic()
    targets = [target] if isinstance(target, str) else list(target or [])
    targets = [str(item) for item in targets if str(item).strip()] or ["tests"]
    try:
        base = resolve_in_root(root, ".", must_exist=True)
        # 契约：所有路径先 resolve_in_root 校验。pytest target 允许 "path::nodeid"，
        # 只校验 "::" 前的路径部分；"." / 空串表示当前目录。
        for item in targets:
            target_path = str(item).split("::", 1)[0].strip()
            if target_path not in ("", "."):
                resolve_in_root(base, target_path, must_exist=True)
        python = paths.find_python()
        if not Path(python).is_file():
            return {"ok": False, "cmd": [], "exit_code": None, "passed": None, "failed": None,
                    "errors": None, "duration_ms": 0, "tail": "", "failures": [],
                    "note": "not-found: python"}
        cmd = [python, "-m", "pytest", *targets, "-q", "--no-header", "-p", "no:cacheprovider"]
        if tb:
            cmd.append(f"--tb={tb}")
        if extra_args:
            cmd.extend(str(item) for item in extra_args)
        # --junit-xml 是计数的**主来源**：项目 addopts 里常带 -q，加上我们的 -q 就是 -qq，
        # pytest 会连摘要行都不打印（实测：全过但 passed=None）。XML 不受 verbosity 影响。
        junit_path: Path | None = None
        try:
            import tempfile

            handle, name = tempfile.mkstemp(prefix="dah-pytest-", suffix=".xml")
            os.close(handle)
            junit_path = Path(name)
            cmd.append(f"--junit-xml={junit_path}")
        except OSError:
            junit_path = None
        limit = int(timeout) if timeout and int(timeout) > 0 else DEFAULT_TIMEOUT
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(base),
                shell=False,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=limit,
            )
        finally:
            pass
        duration = int((time.monotonic() - started) * 1000)
        output = (proc.stdout or "") + "\n" + (proc.stderr or "")
        counts = _parse_junit_counts(junit_path) if junit_path else {"passed": None, "failed": None,
                                                                     "errors": None, "skipped": None, "note": ""}
        counts_source = "junit-xml" if counts.get("passed") is not None else ""
        if counts.get("passed") is None:
            counts = _parse_pytest_counts(output)
            counts_source = "text" if counts.get("passed") is not None else ""
            if counts.get("passed") is None and counts.get("note") != "no-tests-collected":
                # 文本也解析不到 → 至少把「为什么数不出来」说清楚，别让调用方以为测试没跑
                counts["note"] = counts.get("note") or "摘要与 junit-xml 都没解析到计数"
        if junit_path is not None:
            try:
                junit_path.unlink()
            except OSError:
                pass
        failures = _parse_pytest_failures(output)
        # 修 bug 闭环：`--tb=short` 的尾部是紧凑帧（`calc.py:8: in average`），
        # 跟标准 traceback 格式**不一样**，必须用专用解析器；`--tb=long` 才是标准格式。
        traces: list[dict[str, Any]] = []
        if tb in ("short", "long", "auto") and failures:
            try:
                from . import codetrace

                if tb == "long":
                    for block in re.split(r"_{5,}\s", output):
                        if "Traceback (most recent call last)" not in block:
                            continue
                        parsed = codetrace.parse_traceback(block, base)
                        if parsed.get("ok") and parsed.get("frames"):
                            traces.append({"exception": parsed.get("exception"),
                                           "innermost": parsed.get("innermost_project"),
                                           "frames": parsed.get("frames")[-4:]})
                else:
                    traces = [
                        {"test": item.get("test"), "exception": item.get("exception"),
                         "innermost": item.get("innermost_project"),
                         "frames": (item.get("frames") or [])[-4:]}
                        for item in codetrace.parse_pytest_short(output, base)
                    ]
            except Exception:  # noqa: BLE001 - 解析失败不能影响测试结果本身
                traces = []
        return {
            "ok": proc.returncode == 0,
            "cmd": cmd,
            "exit_code": proc.returncode,
            "passed": counts["passed"],
            "failed": counts["failed"],
            "errors": counts["errors"],
            "skipped": counts.get("skipped"),
            "counts_source": counts_source,
            "duration_ms": duration,
            "tail": output[-_TAIL_CHARS:],
            "failures": failures,
            "traces": traces[:6],
            "note": counts["note"],
        }
    except subprocess.TimeoutExpired as exc:
        duration = int((time.monotonic() - started) * 1000)
        return {"ok": False, "cmd": cmd, "exit_code": None, "passed": None, "failed": None,
                "errors": None, "duration_ms": duration, "failures": [],
                "tail": _decode(exc.stdout)[-_TAIL_CHARS:], "note": "timeout"}
    except FileNotFoundError as exc:
        return {"ok": False, "cmd": cmd, "exit_code": None, "passed": None, "failed": None,
                "errors": None, "duration_ms": 0, "tail": "", "failures": [],
                "note": f"not-found: {exc}"}
    except ValueError as exc:
        note = "not-found" if "not-found" in str(exc) else "escapes-root"
        return {"ok": False, "cmd": cmd, "exit_code": None, "passed": None, "failed": None,
                "errors": None, "duration_ms": 0, "tail": "", "failures": [],
                "note": note, "error": str(exc)}
    except Exception as exc:  # noqa: BLE001
        return _fail(exc, cmd=cmd)


def _script_command(python: str, target: Path, args: Sequence[str] | None) -> list[str] | None:
    """按扩展名选启动命令；不支持的类型返回 None。"""
    suffix = target.suffix.lower()
    if suffix == ".py":
        cmd = [python, str(target)]
    elif suffix in {".bat", ".cmd"}:
        cmd = ["cmd", "/c", str(target)]
    elif suffix == ".ps1":
        cmd = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(target)]
    else:
        return None
    if args:
        cmd.extend(str(item) for item in args)
    return cmd


def run_script(
    root: str | Path,
    path: Any,
    *,
    args: Sequence[str] | None = None,
    timeout: int = 60,
) -> dict[str, Any]:
    """跑一个脚本（.py → ``find_python()``；.bat/.cmd → ``cmd /c``；.ps1 → ``powershell -File``）。

    返回 ``{"ok","cmd","exit_code","stdout_tail","stderr_tail","duration_ms","truncated","note"}``；
    ``shell=False``，输出各留最后 2000 字符；超时 kill → ``note="timeout"``；文件/解释器缺失 → ``note="not-found"``。
    """
    cmd: list[str] = []
    started = time.monotonic()
    try:
        base = resolve_in_root(root, ".", must_exist=True)
        target = resolve_in_root(base, path, must_exist=True)
        if not target.is_file():
            return {"ok": False, "cmd": [], "exit_code": None, "stdout_tail": "", "stderr_tail": "",
                    "duration_ms": 0, "truncated": False, "note": "not-found: script"}
        python = paths.find_python()
        if not Path(python).is_file():
            return {"ok": False, "cmd": [], "exit_code": None, "stdout_tail": "", "stderr_tail": "",
                    "duration_ms": 0, "truncated": False, "note": "not-found: python"}
        chosen = _script_command(python, target, args)
        if chosen is None:
            return {"ok": False, "cmd": [], "exit_code": None, "stdout_tail": "", "stderr_tail": "",
                    "duration_ms": 0, "truncated": False,
                    "note": f"not-found: unsupported-script ({target.suffix or 'no-suffix'})"}
        cmd = chosen
        limit = int(timeout) if timeout and int(timeout) > 0 else 60
        proc = subprocess.run(
            cmd,
            cwd=str(base),
            shell=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=limit,
        )
        duration = int((time.monotonic() - started) * 1000)
        stdout = proc.stdout or ""
        stderr = proc.stderr or ""
        return {
            "ok": proc.returncode == 0,
            "cmd": cmd,
            "exit_code": proc.returncode,
            "stdout_tail": stdout[-_TAIL_CHARS:],
            "stderr_tail": stderr[-_TAIL_CHARS:],
            "duration_ms": duration,
            "truncated": len(stdout) > _TAIL_CHARS or len(stderr) > _TAIL_CHARS,
            "note": "" if proc.returncode == 0 else f"non-zero-exit: {proc.returncode}",
        }
    except subprocess.TimeoutExpired as exc:
        duration = int((time.monotonic() - started) * 1000)
        stdout = _decode(exc.stdout)
        stderr = _decode(exc.stderr)
        return {"ok": False, "cmd": cmd, "exit_code": None, "stdout_tail": stdout[-_TAIL_CHARS:],
                "stderr_tail": stderr[-_TAIL_CHARS:], "duration_ms": duration,
                "truncated": len(stdout) > _TAIL_CHARS or len(stderr) > _TAIL_CHARS,
                "note": "timeout"}
    except FileNotFoundError as exc:
        return {"ok": False, "cmd": cmd, "exit_code": None, "stdout_tail": "", "stderr_tail": "",
                "duration_ms": 0, "truncated": False, "note": f"not-found: {exc}"}
    except Exception as exc:  # noqa: BLE001
        return _fail(exc, cmd=cmd)


# ---------------------------------------------------------------------------
# unified diff 应用（apply_diff）
# ---------------------------------------------------------------------------

#: hunk 头：``@@ -l,s +l,s @@``；省略 ``,s`` 时长度按 1 处理（标准约定）。
_HUNK_HEADER = re.compile(
    r"^@@\s+-(?P<old_start>\d+)(?:,(?P<old_count>\d+))?\s+"
    r"\+(?P<new_start>\d+)(?:,(?P<new_count>\d+))?\s+@@(?P<section>.*)$"
)

#: 同目录备份后缀（契约要求 ``*.bak-dah``，与 .dah_backups/ 那套并存）。
_BAK_SUFFIX = ".bak-dah"

#: 源码解码顺序：UTF-8 优先，其次 GBK（Windows 上常见）。
_DIFF_ENCODINGS = ("utf-8", "gbk")


def _diff_path_token(raw: str) -> tuple[str, bool]:
    """diff 头里的路径 token → (相对路径, 是否 /dev/null)。

    兼容 ``a/`` ``b/`` 前缀、制表符后的时间戳、整行加引号的写法。
    """
    token = raw.split("\t", 1)[0].strip()
    if len(token) >= 2 and token[0] == '"' and token[-1] == '"':
        token = token[1:-1].strip()
    if token.lower() in ("/dev/null", "nul"):
        return "", True
    if token.startswith(("a/", "b/")):
        token = token[2:]
    return token, False


def _normalize_diff_rel(rel: str) -> tuple[str, str]:
    """相对路径规范化 → (规范路径, 问题描述)；有问题时路径为空串。

    拒绝：空路径、含 NUL、绝对路径（``/x`` 或 ``C:...``）、``..`` 越出工作区。
    """
    if not rel:
        return "", "empty-path"
    if "\x00" in rel:
        return "", "nul-byte-in-path"
    text = rel.replace("\\", "/")
    if text.startswith("/") or re.match(r"^[A-Za-z]:", text):
        return "", f"absolute-path: {rel}"
    parts: list[str] = []
    for part in text.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            if not parts:
                return "", f"path-escapes-root: {rel}"
            parts.pop()
            continue
        parts.append(part)
    if not parts:
        return "", f"empty-path: {rel}"
    return "/".join(parts), ""


def _split_lines(text: str) -> list[str]:
    """文本 → 行列表（兼容 CRLF；结尾换行不算空行）。"""
    normalized = text.replace("\r\n", "\n")
    if not normalized:
        return []
    parts = normalized.split("\n")
    if parts and parts[-1] == "":
        parts.pop()
    return parts


def _block_matches(lines: Sequence[str], start: int, block: Sequence[str]) -> bool:
    """file 里 start 处是否与 hunk 的 context+removed 行逐行一致（容忍行尾空白）。"""
    for offset, wanted in enumerate(block):
        if lines[start + offset].rstrip() != wanted.rstrip():
            return False
    return True


def _locate_block(
    lines: Sequence[str],
    expected: int,
    block: Sequence[str],
    allow_offset: int,
) -> int | None:
    """在期望行号附近 ±allow_offset 内找匹配块；找不到返回 None。

    期望位置优先（distance=0 只看原地），然后 1、2、… 向两侧扩张，保证确定性。
    """
    if not block:
        return max(0, min(int(expected), len(lines)))
    need = len(block)
    last = len(lines) - need
    if last < 0:
        return None
    start = max(0, min(int(expected), last))
    for distance in range(0, allow_offset + 1):
        candidates = (start,) if distance == 0 else (start - distance, start + distance)
        for position in candidates:
            if 0 <= position <= last and _block_matches(lines, position, block):
                return position
    return None


def _splice_hunk(lines: Sequence[str], body: Sequence[tuple[str, str]], position: int) -> list[str]:
    """把 hunk 拼进行列表：context 用文件原有行（保留其真实空白），'-' 丢弃，'+' 插入。"""
    out = list(lines[:position])
    cursor = position
    for tag, text in body:
        if tag == " ":
            out.append(lines[cursor])
            cursor += 1
        elif tag == "-":
            cursor += 1
        else:
            out.append(text)
    out.extend(lines[cursor:])
    return out


def _backup_for(target: Path) -> Path:
    """同目录备份路径 ``<name>.bak-dah``；已存在则加序号，不覆盖旧备份。"""
    candidate = target.with_name(target.name + _BAK_SUFFIX)
    counter = 1
    while candidate.exists():
        candidate = target.with_name(f"{target.name}{_BAK_SUFFIX}.{counter}")
        counter += 1
    return candidate


def _atomic_write_bytes(target: Path, data: bytes) -> None:
    """同目录 .tmp + os.replace 原子写（字节级，避免 Windows 换行改写）。"""
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    try:
        tmp.write_bytes(data)
        os.replace(tmp, target)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def _py_compile_error(path: Path) -> str:
    """py_compile 校验语法；通过返回空串，失败返回异常摘要。"""
    try:
        with tempfile.TemporaryDirectory(prefix="dah-diff-") as tmp:
            py_compile.compile(str(path), cfile=str(Path(tmp) / "check.pyc"), doraise=True)
        return ""
    except Exception as exc:  # noqa: BLE001 - 任何编译失败都要变成回滚理由
        return f"{type(exc).__name__}: {exc}"


def _decode_source(data: bytes) -> tuple[str, str, str]:
    """字节 → (文本, 编码, 错误)；UTF-8/GBK 都解不开就报错（不硬按替换字符改文件）。"""
    for encoding in _DIFF_ENCODINGS:
        try:
            return data.decode(encoding), encoding, ""
        except UnicodeDecodeError:
            continue
    return "", "", "decode-failed（utf-8/gbk 都解不开）"


def _parse_unified_diff(diff_text: str) -> tuple[list[dict[str, Any]], list[str]]:
    """解析 unified diff → (文件段列表, 错误列表)。

    文件段：``{"path","old_path","new_path","created","deleted","hunks","header_line"}``；
    hunk：``{"old_start","old_count","new_start","new_count","body","no_newline"}``，
    ``body`` 是 ``[(" ","-","+") , 内容]`` 的有序列表。
    """
    text = diff_text.replace("\r\n", "\n").replace("\r", "\n")
    lines = text.split("\n")
    total = len(lines)
    entries: list[dict[str, Any]] = []
    errors: list[str] = []
    current: dict[str, Any] | None = None
    index = 0
    while index < total:
        line = lines[index]
        if line.startswith("--- "):
            probe = index + 1
            while probe < total and not lines[probe].startswith("+++ ") and not lines[probe].startswith("--- "):
                probe += 1
            if probe >= total or not lines[probe].startswith("+++ "):
                errors.append(f"diff 第 {index + 1} 行：'---' 之后缺少 '+++' 行，跳过该段")
                index = probe if probe > index else index + 1
                current = None
                continue
            old_path, old_null = _diff_path_token(line[4:])
            new_path, new_null = _diff_path_token(lines[probe][4:])
            if old_null and new_null:
                errors.append(f"diff 第 {index + 1} 行：两侧都是 /dev/null，跳过该段")
                current = None
                index = probe + 1
                continue
            current = {
                "path": old_path if new_null else new_path,
                "old_path": old_path,
                "new_path": new_path,
                "created": old_null,
                "deleted": new_null,
                "hunks": [],
                "header_line": index + 1,
            }
            entries.append(current)
            index = probe + 1
            continue
        if line.startswith("@@"):
            header_index = index
            match = _HUNK_HEADER.match(line)
            if not match:
                errors.append(f"diff 第 {header_index + 1} 行：hunk 头无法识别：{line[:80]}")
                index += 1
                continue
            if current is None:
                errors.append(f"diff 第 {header_index + 1} 行：hunk 出现在 '---/+++' 之前，跳过")
                index += 1
                continue
            old_count = int(match.group("old_count")) if match.group("old_count") is not None else 1
            new_count = int(match.group("new_count")) if match.group("new_count") is not None else 1
            body: list[tuple[str, str]] = []
            no_newline = False
            old_used = 0
            new_used = 0
            index += 1
            while index < total and (old_used < old_count or new_used < new_count):
                raw = lines[index]
                if raw.startswith("\\"):
                    if body and body[-1][0] in ("+", " "):
                        no_newline = True
                    index += 1
                    continue
                if raw == "":
                    tag, content = " ", ""
                else:
                    tag, content = raw[:1], raw[1:]
                if tag == " ":
                    body.append((" ", content))
                    old_used += 1
                    new_used += 1
                elif tag == "-":
                    body.append(("-", content))
                    old_used += 1
                elif tag == "+":
                    body.append(("+", content))
                    new_used += 1
                else:
                    break
                index += 1
            if old_used < old_count or new_used < new_count:
                errors.append(
                    f"diff 第 {header_index + 1} 行：hunk 行数不足"
                    f"（声明 -{old_count}/+{new_count}，实际 -{old_used}/+{new_used}）"
                )
            current["hunks"].append({
                "old_start": int(match.group("old_start")),
                "old_count": old_count,
                "new_start": int(match.group("new_start")),
                "new_count": new_count,
                "body": body,
                "no_newline": no_newline,
                "section": match.group("section").strip(),
                "header_line": header_index + 1,
            })
            continue
        index += 1

    for entry in entries:
        if not entry["hunks"]:
            errors.append(f"diff 第 {entry['header_line']} 行：{entry['path']} 没有 hunk，跳过该文件段")
    kept = [entry for entry in entries if entry["hunks"]]
    if not kept and not errors:
        errors.append("no-file-header: 没有找到 '--- ' / '+++ ' 文件头")
    return kept, errors


def _plan_file_patch(
    base: Path,
    entry: dict[str, Any],
    *,
    offset_cap: int,
    create_new: bool,
) -> tuple[dict[str, Any], dict[str, Any] | None, list[str]]:
    """把一个文件段算成新内容（不落盘）→ (报告条目, 写入计划, 错误列表)。

    任一 hunk 匹配失败都不返回写入计划，保证「整个 hunk 失败就不写任何文件」。
    """
    raw_rel = str(entry.get("path") or "")
    rel, problem = _normalize_diff_rel(raw_rel)
    item: dict[str, Any] = {"path": rel or raw_rel, "hunks_applied": 0, "hunks_failed": 0, "backup": ""}
    hunks: list[dict[str, Any]] = list(entry.get("hunks") or [])
    if problem:
        item["hunks_failed"] = len(hunks)
        return item, None, [f"{raw_rel}: {problem}"]
    try:
        target = resolve_in_root(base, rel, must_exist=False)
    except ValueError as exc:
        item["hunks_failed"] = len(hunks)
        return item, None, [f"{rel}: {exc}"]
    if entry.get("deleted"):
        item["hunks_failed"] = len(hunks)
        return item, None, [f"{rel}: deletion-not-supported（不支持删除文件的 diff）"]

    original: bytes | None
    if entry.get("created"):
        if not create_new:
            item["hunks_failed"] = len(hunks)
            return item, None, [f"{rel}: create-disabled（新建文件需显式 create_new=True）"]
        if target.exists():
            item["hunks_failed"] = len(hunks)
            return item, None, [f"{rel}: create-target-exists（目标已存在，拒绝当新文件创建）"]
        original = None
        text = ""
        encoding = "utf-8"
        eol = "\n"
        had_trailing = True
    else:
        if not target.is_file():
            item["hunks_failed"] = len(hunks)
            return item, None, [f"{rel}: not-found"]
        original = target.read_bytes()
        if b"\x00" in original:
            item["hunks_failed"] = len(hunks)
            return item, None, [f"{rel}: binary-file（含 NUL，拒绝应用 diff）"]
        text, encoding, decode_error = _decode_source(original)
        if decode_error:
            item["hunks_failed"] = len(hunks)
            return item, None, [f"{rel}: {decode_error}"]
        eol = "\r\n" if "\r\n" in text else "\n"
        had_trailing = text.endswith("\n")

    lines = _split_lines(text)
    errors: list[str] = []
    delta = 0
    no_trailing = False
    for number, hunk in enumerate(hunks, start=1):
        block = [content for tag, content in hunk["body"] if tag in (" ", "-")]
        expected = int(hunk["old_start"]) - 1 + delta
        position = _locate_block(lines, expected, block, offset_cap)
        if position is None:
            errors.append(
                f"{rel}: hunk #{number}（@@ -{hunk['old_start']},{hunk['old_count']} "
                f"+{hunk['new_start']},{hunk['new_count']} @@）上下文不匹配，已放弃本次全部写入"
            )
            item["hunks_failed"] += len(hunks) - number + 1
            return item, None, errors
        before = len(lines)
        lines = _splice_hunk(lines, hunk["body"], position)
        delta += len(lines) - before
        item["hunks_applied"] += 1
        if hunk.get("no_newline"):
            no_trailing = True

    new_text = eol.join(lines)
    if lines and (had_trailing or entry.get("created")) and not no_trailing:
        new_text += eol
    try:
        new_bytes = new_text.encode(encoding)
    except UnicodeEncodeError as exc:
        item["hunks_failed"] += len(hunks)
        return item, None, [f"{rel}: encode-failed（无法按 {encoding} 写回）: {exc}"]
    plan = {
        "target": target,
        "rel": rel,
        "original": original,
        "new_bytes": new_bytes,
        "is_python": target.suffix.lower() == ".py",
        "item": item,
    }
    return item, plan, errors


def _rollback(written: Sequence[tuple[Path, bytes | None]]) -> list[str]:
    """把已写文件恢复原状（新建的删掉）；返回回滚失败说明。"""
    problems: list[str] = []
    for target, original in reversed(list(written)):
        try:
            if original is None:
                if target.exists():
                    target.unlink()
            else:
                _atomic_write_bytes(target, original)
        except OSError as exc:
            problems.append(f"rollback-failed: {target.name}: {type(exc).__name__}: {exc}")
    return problems


def apply_diff(
    root: str | Path,
    diff_text: str,
    *,
    dry_run: bool = False,
    allow_offset: int = 200,
    create_new: bool = False,
) -> dict[str, Any]:
    """应用标准 unified diff（多文件 / 每文件多 hunk / 模糊行偏移）。

    返回 ``{"ok","files":[{"path","hunks_applied","hunks_failed","backup"}],"errors","dry_run"}``。

    - hunk 的 context + removed 行必须与文件逐行一致（**只容忍行尾空白差异**）；
    - 优先在期望行号处对齐，找不到就在 ±``allow_offset`` 行内向上/下搜索；
    - 任一 hunk 匹配失败 → 整个操作失败，**任何文件都不写**；
    - 多 hunk 顺序应用并累计行号漂移（``delta``）；
    - ``dry_run=True`` 只算不写（也不做语法校验、不产生备份）；
    - 落盘前备份到同目录 ``<name>.bak-dah``；写后对 ``.py`` 跑 ``py_compile``，
      失败自动回滚（新建文件则删除）并在 ``errors`` 里说明；
    - 拒绝绝对路径、``..`` 越出 root、含 NUL 的二进制文件；``create_new=False``
      （默认）时不接受 ``--- /dev/null`` 的新建段。

    诚实边界：只认 unified diff 的 ``---/+++/@@``；``diff --git`` 等前置元信息忽略，
    不支持重命名/复制/删除文件、二进制 patch、mode 变更、3-way merge；同一文件出现多个
    ``---/+++`` 段会被拒绝（两段会互相覆盖，静默应用等于丢改动）；也不做
    ``\\ No newline at end of file`` 的逐行精细处理（仅据此决定末行是否补换行）。
    """
    report: dict[str, Any] = {"ok": False, "files": [], "errors": [], "dry_run": bool(dry_run)}
    if not isinstance(diff_text, str) or not diff_text.strip():
        report["errors"].append("empty-diff: diff_text 为空")
        return report
    try:
        base = resolve_in_root(root, ".", must_exist=True)
    except Exception as exc:  # noqa: BLE001 - 公开层兜底
        report["errors"].append(f"{type(exc).__name__}: {exc}")
        return report
    offset_cap = 200
    try:
        offset_cap = max(0, int(allow_offset))
    except (TypeError, ValueError):
        offset_cap = 200  # 非法入参不抛异常，退回默认窗口

    written: list[tuple[Path, bytes | None]] = []
    try:
        entries, parse_errors = _parse_unified_diff(diff_text)
        report["errors"].extend(parse_errors)

        duplicates: list[str] = []
        seen: set[str] = set()
        for entry in entries:
            rel, _problem = _normalize_diff_rel(str(entry.get("path") or ""))
            if not rel:
                continue
            if rel in seen:
                duplicates.append(rel)
            seen.add(rel)
        if duplicates:
            report["errors"].append(
                "duplicate-file-section: 同一文件出现多个 '---/+++' 段（会互相覆盖），拒绝应用: "
                + "、".join(sorted(set(duplicates)))
            )
            return report

        planned: list[dict[str, Any]] = []
        for entry in entries:
            item, plan, file_errors = _plan_file_patch(
                base, entry, offset_cap=offset_cap, create_new=bool(create_new)
            )
            report["files"].append(item)
            report["errors"].extend(file_errors)
            if plan is not None:
                planned.append(plan)

        if not planned or report["errors"]:
            report["ok"] = False
            return report
        if dry_run:
            report["ok"] = True
            return report

        for plan in planned:
            target = plan["target"]
            try:
                original = plan["original"]
                if original is not None:
                    backup = _backup_for(target)
                    backup.write_bytes(original)
                    plan["item"]["backup"] = _rel(base, backup)
                _atomic_write_bytes(target, plan["new_bytes"])
            except OSError as exc:
                report["errors"].append(
                    f"write-failed: {plan['rel']}: {type(exc).__name__}: {exc}"
                )
                report["errors"].extend(_rollback(written))
                return report

            written.append((target, plan["original"]))
            if plan["is_python"]:
                compile_error = _py_compile_error(target)
                if compile_error:
                    report["errors"].append(f"verify-failed: {plan['rel']}: {compile_error}")
                    report["errors"].extend(_rollback(written))
                    return report

        report["ok"] = True
        return report
    except Exception as exc:  # noqa: BLE001 - 公开层兜底：绝不向调用方抛异常
        report["errors"].append(f"{type(exc).__name__}: {exc}")
        report["errors"].extend(_rollback(written))
        report["ok"] = False
        return report


# ---------------------------------------------------------------------------
# 静态检查（lint_check）
# ---------------------------------------------------------------------------

#: 外部 linter 探测顺序（装了就用，没装回退内置 AST）。
_LINT_BACKENDS = ("ruff", "flake8", "pyflakes")

#: ruff 的规则选择：E/F/W + bugbear(B) + flake8-builtins(A)，与内置检查项对齐。
_LINT_SELECT = "E,F,W,B,A"

#: 外部 linter 超时（秒）。
_LINT_TIMEOUT = 60

#: 行长阈值，以及 long_line 每文件最多报几条。
_LONG_LINE = 120
_MAX_LONG_LINES = 5

#: TODO / FIXME 标记。
_TODO_MARK = re.compile(r"#\s*(TODO|FIXME)\b")

#: ``路径:行[:列]: [代码] 消息``（ruff / flake8 / pyflakes 的输出都能吃）。
_LINT_LINE = re.compile(
    r"^(?P<file>.+?):(?P<line>\d+):(?:(?P<col>\d+):)?\s*"
    r"(?P<code>[A-Z]{1,4}\d{1,4})?\s*(?P<msg>.*)$"
)

#: 外部 linter 代码 → 本模块统一代码（保持一套词汇，跨 backend 可比）。
_LINT_CODE_MAP = {
    "F401": "unused_import",
    "F811": "unused_import",
    "E722": "bare_except",
    "B006": "mutable_default_arg",
    "B008": "mutable_default_arg",
    "A001": "shadowed_builtin",
    "A002": "shadowed_builtin",
    "A003": "shadowed_builtin",
    "E501": "long_line",
    "E999": "syntax_error",
}

#: 内置名集合（用于 shadowed_builtin；排除 __xxx__ 这类）。
_BUILTIN_NAMES = frozenset(name for name in dir(builtins) if not name.startswith("_"))

#: 散文类后缀只查括号配平（自然语言里单个引号是常态，不该报）。
_PROSE_SUFFIXES = {".md", ".rst", ".txt"}


def _finding(
    line: int,
    col: int,
    code: str,
    message: str,
    *,
    source: str = "ast",
    **extra: Any,
) -> dict[str, Any]:
    """统一告警条目（line/col 都是 1-based，未知用 0；source 标明谁报的）。"""
    item: dict[str, Any] = {
        "line": int(line),
        "col": int(col),
        "code": code,
        "message": message,
        "source": source,
    }
    item.update(extra)
    return item


def _finding_sort(item: dict[str, Any]) -> tuple[int, int, str]:
    return (int(item.get("line") or 0), int(item.get("col") or 0), str(item.get("code") or ""))


def _detect_backend() -> tuple[str, str]:
    """探测外部 linter → (backend 名, 可执行文件路径)；都没有返回 ("ast", "")。"""
    for name in _LINT_BACKENDS:
        found = shutil.which(name)
        if found:
            return name, found
    return "ast", ""


def _normalize_code(raw: str, message: str) -> str:
    """外部 linter 代码归一化；没映射到就原样保留（大写代码），实在没有给 "linter"。"""
    key = (raw or "").strip().upper()
    if key in _LINT_CODE_MAP:
        return _LINT_CODE_MAP[key]
    blob = (message or "").lower()
    if "syntaxerror" in blob or "invalid-syntax" in blob:
        return "syntax_error"
    if "bare except" in blob or "do not use bare" in blob:
        return "bare_except"
    if "mutable" in blob and "default" in blob:
        return "mutable_default_arg"
    if "imported but unused" in blob or "unused import" in blob:
        return "unused_import"
    if "shadow" in blob:
        return "shadowed_builtin"
    if "line too long" in blob:
        return "long_line"
    return key or "linter"


def _match_wanted_path(raw_path: str, wanted: Sequence[str], base: Path) -> str | None:
    """把 linter 报出的路径映射回调用方给的相对 key。"""
    text = raw_path.strip().replace("\\", "/")
    if text in wanted:
        return text
    candidate = Path(raw_path.strip())
    try:
        if not candidate.is_absolute():
            candidate = base / candidate
        rel = _rel(base, candidate.resolve())
        if rel in wanted:
            return rel
    except OSError:
        pass
    for key in wanted:
        if text.endswith("/" + key):
            return key
    return None


def _parse_linter_output(
    output: str,
    wanted: Sequence[str],
    base: Path,
    *,
    source: str,
) -> dict[str, list[dict[str, Any]]]:
    """解析 linter 文本输出 → {相对路径: [告警条目]}。"""
    parsed: dict[str, list[dict[str, Any]]] = {}
    for raw in output.splitlines():
        line = raw.strip()
        if not line or ":" not in line:
            continue
        match = _LINT_LINE.match(line)
        if not match:
            continue
        key = _match_wanted_path(match.group("file"), wanted, base)
        if key is None:
            continue
        raw_code = match.group("code") or ""
        message = (match.group("msg") or "").strip()
        code = _normalize_code(raw_code, message)
        label = f"[{raw_code}] {message}" if raw_code else message
        parsed.setdefault(key, []).append(
            _finding(
                int(match.group("line")),
                int(match.group("col") or 0),
                code,
                label[:300],
                source=source,
            )
        )
    return parsed


def _linter_arguments(backend: str, exe: str, targets: Sequence[Path]) -> list[str]:
    """拼外部 linter 命令行；``.bat/.cmd`` 需要 cmd 解释器。"""
    files = [str(path) for path in targets]
    if backend == "ruff":
        args = [exe, "check", "--select", _LINT_SELECT, "--output-format=concise", "--no-cache"]
    else:
        args = [exe]
    args.extend(files)
    if exe.lower().endswith((".bat", ".cmd")):
        args = ["cmd", "/c", *args]
    return args


def _run_linter(
    backend: str,
    exe: str,
    targets: dict[str, Path],
    base: Path,
) -> tuple[dict[str, list[dict[str, Any]]], str]:
    """跑外部 linter → ({相对路径: 告警}, 错误说明)。错误说明非空表示要回退 AST。"""
    rels = sorted(targets)
    cmd = _linter_arguments(backend, exe, [targets[rel] for rel in rels])
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(base),
            shell=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_LINT_TIMEOUT,
        )
    except Exception as exc:  # noqa: BLE001 - 起不来/参数不支持都算失败，交给上层回退 AST
        return {}, f"{type(exc).__name__}: {exc}"
    output = (proc.stdout or "") + "\n" + (proc.stderr or "")
    if proc.returncode not in (0, 1):
        return {}, f"exit={proc.returncode}: {output.strip()[:200]}"
    parsed = _parse_linter_output(output, rels, base, source=backend)
    return {rel: parsed.get(rel, []) for rel in rels}, ""


def _import_bindings(tree: ast.Module) -> list[tuple[str, int]]:
    """所有 import 绑定的名字（``import a.b`` → a；``as`` 用别名；跳过 ``__future__``）。"""
    bindings: list[tuple[str, int]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                bindings.append((alias.asname or alias.name.split(".")[0], int(node.lineno)))
        elif isinstance(node, ast.ImportFrom):
            if node.module == "__future__":
                # from __future__ import annotations 是编译器开关，不产生可用的运行时名
                continue
            for alias in node.names:
                if alias.name == "*":
                    continue
                bindings.append((alias.asname or alias.name, int(getattr(alias, "lineno", node.lineno))))
    return bindings


def _usage_names(tree: ast.Module) -> tuple[set[str], bool]:
    """源码里出现过的名字集合 + 是否存在 ``import *``（有则放弃 unused 判定）。"""
    names: set[str] = set()
    star = False
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            names.add(node.id)
        elif isinstance(node, ast.Attribute):
            names.add(node.attr)
        elif isinstance(node, ast.ImportFrom) and any(alias.name == "*" for alias in node.names):
            star = True
    for node in ast.walk(tree):
        targets = node.targets if isinstance(node, ast.Assign) else (
            [node.target] if isinstance(node, ast.AnnAssign) else []
        )
        for target in targets:
            if isinstance(target, ast.Name) and target.id == "__all__":
                for element in getattr(node.value, "elts", None) or []:
                    if isinstance(element, ast.Constant) and isinstance(element.value, str):
                        names.add(element.value)
    return names, star


def _argument_defaults(args: ast.arguments) -> list[tuple[ast.arg, ast.AST]]:
    """位置参数与仅关键字参数的 (参数, 默认值) 配对。"""
    pairs: list[tuple[ast.arg, ast.AST]] = []
    positional = list(args.posonlyargs) + list(args.args)
    if args.defaults:
        offset = len(positional) - len(args.defaults)
        for index, default in enumerate(args.defaults):
            position = offset + index
            if 0 <= position < len(positional):
                pairs.append((positional[position], default))
    for arg, default in zip(args.kwonlyargs, args.kw_defaults):
        if default is not None:
            pairs.append((arg, default))
    return pairs


def _is_mutable_default(node: ast.AST) -> bool:
    """默认值是否是 ``[]`` / ``{}`` / ``set()`` 这类可变对象。"""
    if isinstance(node, (ast.List, ast.Dict, ast.Set)):
        return True
    if isinstance(node, ast.Call) and not node.args and not node.keywords:
        func = node.func
        if isinstance(func, ast.Name) and func.id in {"list", "dict", "set"}:
            return True
    return False


def _marker_findings(raw: bytes, *, with_long_lines: bool) -> list[dict[str, Any]]:
    """行级扫描：TODO/FIXME 标记（始终报告）与超长行（仅内置模式）。

    外部 linter 默认不开 TODO 规则，所以 todo_fixme 在两种 backend 下都从源码行里扫；
    long_line 只在 backend="ast" 时报（E501 的阈值 88 与本模块的 120 不是一回事，
    混在一起会误导）。
    """
    text = raw.decode("utf-8", errors="replace")
    marks: list[dict[str, Any]] = []
    long_items: list[dict[str, Any]] = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        for match in _TODO_MARK.finditer(line):
            marks.append(_finding(lineno, match.start() + 1, "todo_fixme",
                                  f"{match.group(1)} 待办标记"))
        if with_long_lines and len(line) > _LONG_LINE:
            long_items.append(_finding(lineno, _LONG_LINE + 1, "long_line",
                                       f"行长 {len(line)} 超过 {_LONG_LINE}"))
    long_items.sort(key=_finding_sort)
    marks.extend(long_items[:_MAX_LONG_LINES])
    marks.sort(key=_finding_sort)
    return marks


def _read_source_bytes(target: Path) -> tuple[bytes, str]:
    """读源码字节 → (内容, 错误)；读不了不抛异常，交给上层记成 read-error。"""
    try:
        return target.read_bytes(), ""
    except OSError as exc:
        return b"", f"{type(exc).__name__}: {exc}"


def _ast_lint_file(target: Path, raw: bytes) -> list[dict[str, Any]]:
    """单文件内置检查（ast + 行扫描）；返回告警列表（不按 max_items 截断）。"""
    try:
        tree = ast.parse(raw, filename=str(target))
    except SyntaxError as exc:
        items = [_finding(
            int(exc.lineno or 0), int(exc.offset or 0), "syntax_error",
            f"{exc.msg}（{type(exc).__name__}）",
        )]
        items.extend(_marker_findings(raw, with_long_lines=True))
        items.sort(key=_finding_sort)
        return items
    except ValueError as exc:
        items = [_finding(0, 0, "syntax_error", f"无法解析：{exc}")]
        items.extend(_marker_findings(raw, with_long_lines=True))
        items.sort(key=_finding_sort)
        return items

    findings: list[dict[str, Any]] = []
    used, star = _usage_names(tree)
    if not star:
        reported: set[str] = set()
        for name, lineno in _import_bindings(tree):
            if name in reported or name in used:
                continue
            reported.add(name)
            findings.append(_finding(lineno, 0, "unused_import", f"导入的 {name} 在源码里没有任何使用"))

    for node in ast.walk(tree):
        if isinstance(node, ast.ExceptHandler) and node.type is None:
            findings.append(_finding(node.lineno, node.col_offset + 1, "bare_except",
                                     "except: 未指定异常类型"))
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for arg, default in _argument_defaults(node.args):
                if _is_mutable_default(default):
                    findings.append(_finding(
                        int(getattr(default, "lineno", node.lineno)),
                        int(getattr(default, "col_offset", 0)) + 1,
                        "mutable_default_arg",
                        f"参数 {arg.arg} 的默认值是可变的 {type(default).__name__}，多次调用会共享",
                    ))
            if node.name in _BUILTIN_NAMES:
                findings.append(_finding(node.lineno, node.col_offset + 1, "shadowed_builtin",
                                         f"函数名 {node.name} 覆盖了内置名"))
        elif isinstance(node, ast.ClassDef):
            if node.name in _BUILTIN_NAMES:
                findings.append(_finding(node.lineno, node.col_offset + 1, "shadowed_builtin",
                                         f"类名 {node.name} 覆盖了内置名"))
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            if node.id in _BUILTIN_NAMES:
                findings.append(_finding(node.lineno, node.col_offset + 1, "shadowed_builtin",
                                         f"变量 {node.id} 覆盖了内置名"))

    findings.extend(_undefined_name_findings(tree))
    findings.extend(_marker_findings(raw, with_long_lines=True))
    findings.sort(key=_finding_sort)
    return findings


#: 静态判断未定义名极易误报，所以只放行这些「合法但不在常规集合里」的名字。
_IMPLICIT_NAMES = frozenset({
    "__file__", "__name__", "__doc__", "__package__", "__spec__", "__loader__",
    "__builtins__", "__annotations__", "__all__", "__version__", "self", "cls",
    "NotImplemented", "Ellipsis", "__debug__",
})

#: 出现这些调用就认为「作用域里可能有动态注入的名字」，整个作用域不再报。
_DYNAMIC_CALLS = frozenset({"globals", "locals", "exec", "eval", "vars", "setattr"})


def _scope_bindings(nodes: list[ast.AST]) -> set[str]:
    """收集一组节点里绑定的名字（参数/赋值/for/with/except/推导式/嵌套 def-class/import）。"""
    bound: set[str] = set()
    for root in nodes:
        for node in ast.walk(root):
            if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
                bound.add(node.id)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                bound.add(node.name)
            elif isinstance(node, ast.arg):
                bound.add(node.arg)
            elif isinstance(node, (ast.Import, ast.ImportFrom)):
                for alias in node.names:
                    bound.add((alias.asname or alias.name).split(".")[0])
            elif isinstance(node, ast.ExceptHandler) and node.name:
                bound.add(node.name)
            elif isinstance(node, (ast.Global, ast.Nonlocal)):
                bound.update(node.names)
    return bound


def _module_bindings(tree: ast.Module) -> set[str]:
    """模块级绑定的名字（只看顶层语句，不算函数体内的）。"""
    bound: set[str] = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            bound.add(node.name)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                bound.add((alias.asname or alias.name).split(".")[0])
        elif isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                for item in ast.walk(target):
                    if isinstance(item, ast.Name):
                        bound.add(item.id)
        elif isinstance(node, (ast.For, ast.AsyncFor, ast.With, ast.AsyncWith, ast.Try)):
            bound |= _scope_bindings([node])
        elif isinstance(node, ast.If):
            bound |= _scope_bindings([node])
    return bound


def _has_star_import(tree: ast.Module) -> bool:
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            if any(alias.name == "*" for alias in node.names):
                return True
    return False


def _loads_shallow(nodes: list[ast.AST]) -> list[ast.Name]:
    """收集一组节点里的名字读取（**不下钻到嵌套函数/类**，那些有自己的作用域）。"""
    found: list[ast.Name] = []
    stack: list[ast.AST] = list(nodes)
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            continue  # 嵌套作用域单独处理；lambda 直接跳过（参数/闭包组合太容易误报）
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            found.append(node)
        stack.extend(ast.iter_child_nodes(node))
    return found


def _undefined_name_findings(tree: ast.Module, *, cap: int = 10) -> list[dict[str, Any]]:
    """保守检查「函数里读取了既非局部、也非模块级、也非内置、也不在闭包里的名字」。

    为什么保守：静态判未定义名误报率很高，而 lint 一旦误报就没人看了。
    尤其**闭包**：`def outer(): x = 1` 里的 `def inner(): return x` 完全合法。
    第一版没有继承外层作用域，在本仓库 60 个文件上直接误报 **69 条全是闭包** ——
    这个数字是实测出来的，不是推测。所以现在：
    - 外层绑定逐层继承（递归扫作用域树，不下钻嵌套函数）；
    - 有 `import *` 的文件直接不查；
    - 作用域里出现 `globals()/locals()/exec()/eval()/vars()` 就跳过；
    - 宁可漏报，不报不确定的。
    """
    if _has_star_import(tree):
        return []
    try:
        import builtins  # noqa: PLC0415 - 只在这里用到

        known = set(dir(builtins)) | _BUILTIN_NAMES | _IMPLICIT_NAMES
    except Exception:  # noqa: BLE001
        known = set(_BUILTIN_NAMES) | _IMPLICIT_NAMES
    known |= _module_bindings(tree)

    findings: list[dict[str, Any]] = []

    def scan(node: ast.AST, inherited: set[str]) -> None:
        if len(findings) >= cap:
            return
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            scope = inherited | _scope_bindings(list(node.body)) | _scope_bindings([node.args])
            if node.name:
                scope.add(node.name)
            dynamic = any(
                isinstance(item, ast.Call) and isinstance(item.func, ast.Name)
                and item.func.id in _DYNAMIC_CALLS
                for item in ast.walk(node)
            )
            if not dynamic:
                reported: set[str] = set()
                for item in _loads_shallow(list(node.body)):
                    name = item.id
                    if name in scope or name in known or name in reported:
                        continue
                    reported.add(name)
                    findings.append(_finding(
                        item.lineno, item.col_offset + 1, "undefined_name_suspect",
                        f"{name} 在函数 {node.name} 里被读取，但既不是局部、不在外层闭包里、"
                        f"没在模块级定义、也不是内置名（可能是 NameError，或来自动态注入）",
                    ))
                    if len(findings) >= cap:
                        return
            for child in ast.iter_child_nodes(node):
                scan(child, scope)
            return
        for child in ast.iter_child_nodes(node):
            scan(child, inherited)

    scan(tree, set())
    return findings


def _rough_text_findings(text: str, *, check_quotes: bool, cap: int) -> list[dict[str, Any]]:
    """非 .py 文件的粗略配平检查（引号/括号），每条都标 ``backend=text``。"""
    findings: list[dict[str, Any]] = []
    pairs = {")": "(", "]": "[", "}": "{"}
    stack: list[tuple[str, int, int]] = []
    quote = ""
    for lineno, line in enumerate(text.splitlines(), start=1):
        for col, char in enumerate(line, start=1):
            if quote:
                if char == quote:
                    quote = ""
                continue
            if check_quotes and char in "\"'":
                quote = char
                continue
            if char in "([{":
                stack.append((char, lineno, col))
            elif char in ")]}":
                if not stack or stack[-1][0] != pairs[char]:
                    findings.append(_finding(lineno, col, "text_unbalanced_bracket",
                                             f"多余的 {char}", source="text", backend="text"))
                else:
                    stack.pop()
    if check_quotes and quote:
        findings.append(_finding(0, 0, "text_unbalanced_quote",
                                 "引号未闭合", source="text", backend="text"))
    for char, lineno, col in stack[:3]:
        findings.append(_finding(lineno, col, "text_unbalanced_bracket",
                                 f"{char} 未闭合", source="text", backend="text"))
    findings.sort(key=_finding_sort)
    return findings[:cap]


def lint_check(
    paths: list[str],
    *,
    root: str = "",
    max_items: int = 100,
) -> dict[str, Any]:
    """对给定文件做确定性静态检查：PATH 上有外部 linter 就用，没有就内置 AST。

    返回 ``{"ok","backend","files":{path: [{"line","col","code","message"}]},"counts","summary"}``。

    - 装了 ``ruff`` / ``flake8`` / ``pyflakes`` 时优先调用，``backend`` 如实写工具名；
      都没有则 ``backend="ast"``，``summary`` 里明确写「未安装外部 linter，使用内置 AST 检查」；
      外部 linter 调用失败（退出码异常/起不来）会自动回退 AST 并在 summary 里说明原因；
    - 内置检查项：``syntax_error`` / ``unused_import`` / ``bare_except`` /
      ``mutable_default_arg`` / ``shadowed_builtin`` / ``todo_fixme`` / ``long_line``；
      外部 linter 的常见代码（F401/E722/B006/A00x/E501/E999）归一化成同一套名字，
      原始代码保留在 message 开头；每条告警带 ``source``（ast / ruff / flake8 / pyflakes / text）；
      ``todo_fixme`` 在两种 backend 下都从源码行里扫（外部 linter 默认不开 TODO 规则），
      ``long_line`` 只在 ``backend="ast"`` 时按 120 字符阈值报（E501 的阈值是 88，口径不同）；
    - 非 ``.py`` 文件只做引号/括号配平粗略检查，每条带 ``"backend": "text"``；
      ``.md/.rst/.txt`` 这类散文只查括号不查引号；只有非 .py 文件时顶层 ``backend="text"``；
    - ``files`` 的 key 是相对 ``root`` 的 posix 路径；缺失文件 → ``code="missing"`` 且 ``ok=False``；
    - ``counts`` 统计**报告出来的条目**（已按 ``max_items`` 逐文件截断），另有 ``total``
      与 ``files``；``ok`` 表示「检查跑通且没有语法错误」，``bare_except`` 之类告警不影响 ``ok``。

    诚实边界：内置检查只看语法结构与源码文本，不做跨文件符号解析、不做类型检查、
    不判断逻辑正确性；引号/括号配平对散文只是粗略提示，可能有误报。
    """
    try:
        cap = max(1, int(max_items))
    except (TypeError, ValueError):
        cap = 100
    files: dict[str, list[dict[str, Any]]] = {}
    empty_report = {"ok": False, "backend": "text", "files": files, "counts": {"total": 0, "files": 0}}
    if isinstance(paths, str):
        paths = [paths]
    if not paths:
        empty_report["summary"] = "未提供待检查文件（paths 为空），什么也没查"
        return empty_report
    base_text = str(root or "").strip()
    base = Path(base_text).expanduser() if base_text else Path.cwd()
    try:
        base = resolve_in_root(base, ".", must_exist=True)
    except Exception as exc:  # noqa: BLE001 - 公开层兜底
        empty_report["summary"] = f"root 不可用：{type(exc).__name__}: {exc}"
        return empty_report

    python_targets: dict[str, Path] = {}
    text_targets: dict[str, Path] = {}
    missing: list[str] = []
    bad_paths = 0
    for raw in paths:
        token = str(raw or "").strip()
        if not token:
            continue
        try:
            target = resolve_in_root(base, token, must_exist=False)
        except ValueError as exc:
            files[token.replace("\\", "/")] = [_finding(0, 0, "escape", str(exc))]
            bad_paths += 1
            continue
        rel = _rel(base, target)
        try:
            exists = target.exists()
            is_dir = target.is_dir() if exists else False
        except OSError as exc:
            files[rel] = [_finding(0, 0, "read-error", f"{type(exc).__name__}: {exc}")]
            bad_paths += 1
            continue
        if not exists:
            files[rel] = [_finding(0, 0, "missing", "文件不存在")]
            missing.append(rel)
            continue
        if is_dir:
            files[rel] = [_finding(0, 0, "not-a-file", "目录不做 lint，请传具体文件")]
            bad_paths += 1
            continue
        if target.suffix.lower() == ".py":
            python_targets[rel] = target
        else:
            text_targets[rel] = target

    backend = "text"
    note = ""
    capped = False

    def _keep(rel: str, items: list[dict[str, Any]]) -> None:
        """按 max_items 截断并记录是否发生过截断。"""
        nonlocal capped
        ordered = sorted(items, key=_finding_sort)
        if len(ordered) > cap:
            capped = True
        files[rel] = ordered[:cap]

    if python_targets:
        backend, exe = _detect_backend()
        external: dict[str, list[dict[str, Any]]] | None = None
        if backend != "ast":
            external, backend_error = _run_linter(backend, exe, python_targets, base)
            if backend_error:
                note = f"外部 linter {backend} 调用失败（{backend_error}），已回退内置 AST 检查"
                backend = "ast"
                external = None
            if external is not None:
                for rel in sorted(python_targets):
                    target = python_targets[rel]
                    raw, read_error = _read_source_bytes(target)
                    if read_error:
                        _keep(rel, [_finding(0, 0, "read-error", read_error)])
                        bad_paths += 1
                        continue
                    merged = list(external.get(rel, []))
                    merged.extend(_marker_findings(raw, with_long_lines=False))
                    _keep(rel, merged)
            else:
                for rel in sorted(python_targets):
                    target = python_targets[rel]
                    raw, read_error = _read_source_bytes(target)
                    if read_error:
                        _keep(rel, [_finding(0, 0, "read-error", read_error)])
                        bad_paths += 1
                        continue
                    _keep(rel, _ast_lint_file(target, raw))
        else:
            for rel in sorted(python_targets):
                target = python_targets[rel]
                raw, read_error = _read_source_bytes(target)
                if read_error:
                    _keep(rel, [_finding(0, 0, "read-error", read_error)])
                    bad_paths += 1
                    continue
                _keep(rel, _ast_lint_file(target, raw))

    for rel, target in sorted(text_targets.items()):
        suffix = target.suffix.lower()
        raw, read_error = _read_source_bytes(target)
        if read_error:
            _keep(rel, [_finding(0, 0, "read-error", read_error)])
            bad_paths += 1
            continue
        text = raw.decode("utf-8", errors="replace")
        _keep(rel, _rough_text_findings(text, check_quotes=suffix not in _PROSE_SUFFIXES, cap=cap))

    counts: dict[str, Any] = {}
    for rel, items in files.items():
        for item in items:
            code = str(item.get("code") or "other")
            counts[code] = counts.get(code, 0) + 1
    total = sum(value for key, value in counts.items() if key not in ("total", "files"))
    counts["total"] = total
    counts["files"] = len(files)

    if backend == "ast":
        head = "未安装外部 linter，使用内置 AST 检查"
    elif backend == "text":
        head = "没有可检查的 .py 文件；非 .py 文件只做引号/括号配平粗略检查（backend=text）"
    else:
        head = f"使用外部 linter {backend}"
    breakdown = ", ".join(
        f"{code}={value}" for code, value in sorted(counts.items())
        if code not in ("total", "files") and value
    )
    pieces = [head, f"检查 {len(files)} 个文件，共 {total} 条告警"]
    if breakdown:
        pieces.append(f"明细：{breakdown}")
    if text_targets and backend != "text":
        pieces.append(f"其中 {len(text_targets)} 个非 .py 文件按 backend=text 粗略检查")
    if note:
        pieces.insert(0, note)
    if missing:
        pieces.append(f"缺失 {len(missing)} 个文件：" + "、".join(missing[:5]))
    if capped:
        pieces.append(f"有文件告警数超过 max_items={max_items}，仅报前 {cap} 条")

    ok = not missing and not bad_paths and not counts.get("syntax_error")
    return {
        "ok": bool(ok),
        "backend": backend,
        "files": files,
        "counts": counts,
        "summary": "；".join(pieces),
    }
