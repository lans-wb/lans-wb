"""dah/codetrace.py —— 修 bug / 查代码的两个确定性能力（v1.1）。

## 为什么单独一个模块

`codeops.py` 已经 1400 行，负责「读/写/改/跑」；这里只放**定位类**能力，
两者都不依赖模型：

1. `parse_traceback()` —— Python traceback → 帧 → **源码行** → 最内层项目帧。
   修 bug 的第一步不是猜，而是知道「哪一行炸了」。只解析，不改文件。
2. `find_references()` —— 跨文件找符号的**定义 / 调用 / 引用**（Python 走 AST，
   其它语言退回词边界扫描并标 `approx`）。

## 诚实边界

- 只解析**标准 Python traceback** 格式；被截断、被 `-q` 压掉帧的报错只能抽异常类型；
- `find_references` 不是语义分析：Python 侧靠 `ast.Name`/`ast.Attribute`/`ast.Call` 名字匹配，
  同名参数/局部变量也算引用；非 Python 语言是纯文本词边界扫描，会误报，输出里用
  `approx=True` 明示；
- 全部只读：不写文件、不起进程、不联网。
"""

from __future__ import annotations

import ast
import os
import re
from pathlib import Path, PurePosixPath
from typing import Any

#: 遍历时剪掉的目录（与 codeops 一致：不碰依赖/缓存/产物）
IGNORE_DIRS = frozenset({
    ".git", ".hg", ".svn", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache",
    "node_modules", ".venv", "venv", "env", ".tox", "dist", "build", ".idea", ".vscode",
    ".dah_backups", "data", ".dshwolf",
})

#: 单文件读取上限（超过就不进索引，避免把 88MB 二进制读进来）
MAX_FILE_BYTES = 2 * 1024 * 1024

#: 参与文本扫描的源码后缀
SOURCE_SUFFIXES = frozenset({
    ".py", ".pyi", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".go", ".rs",
    ".java", ".kt", ".c", ".h", ".cc", ".cpp", ".hpp", ".cs", ".rb", ".php",
    ".swift", ".lua", ".sh", ".ps1", ".bat", ".sql", ".vue", ".svelte",
})

#: traceback 帧行：`  File "x.py", line 12, in foo`（SyntaxError 帧没有 `, in ...`）
_TB_FRAME = re.compile(r'^\s*File "(?P<file>[^"]+)", line (?P<line>\d+)(?:, in (?P<func>.+?))?\s*$')
#: 异常行：顶格，`ZeroDivisionError: division by zero` / `KeyError: 'k'`
_TB_ERROR = re.compile(
    r"^(?P<type>[A-Za-z_][\w.]*(?:Error|Exception|Exit|Interrupt|Warning|Stop|Timeout|Failure)?)"
    r"(?::\s*(?P<message>.*))?$")


def _rel(base: Path, target: Path) -> str:
    return target.resolve().relative_to(base.resolve()).as_posix()


def _display_path(base: Path, raw: str) -> tuple[str, bool]:
    """traceback 里的路径 → (展示路径, 是否在工作区内)。"""
    try:
        candidate = Path(raw)
        absolute = candidate if candidate.is_absolute() else (base / candidate)
        resolved = absolute.resolve()
        try:
            return _rel(base, resolved), True
        except (ValueError, OSError):
            return str(resolved), False
    except (OSError, ValueError):
        return raw, False


def _scan_frames(lines: list[str], start: int) -> tuple[list[dict[str, Any]], int, str]:
    """从 start 解析一段 traceback → (frames, 下一个位置, 异常行)。"""
    frames: list[dict[str, Any]] = []
    index = start
    error_line = ""
    while index < len(lines):
        line = lines[index]
        match = _TB_FRAME.match(line)
        if match:
            frame = {
                "file": match.group("file"),
                "line": int(match.group("line")),
                "func": (match.group("func") or "").strip() or "<module>",
                "source": "",
            }
            cursor = index + 1
            while cursor < len(lines) and not _TB_FRAME.match(lines[cursor]):
                candidate = lines[cursor]
                stripped = candidate.strip()
                if stripped and candidate[:1].isspace() and not _TB_ERROR.match(stripped):
                    frame["source"] = stripped[:200]
                    cursor += 1
                    break
                if stripped and not candidate[:1].isspace():
                    break
                cursor += 1
            frames.append(frame)
            index = cursor if cursor > index else index + 1
            continue
        stripped = line.strip()
        if stripped and not line[:1].isspace():
            error_line = stripped
            index += 1
            break
        index += 1
    return frames, index, error_line


def parse_traceback(text: str, base: str | Path | None = None, *,
                    context: int = 0) -> dict[str, Any]:
    """把 Python traceback 解析成「帧 + 源码 + 最内层项目帧」，用于精确定位。

    返回::

        {"ok","exception":{"type","message"},"chain":[{frames,exception}...],
         "frames":[...],"innermost_project":{...}|None,"files":[rel,...],"hint":str}

    ``chain`` 按出现顺序，**最后一个 episode 是根因**（chained exception 同理）。
    ``context=N`` 会在最内层项目帧上补 N 行上下文（读取该文件，只读不改）。
    """
    raw = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
    if not raw.strip():
        return {"ok": False, "exception": {}, "chain": [], "frames": [],
                "innermost_project": None, "files": [], "hint": "没有 traceback 文本"}
    root = Path(base).resolve() if base else Path.cwd()
    lines = raw.split("\n")
    episodes: list[dict[str, Any]] = []
    index = 0
    while index < len(lines):
        if lines[index].strip().startswith("Traceback (most recent call last)"):
            frames, after, error_line = _scan_frames(lines, index + 1)
            if frames or error_line:
                episodes.append({"frames": frames, "error": error_line})
            index = after
            continue
        index += 1

    if not episodes:
        first = next((line.strip() for line in lines if line.strip()), "")
        match = _TB_ERROR.match(first)
        if match and match.group("type"):
            return {"ok": True,
                    "exception": {"type": match.group("type"),
                                  "message": (match.group("message") or "").strip()},
                    "chain": [], "frames": [], "innermost_project": None, "files": [],
                    "hint": "只有异常行、没有帧（可能被截断）：把完整 traceback 粘进来"}
        return {"ok": False, "exception": {}, "chain": [], "frames": [],
                "innermost_project": None, "files": [],
                "hint": "没识别到 Traceback；确认粘贴的是完整 Python 报错"}

    chain: list[dict[str, Any]] = []
    files_seen: list[str] = []
    for episode in episodes:
        frames: list[dict[str, Any]] = []
        for frame in episode["frames"]:
            shown, in_project = _display_path(root, frame["file"])
            frames.append(dict(frame, file=shown, in_project=in_project))
            if in_project and shown not in files_seen:
                files_seen.append(shown)
        error_type, _, error_message = episode["error"].partition(":")
        chain.append({
            "frames": frames,
            "exception": {"type": error_type.strip(), "message": error_message.strip()},
        })

    primary = chain[-1]
    frames = primary["frames"]
    innermost: dict[str, Any] | None = None
    for frame in reversed(frames):
        if frame.get("in_project"):
            innermost = frame
            break
    # 全是外部帧时不要把它冒充成「项目帧」——措辞错会把人引到第三方库里瞎改
    fallback_frame = frames[-1] if frames else None
    if innermost is None:
        innermost = fallback_frame

    if innermost and context > 0:
        try:
            target = (root / innermost["file"]).resolve()
            text_lines = target.read_text(encoding="utf-8", errors="replace").split("\n")
            low = max(1, int(innermost["line"]) - int(context))
            high = min(len(text_lines), int(innermost["line"]) + int(context))
            innermost["context"] = [f"{number}: {text_lines[number - 1][:160]}"
                                    for number in range(low, high + 1)]
        except (OSError, ValueError):
            pass

    if innermost and innermost.get("in_project"):
        hint = (f"最内层项目帧 {innermost['file']}:{innermost['line']}（{innermost['func']}）；"
                f"用 code(read) 看上下文，改完 code(test) 复跑")
    elif frames:
        hint = ("帧全在工作区外（第三方库/标准库）：大概率是调用方传参问题，"
                "往调用链上层看，别改依赖源码")
    else:
        hint = ""
    return {"ok": True, "exception": primary["exception"], "chain": chain, "frames": frames,
            "innermost_project": innermost, "files": files_seen, "hint": hint}


# ---------------------------------------------------------------------------
# 跨文件符号检索
# ---------------------------------------------------------------------------
def _iter_source_files(base: Path, *, max_depth: int = 6,
                       cap: int = 800) -> list[tuple[str, Path]]:
    """遍历源码文件（多语言，剪枝 IGNORE_DIRS），返回 [(rel, abs)]，按路径排序。"""
    found: list[tuple[str, Path]] = []
    stack: list[tuple[Path, int]] = [(base, 0)]
    while stack and len(found) < cap:
        current, depth = stack.pop()
        try:
            with os.scandir(current) as iterator:
                entries = list(iterator)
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
                elif entry.is_file(follow_symlinks=False):
                    if Path(entry.name).suffix.lower() in SOURCE_SUFFIXES:
                        found.append((_rel(base, Path(entry.path)), Path(entry.path)))
            except OSError:
                continue
    found.sort(key=lambda item: item[0])
    return found


def _is_test_path(rel: str) -> bool:
    parts = PurePosixPath(rel)
    if "tests" in {part.lower() for part in parts.parts[:-1]}:
        return True
    name = parts.name
    return name.startswith("test_") or name.endswith("_test.py")


#: pytest ``--tb=short`` 的帧行：`calc.py:8: in average` / `<local-path>\tests\t.py:4: in test_x`
_PY_TB_SHORT_FRAME = re.compile(
    r"^(?P<file>(?:[A-Za-z]:)?[^\n]*?\.[A-Za-z0-9]+):(?P<line>\d+): in (?P<func>\S+)\s*$", re.M)
#: pytest 的异常行：`E   ZeroDivisionError: division by zero`
_PY_TB_SHORT_ERROR = re.compile(r"^E\s+(?P<type>[A-Za-z_][\w.]*)(?::\s*(?P<message>.*))?\s*$", re.M)
#: 失败块分隔：`__________ test_name __________`
_PY_TB_BLOCK = re.compile(r"^_{5,}\s*(?P<name>.*?)\s*_{5,}\s*$", re.M)


def parse_pytest_short(text: str, base: str | Path | None = None) -> list[dict[str, Any]]:
    """解析 pytest ``--tb=short`` 的失败块 → 每个失败的「帧 + 出错行 + 异常」。

    为什么单独写：``--tb=short`` 不用 ``File "x.py", line N`` 那种标准 traceback 格式，
    而是紧凑的 ``calc.py:8: in average``。这个格式**更适合模型**（一行就带文件+行号+函数），
    所以单独解析，别拿标准 traceback 解析器硬套。

    返回 ``[{"test","frames":[{file,line,func,source,in_project}],
    "innermost_project","exception"}]``，按出现顺序。
    """
    raw = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
    if not raw.strip():
        return []
    root = Path(base).resolve() if base else Path.cwd()
    # 先按失败块切开（pytest 用 ________ 标题分隔每个失败）
    marks = list(_PY_TB_BLOCK.finditer(raw))
    blocks: list[tuple[str, str]] = []
    if marks:
        for position, mark in enumerate(marks):
            body_start = mark.end()
            body_end = marks[position + 1].start() if position + 1 < len(marks) else len(raw)
            body = raw[body_start:body_end]
            if _PY_TB_SHORT_FRAME.search(body):
                blocks.append((mark.group("name").strip(), body))
    if not blocks:
        if _PY_TB_SHORT_FRAME.search(raw):
            blocks = [("", raw)]
        else:
            return []

    results: list[dict[str, Any]] = []
    for name, body in blocks:
        lines = body.split("\n")
        frames: list[dict[str, Any]] = []
        index = 0
        while index < len(lines):
            match = _PY_TB_SHORT_FRAME.match(lines[index].strip())
            if not match:
                index += 1
                continue
            shown, in_project = _display_path(root, match.group("file"))
            frame: dict[str, Any] = {
                "file": shown, "line": int(match.group("line")),
                "func": match.group("func"), "source": "", "in_project": in_project,
            }
            cursor = index + 1
            while cursor < len(lines) and not _PY_TB_SHORT_FRAME.match(lines[cursor].strip()):
                candidate = lines[cursor].strip()
                if candidate and not candidate.startswith("E ") and not candidate.startswith("^"):
                    frame["source"] = candidate[:200]
                    break
                if candidate.startswith("E "):
                    break
                cursor += 1
            frames.append(frame)
            index = cursor if cursor > index else index + 1
        error_match = _PY_TB_SHORT_ERROR.search(body)
        exception = {}
        if error_match:
            exception = {"type": error_match.group("type"),
                         "message": (error_match.group("message") or "").strip()}
        innermost = next((frame for frame in reversed(frames) if frame["in_project"]), None)
        if innermost is None and frames:
            innermost = frames[-1]
        if frames or exception:
            results.append({"test": name, "frames": frames,
                            "innermost_project": innermost, "exception": exception})
    return results


def parse_error_text(text: str, base: str | Path | None = None, *,
                     context: int = 0) -> dict[str, Any]:
    """自动识别报错文本格式：标准 traceback 或 pytest ``--tb=short`` 输出。

    为什么需要：模型手上拿到的往往是**整段 pytest 输出**（不是裸 traceback），
    拿 ``parse_traceback`` 硬解这种文本会得到 0 帧。这里先按标准 traceback 试，
    解不出帧就退回 pytest 紧凑帧解析，两种情况都归一到同一套返回结构。
    """
    parsed = parse_traceback(text, base, context=context)
    if parsed.get("frames"):
        return parsed
    short = parse_pytest_short(text, base)
    if not short:
        return parsed
    frames: list[dict[str, Any]] = []
    for item in short:
        frames.extend(item.get("frames") or [])
    primary = short[-1]
    innermost = next((frame for frame in reversed(frames) if frame.get("in_project")), None)
    if innermost is None and frames:
        innermost = frames[-1]
    return {
        "ok": True,
        "exception": primary.get("exception") or parsed.get("exception") or {},
        "chain": [{"frames": item.get("frames") or [], "exception": item.get("exception") or {}}
                  for item in short],
        "frames": frames,
        "innermost_project": innermost,
        "files": [frame["file"] for frame in frames if frame.get("in_project")],
        "hint": (f"最内层项目帧 {innermost['file']}:{innermost['line']}（{innermost['func']}）；"
                 f"用 code(read) 看上下文，改完 code(test) 复跑") if innermost else parsed.get("hint", ""),
        "format": "pytest-short",
    }


#: 多语言定义行（保守：宁可漏，不许把赋值/调用当定义）
_LANG_DEFS: tuple[tuple[str, re.Pattern[str], tuple[str, ...]], ...] = (
    ("js", re.compile(r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s*\*?\s*([A-Za-z_$][\w$]*)"),
     (".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs")),
    ("js", re.compile(r"^\s*(?:export\s+)?(?:default\s+)?class\s+([A-Za-z_$][\w$]*)"),
     (".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs")),
    ("js", re.compile(r"^\s*(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*(?:async\s*)?(?:\(|function)"),
     (".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs")),
    ("go", re.compile(r"^\s*func\s+(?:\([^)]*\)\s*)?([A-Za-z_]\w*)"), (".go",)),
    ("go", re.compile(r"^\s*type\s+([A-Za-z_]\w*)\s+(?:struct|interface)"), (".go",)),
    ("rust", re.compile(r"^\s*(?:pub\s+)?(?:async\s+)?(?:unsafe\s+)?fn\s+([A-Za-z_]\w*)"), (".rs",)),
    ("rust", re.compile(r"^\s*(?:pub\s+)?(?:struct|enum|trait|impl|mod)\s+([A-Za-z_]\w*)"), (".rs",)),
    ("java", re.compile(r"^\s*(?:public|private|protected|internal|final|abstract|static|sealed|\s)*"
                        r"(?:class|interface|enum|record)\s+([A-Za-z_]\w*)"),
     (".java", ".kt", ".cs", ".swift")),
    ("c", re.compile(r"^[A-Za-z_][\w\s\*&:<>,\[\]]*?\b([A-Za-z_]\w*)\s*\([^;]*\)\s*\{?\s*$"),
     (".c", ".h", ".cc", ".cpp", ".hpp")),
)


def _python_symbols(source: str, rel: str, *, limit: int) -> list[dict[str, Any]]:
    """Python：用 AST 抽 def/class（带签名首行，便于模型判断是不是要找的）。"""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    found: list[dict[str, Any]] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            rows = source.split("\n")
            signature = rows[node.lineno - 1].strip()[:140] if node.lineno <= len(rows) else ""
            found.append({
                "file": rel, "line": int(node.lineno),
                "kind": "class" if isinstance(node, ast.ClassDef) else "function",
                "name": node.name, "signature": signature,
            })
            if len(found) >= limit:
                break
    return found


def list_symbols(base: str | Path, *, query: str = "", lang: str = "", limit: int = 200,
                 max_files: int = 400) -> dict[str, Any]:
    """列工作区里的**符号索引**（函数/类/结构体…）：Python 走 AST，其它语言走保守正则。

    返回 ``{"ok","symbols":[{file,line,kind,name,signature}],"by_kind":{...},
    "by_file":[...],"total","languages":[...],"approx","note"}``。

    用途：非 Python 项目没有 AST 可走，`refs` 只能文本扫描；但「这个仓库里都有什么函数」
    用本函数一次就能拿到，比反复 grep 省得多。``query`` 按名字子串过滤。
    边界：非 Python 是**正则近似**（``approx=True``），宏/模板/嵌套定义可能漏。
    """
    root = Path(base).resolve()
    wanted = {
        ("." + item.strip().lstrip(".").lower())
        for item in str(lang or "").replace("，", ",").split(",")
        if item.strip()
    }
    needle = str(query or "").strip().lower()
    files = _iter_source_files(root, cap=max_files)
    symbols: list[dict[str, Any]] = []
    languages: list[str] = []
    approx_used = False
    for rel, abs_path in files:
        suffix = PurePosixPath(rel).suffix.lower()
        if wanted and suffix not in wanted:
            continue
        try:
            if abs_path.stat().st_size > MAX_FILE_BYTES:
                continue
            source = abs_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if suffix in (".py", ".pyi"):
            found = _python_symbols(source, rel, limit=limit)
        else:
            found = []
            for kind, pattern, suffixes in _LANG_DEFS:
                if suffix not in suffixes:
                    continue
                for line_no, line in enumerate(source.split("\n"), start=1):
                    match = pattern.match(line)
                    if not match:
                        continue
                    name = match.group(1)
                    # C 的正则太宽：过滤关键字与常见控制结构
                    if kind == "c" and name in {"if", "for", "while", "switch", "return", "sizeof",
                                                "catch", "else", "do", "case"}:
                        continue
                    # kind 只用 function/class/type 三种语义分类，语言放 languages
                    semantic = ("class" if pattern.pattern.find("class") >= 0
                                else "type" if pattern.pattern.find("struct") >= 0
                                else "function")
                    found.append({"file": rel, "line": line_no, "kind": semantic, "name": name,
                                  "signature": line.strip()[:140], "language": kind})
                    if len(found) >= limit:
                        break
            if found:
                approx_used = True
        for item in found:
            if needle and needle not in item["name"].lower():
                continue
            symbols.append(item)
        # 注意：比较的是去点后的名字，append 也必须是同名——曾经这里用 `.py` 比较、
        # `py` 入列，导致同一个语言被重复追加 20 多次
        language = suffix.lstrip(".")
        if found and language not in languages:
            languages.append(language)
        if len(symbols) >= limit:
            break

    by_kind: dict[str, int] = {}
    by_file: dict[str, int] = {}
    for item in symbols:
        by_kind[item["kind"]] = by_kind.get(item["kind"], 0) + 1
        by_file[item["file"]] = by_file.get(item["file"], 0) + 1
    note = ""
    if approx_used:
        note = "非 Python 部分是正则近似（approx），宏/模板/嵌套定义可能漏"
    if not symbols:
        note = note or "没找到符号；换 query 或去掉 lang 过滤"
    return {
        "ok": bool(symbols),
        "symbols": symbols[:limit],
        "by_kind": dict(sorted(by_kind.items(), key=lambda pair: -pair[1])),
        "by_file": [{"path": path, "count": count}
                    for path, count in sorted(by_file.items(), key=lambda pair: -pair[1])[:20]],
        "total": len(symbols),
        "languages": sorted(languages),
        "approx": approx_used,
        "note": note,
    }


def find_references(base: str | Path, symbol: str, *, limit: int = 20,
                    max_files: int = 400) -> dict[str, Any]:
    """跨文件找符号的**定义 / 调用 / 引用**（Python 走 AST，其它语言词边界扫描）。

    返回 ``{"ok","symbol","definitions","calls","references","tests","approx","note"}``。

    口径（**不是语义分析**）：Python 侧 ``def/class`` 精确匹配算定义；``ast.Call`` 的调用名
    命中算调用点；``Name``/``Attribute`` 命中只在文件层面记引用。非 Python 退回文本扫描，
    ``approx=True``。
    """
    name = str(symbol or "").strip()
    if not name:
        return {"ok": False, "symbol": "", "definitions": [], "calls": [], "references": [],
                "tests": [], "approx": False, "note": "缺 symbol"}
    if not re.fullmatch(r"[A-Za-z_][\w.]*", name):
        return {"ok": False, "symbol": name, "definitions": [], "calls": [], "references": [],
                "tests": [], "approx": False,
                "note": "symbol 不是合法标识符；过滤/正则请用 code(sub=search)"}
    root = Path(base).resolve()
    simple = name.rsplit(".", 1)[-1]
    files = _iter_source_files(root, cap=max_files)
    python_files = [item for item in files if item[0].endswith((".py", ".pyi"))]
    other_files = [item for item in files if not item[0].endswith((".py", ".pyi"))]

    definitions: list[dict[str, Any]] = []
    calls: list[dict[str, Any]] = []
    references: list[str] = []
    tests: list[str] = []

    for rel, abs_path in python_files:
        try:
            if abs_path.stat().st_size > MAX_FILE_BYTES:
                continue
            source = abs_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        try:
            tree = ast.parse(source)
        except SyntaxError:
            continue
        hit = False
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                if node.name == simple:
                    definitions.append({
                        "file": rel, "line": int(node.lineno),
                        "kind": "class" if isinstance(node, ast.ClassDef) else "function",
                    })
                    hit = True
                continue
            if isinstance(node, ast.Call):
                func = node.func
                called = func.id if isinstance(func, ast.Name) else (
                    func.attr if isinstance(func, ast.Attribute) else "")
                if called == simple:
                    calls.append({"file": rel, "line": int(getattr(node, "lineno", 0)),
                                  "source": ""})
                    hit = True
                continue
            if isinstance(node, ast.Name) and node.id == simple:
                hit = True
                continue
            if isinstance(node, ast.Attribute) and node.attr == simple:
                hit = True
        if hit and rel not in references:
            references.append(rel)
        if hit and _is_test_path(rel) and rel not in tests:
            tests.append(rel)

    approx = False
    if not definitions and not calls:
        approx = True
        word = re.compile(rf"\b{re.escape(simple)}\b")
        for rel, abs_path in files[:max_files]:
            try:
                if abs_path.stat().st_size > MAX_FILE_BYTES:
                    continue
                text = abs_path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            matches = list(word.finditer(text))
            if not matches:
                continue
            if rel not in references:
                references.append(rel)
            if _is_test_path(rel) and rel not in tests:
                tests.append(rel)
            rows = text.split("\n")
            for match in matches[:2]:
                line_number = text.count("\n", 0, match.start()) + 1
                snippet = rows[line_number - 1].strip()[:160] if line_number <= len(rows) else ""
                calls.append({"file": rel, "line": line_number, "source": snippet})

    cache: dict[str, list[str]] = {}

    def line_of(rel: str, line_number: int) -> str:
        if rel not in cache:
            try:
                cache[rel] = (root / rel).read_text(encoding="utf-8", errors="replace").split("\n")
            except OSError:
                cache[rel] = []
        rows = cache[rel]
        return rows[line_number - 1].strip()[:160] if 1 <= line_number <= len(rows) else ""

    for item in calls:
        if not item["source"]:
            item["source"] = line_of(item["file"], item["line"])

    definitions.sort(key=lambda item: (item["file"], item["line"]))
    calls.sort(key=lambda item: (item["file"], item["line"]))
    note = ""
    if approx:
        note = "非 Python / AST 未命中 → 已退回词边界文本扫描（approx=true，可能误报同名局部变量）"
    if not (definitions or calls):
        note = note or "没找到该符号；确认拼写，或改用 code(sub=search) 做正则检索"
    return {"ok": bool(definitions or calls or references), "symbol": name,
            "definitions": definitions[:limit], "calls": calls[:limit],
            "references": references[:limit], "tests": tests[:limit],
            "approx": approx, "note": note}
